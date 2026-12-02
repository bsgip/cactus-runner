import dataclasses
import logging
import os
import shutil
import subprocess  # nosec B404
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pandas as pd
from cactus_schema.runner.schema import RequestEntry, WarningEntry

from cactus_runner.app import check, timeline
from cactus_runner.app.database import (
    DatabaseNotInitialisedError,
    get_postgres_dsn,
)
from cactus_runner.app.env import MAX_LOG_FILE_BYTES, MAX_REQUEST_PAIRS
from cactus_runner.app.log import (
    LOG_FILE_CACTUS_RUNNER,
    LOG_FILE_ENVOY_ADMIN,
    LOG_FILE_ENVOY_SERVER,
)
from cactus_runner.app.requests_archive import copy_request_response_files_to_archive
from cactus_runner.app.status import get_active_runner_status
from cactus_runner.app.warning import append_warnings
from cactus_runner.models import (
    CheckResult,
    PackedReadings,
    ReadingType,
    ReportingData,
    RunnerState,
    Site,
)
from cactus_runner.plugin import dtos
from cactus_runner.plugin.backends.common import RunnerBackend

# Cactus runner supports returning different versions of the reporting data
# Define the currently preferred reporting data version
CURRENT_REPORTING_DATA_VERSION: int = 1

GENERATION_ERRORS_FILE_NAME = "generation-errors.txt"


logger = logging.getLogger(__name__)


class DatabaseDumpError(Exception):
    pass


class NoActiveTestProcedureError(Exception):
    pass


def _cap_request_history(request_history: list[RequestEntry]) -> list[RequestEntry]:
    """Keeps the last MAX_REQUEST_PAIRS entries so the JSON stays consistent with what
    is retained on disk.
    """
    if len(request_history) <= MAX_REQUEST_PAIRS:
        return request_history
    logger.warning(
        f"request_history has {len(request_history)} entries; keeping last {MAX_REQUEST_PAIRS} for serialization."
    )
    return request_history[-MAX_REQUEST_PAIRS:]


def get_file_name_no_extension(file_path: str) -> str:
    """Simple utility for parsing a file path, extracting the file name and removing the last extension (if any).

    eg: turns "/foo.bar/example/file.name.pdf" into "file.name"
    """
    name = Path(file_path).name
    dot_parts = name.split(".")

    if len(dot_parts) == 1:
        return dot_parts[0]  # We don't have a dot in the path name
    else:
        return ".".join(dot_parts[:-1])


def _format_warnings_txt(warnings: list[WarningEntry]) -> str:
    """Human-readable printout of warnings for the artifact zip - one block per warning."""
    blocks = []
    for w in warnings:
        blocks.append(f"Type: {w.type}\nTimestamp: {w.timestamp.isoformat()}\n{w.description}\n\n{w.message}")
    return "\n\n---\n\n".join(blocks)


def write_zip_to_file(
    output_path: Path,
    json_status_summary: str | None,
    json_reporting_data: str | None,
    log_file_paths: list[str],
    errors: list[str],
    filename_infix: str = "",
    reporting_data_filename_prefix: str | None = "ReportingData",
    warnings: list[WarningEntry] | None = None,
    yaml_definition: str | None = None,
) -> None:
    """Writes the zipped test procedure artifacts to output_path."""

    writeable_errors = errors.copy()

    with tempfile.TemporaryDirectory() as tempdirname:
        archive_dir = Path(tempdirname)

        # Create test summary json file
        if json_status_summary is not None:
            file_path = archive_dir / f"CactusTestProcedureSummary{filename_infix}.json"
            with open(file_path, "w") as f:
                f.write(json_status_summary)

        # Create reporting data json file
        if json_reporting_data is not None and reporting_data_filename_prefix is not None:
            file_path = archive_dir / f"{reporting_data_filename_prefix}{filename_infix}.json"
            with open(file_path, "w") as f:
                f.write(json_reporting_data)

        # The test procedure definition exactly as it was supplied to the runner
        if yaml_definition is not None:
            file_path = archive_dir / f"TestProcedureDefinition{filename_infix}.yaml"
            with open(file_path, "w") as f:
                f.write(yaml_definition)

        # Create human-readable warnings printout (omitted if no warnings)
        if warnings:
            file_path = archive_dir / f"warnings{filename_infix}.txt"
            with open(file_path, "w") as f:
                f.write(_format_warnings_txt(warnings))

        # Copy log files into the archive (use tail if larger than MAX_LOG_FILE_BYTES)
        for log_file_path in log_file_paths:
            log_file_name = get_file_name_no_extension(log_file_path)
            destination = archive_dir / f"{log_file_name}{filename_infix}.log"  # We are assuming .jsonl
            try:
                file_size = os.path.getsize(log_file_path)
                if file_size <= MAX_LOG_FILE_BYTES:
                    shutil.copyfile(log_file_path, destination)
                else:
                    logger.warning(
                        f"Log file {log_file_path} is {file_size} bytes; "
                        f"truncating to last {MAX_LOG_FILE_BYTES} bytes in archive."
                    )
                    with open(log_file_path, "rb") as src, open(destination, "wb") as dst:
                        src.seek(file_size - MAX_LOG_FILE_BYTES)
                        shutil.copyfileobj(src, dst)
            except Exception as exc:
                logger.error(f"Unable to copy {log_file_path} to {destination}", exc_info=exc)
                writeable_errors.append(f"Error fetching cactus logs for {log_file_path}: {exc}")

        # Copy request/response files from storage to archive
        copy_request_response_files_to_archive(archive_dir=archive_dir)

        # Create db dumps (schema + data)
        try:
            connection_string = get_postgres_dsn().replace("+psycopg", "")
        except DatabaseNotInitialisedError as err:
            raise DatabaseDumpError("Database is not initialised and therefore cannot be dumped") from err
        exectuable_name = "pg_dump"
        for dump_args, dump_filename in [
            (["--schema-only", "--no-owner", "--no-privileges"], f"EnvoyDBSchema{filename_infix}.dump"),
            (["--data-only", "--inserts", "--column-inserts"], f"EnvoyDB{filename_infix}.dump"),
        ]:
            dump_file = str(archive_dir / dump_filename)
            # This command isn't constructed from user input, so it should be safe to use subprocess.run (nosec B603)
            command = [exectuable_name, f"--dbname={connection_string}", "-f", dump_file, "--no-password"] + dump_args
            try:
                subprocess.run(command)  # nosec B603  # noqa: S603
            except FileNotFoundError as exc:
                logger.error(
                    f"Unable to create database snapshot ('{exectuable_name}' executable not found). Did you forget to install 'postgresql-client'?",  # noqa: E501
                    exc_info=exc,
                )
                writeable_errors.append(f"Error generating database dump: {exc}")

        # If we have some errors generating outputs - log them in the zip
        if writeable_errors:
            file_path = archive_dir / GENERATION_ERRORS_FILE_NAME
            with open(file_path, "w") as f:
                f.write("\n".join(writeable_errors))

        shutil.make_archive(str(output_path.with_suffix("")), "zip", archive_dir)


def safely_write_error_zip(errors: list[str]) -> Path:
    """Writes a ZIP file containing a single text file with the specified errors to a temporary path and returns it.
    Use this as a last result failover if unable to generate the output data.

    In the event that this fails - no exception will be raised - instead a plaintext error message will be written"""
    fd, path_str = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    dest_path = Path(path_str)
    try:
        with zipfile.ZipFile(dest_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr("errors.txt", "\n".join(errors))
    except Exception as exc:
        logger.error("Failure to safely generate an error zip.", exc_info=exc)
        dest_path.write_bytes(
            f"Complete failure to generate output zip with data {errors}\nException to follow\n{exc}".encode()
        )
    return dest_path


async def generate_json_reporting_data(
    runner_state: RunnerState,
    check_results: dict[str, CheckResult],
    readings: dict[ReadingType | dtos.SiteReadingTypeFinalReport, pd.DataFrame],
    reading_counts: dict[ReadingType | dtos.SiteReadingTypeFinalReport, int],
    sites: list[Site | dtos.SiteFinalReport],
    timeline: timeline.Timeline | None,
    errors: list[str],
    version: int = 1,
    warnings: list[WarningEntry] | None = None,
) -> str | None:
    created_at = datetime.now(UTC)

    try:
        # Repack readings into something serializable
        packed_readings = [
            PackedReadings(
                reading_type=k, readings_as_json=readings[k].to_json() if k in readings else None, reading_counts=v
            )
            for k, v in reading_counts.items()
        ]

        reporting_data = ReportingData.v(version)(
            created_at=created_at,  # ty:ignore[unknown-argument]
            runner_state=runner_state,  # ty:ignore[unknown-argument]
            check_results=check_results,  # ty:ignore[unknown-argument]
            readings=packed_readings,  # ty:ignore[unknown-argument]
            sites=sites,  # ty:ignore[unknown-argument]
            timeline=timeline,  # ty:ignore[unknown-argument]
            warnings=warnings if warnings is not None else [],  # ty:ignore[unknown-argument]
        )
        json_reporting_data = reporting_data.to_json()
    except Exception as exc:
        logger.error("Error generating reporting data. Omitting reporting data from final zip.", exc_info=exc)
        errors.append(f"Error generating reporting data: {exc}")
        json_reporting_data = None

    return json_reporting_data


async def finish_active_test(runner_state: RunnerState, backend: RunnerBackend) -> Path:  # noqa: C901
    """For the specified RunnerState - move the active test into a "Finished" state by writing the final ZIP
    to a temporary file. Raises NoActiveTestProcedureError if there isn't an active test procedure for the specified
    RunnerState

    If the active test is already finished - this will have no effect and will return the cached finished_zip_path

    Populates and then returns the finished_zip_path for the active test procedure"""

    now = datetime.now(UTC)
    errors: list[str] = []  # For capturing basic error information to encode in the zip to alert about missing content

    active_test_procedure = runner_state.active_test_procedure
    if not active_test_procedure:
        raise NoActiveTestProcedureError()

    if active_test_procedure.is_finished():
        logger.info(
            f"finish_active_test_procedure: active test procedure {active_test_procedure.name} is already finished"
        )
        return cast(Path, active_test_procedure.finished_zip_path)  # The is_finished() check guarantees it's not None

    logger.info(f"finish_active_test_procedure: '{active_test_procedure.name}' will be finished")

    capped_request_history = _cap_request_history(runner_state.request_history)

    # Run finalize-time warning analysers so status/reporting/zip all see the final warning set
    warnings = await backend.generate_warnings()
    append_warnings(warnings, active_test_procedure)

    # Collect status summary
    try:
        json_status_summary = (
            await get_active_runner_status(
                active_test_procedure=active_test_procedure,
                request_history=capped_request_history,
                last_client_interaction=runner_state.last_client_interaction,
                backend=backend,
                fail_message=runner_state.fail_message,
            )
        ).to_json()
    except Exception as exc:
        logger.error("Failure generating active runner status", exc_info=exc)
        errors.append(f"Failure generating active runner status: {exc}")
        json_status_summary = None

    check_results = {}
    # Determine all criteria check results
    if active_test_procedure.definition.criteria:
        try:
            check_results = await check.determine_check_results(
                active_test_procedure.definition.criteria.checks,
                active_test_procedure,
                backend,
                runner_state.request_history,
            )
        except Exception as exc:
            logger.error("Failed to determine check results", exc_info=exc)
            errors.append(f"Failed to determine check results: {exc}")
            check_results = {}

    # Add a "virtual" check covering XSD errors in incoming requests
    xsd_error_counts = [len(rh.body_xml_errors) for rh in runner_state.request_history if rh.body_xml_errors]
    if xsd_error_counts:
        xsd_check = CheckResult(
            False, f"Detected {sum(xsd_error_counts)} xsd errors over {len(xsd_error_counts)} request(s)."
        )
    else:
        xsd_check = CheckResult(True, "No XSD errors detected in any requests.")
    check_results["all-requests-xsd-valid"] = xsd_check

    # Add a "virtual" check covering the "fail message" that test procedures can raise
    if runner_state.fail_message:
        check_results["fail-message"] = CheckResult(False, runner_state.fail_message)

    # Figure out the testing timeline
    test_timeline: timeline.Timeline | None = None
    if active_test_procedure.started_at is not None:
        try:
            timeline_interval_seconds = 20
            test_timeline = await timeline.generate_timeline(
                backend=backend,
                start=active_test_procedure.started_at,
                interval_seconds=timeline_interval_seconds,
                end=now,
            )
            if not test_timeline.data_streams:
                test_timeline = None
        except Exception as exc:
            logger.error("Error generating test timeline data.", exc_info=exc)
            errors.append(f"Failed to generate test timeline: {exc}")
            test_timeline = None

    # Fetch raw DB data
    try:
        capped_runner_state = dataclasses.replace(runner_state, request_history=capped_request_history)

        serializable_content = await backend.generate_final_serializable_report_data()

        # Collect reporting state into json object
        reporting_data_version = CURRENT_REPORTING_DATA_VERSION
        json_reporting_data = await generate_json_reporting_data(
            runner_state=capped_runner_state,
            check_results=check_results,
            readings=serializable_content.serializable_readings,
            reading_counts=serializable_content.serializable_reading_counts,
            sites=serializable_content.serializable_sites,
            timeline=test_timeline,
            errors=errors,
            version=reporting_data_version,
            warnings=list(active_test_procedure.warnings.values()),
        )
        reporting_data_filename_prefix = f"ReportingData_v{reporting_data_version}"
    except Exception as exc:
        logger.error("Failed to generate reporting data", exc_info=exc)
        errors.append(f"Failed to generate reporting data: {exc}")
        json_reporting_data = None
        reporting_data_filename_prefix = None

    generation_timestamp = now.replace(microsecond=0)

    fd, zip_path_str = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    zip_path = Path(zip_path_str)

    write_zip_to_file(
        output_path=zip_path,
        json_status_summary=json_status_summary,
        json_reporting_data=json_reporting_data,
        log_file_paths=[
            LOG_FILE_ENVOY_SERVER,
            LOG_FILE_ENVOY_ADMIN,
            LOG_FILE_CACTUS_RUNNER,
        ],
        filename_infix=f"_{int(generation_timestamp.timestamp())}_{active_test_procedure.name}",
        reporting_data_filename_prefix=reporting_data_filename_prefix,
        errors=errors,
        warnings=list(active_test_procedure.warnings.values()),
        yaml_definition=active_test_procedure.yaml_definition,
    )
    active_test_procedure.finished_zip_path = zip_path
    active_test_procedure.finished_at = now
    return zip_path
