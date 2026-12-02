import http
import logging
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from email import message, policy
from itertools import groupby
from pathlib import Path
from typing import cast
from urllib.request import parse_http_list

from aiohttp import ContentTypeError, web
from cactus_schema.runner import (
    ClientInteraction,
    ClientInteractionType,
    InitResponseBody,
    ManualAction,
    ManualActionLog,
    ProceedResponse,
    RequestData,
    RequestEntry,
    RequestList,
    RunRequest,
    StartResponseBody,
    TestDefinition,
)
from cactus_test_definitions import CSIPAusVersion, TestProcedureDefinitionError, UnparseableVariableExpressionError
from cactus_test_definitions.client import ACTION_PARAMETER_SCHEMA, Action, TestProcedure
from cactus_test_definitions.client.actions import validate_action_parameters
from cactus_test_definitions.parameters import ParameterType
from envoy.server.api.depends.lfdi_auth import LFDIAuthDepends
from envoy.server.crud.common import convert_lfdi_to_sfdi

from cactus_runner.app import action, auth, event, finalize, proxy, status
from cactus_runner.app.check import first_failing_check
from cactus_runner.app.env import (
    DEV_SKIP_AUTHORIZATION_CHECK,
    ENVOY_PROXY_PREFIX,
    HEADER_MEDIA_ALL,
    HEADER_MEDIA_PARAM_NAME,
    HEADER_MEDIA_PARAM_VALUE,
    HEADER_MEDIA_TYPE,
    MAX_REQUEST_PAIRS,
    MOUNT_POINT,
    SERVER_URL,
)
from cactus_runner.app.requests_archive import (
    get_all_request_ids,
    prune_old_request_response_pairs,
    read_request_response_files,
    write_request_response_files,
)
from cactus_runner.app.schema_validator import validate_proxy_request_schema
from cactus_runner.app.shared import (
    APPKEY_BACKEND_PROVIDER,
    APPKEY_INITIALISED_CERTS,
    APPKEY_PROXY_LOCK,
    APPKEY_RUNNER_STATE,
)
from cactus_runner.app.uri import (
    calculate_proxy_uri,
    generate_default_well_known_file,
    generate_well_known_file,
    uri_proxy_path_extract,
)
from cactus_runner.models import (
    ActiveTestProcedure,
    ClientCertificateType,
    InitialisedCertificates,
    Listener,
    RunnerState,
    StepInfo,
)
from cactus_runner.plugin.backends.common import RunnerBackend
from cactus_runner.plugin.backends.context import generate_plugin_context
from cactus_runner.plugin.backends.hookspec import BackendProvider

logger = logging.getLogger(__name__)


@dataclass
class StartResult:
    success: bool
    status: http.HTTPStatus
    content_type: str
    content: str


async def attempt_apply_actions(
    actions: list[Action] | None, runner_state: RunnerState, backend: RunnerBackend
) -> None:
    if actions:
        for a in actions:
            await action.apply_action(a, runner_state, backend)


async def attempt_start_for_state(runner_state: RunnerState, provider: BackendProvider) -> StartResult:
    """Try to transition a runner_state to "started" from the "initialised" state. Returns a StartResult indicating
    the result of that attempt.

    Requires a runner state to be in the "initialised" state."""
    active_test_procedure = runner_state.active_test_procedure

    # We cannot start a test procedure if one hasn't been initialized
    if active_test_procedure is None:
        return StartResult(
            False,
            http.HTTPStatus.CONFLICT,
            "text/plain",
            "Unable to start non-existent test procedure. Try initialising a test procedure before continuing.",
        )

    # We cannot start a test procedure if any of the precondition checks are failing:
    if active_test_procedure.definition.preconditions:
        backend = await provider.create_backend(context=generate_plugin_context(active_test_procedure))
        check_failure = await first_failing_check(
            active_test_procedure.definition.preconditions.checks, active_test_procedure, backend
        )
        if check_failure:
            return StartResult(
                False,
                http.HTTPStatus.PRECONDITION_FAILED,
                "text/plain",
                f"Unable to start test procedure, pre condition check has failed: {check_failure.description}",
            )

    # We cannot start another test procedure if one is already running.
    # Check started_at since all listeners may have been removed after test completion
    if active_test_procedure.started_at is not None:
        return StartResult(
            False,
            http.HTTPStatus.CONFLICT,
            "text/plain",
            f"Test Procedure ({active_test_procedure.name}) already in progress. Starting another test procedure is not permitted.",  # noqa: E501
        )

    # Update last client interaction
    now = datetime.now(UTC)
    runner_state.client_interactions.append(
        ClientInteraction(interaction_type=ClientInteractionType.TEST_PROCEDURE_START, timestamp=now)
    )
    active_test_procedure.started_at = now

    # Fire any precondition actions
    if active_test_procedure.definition.preconditions:
        await attempt_apply_actions(active_test_procedure.definition.preconditions.actions, runner_state, backend)

    # Activate the first listener
    await action.action_enable_steps(active_test_procedure, {"steps": [active_test_procedure.listeners[0].step]})

    logger.info(
        f"Test Procedure '{active_test_procedure.name}' started.",
        extra={"test_procedure": active_test_procedure.name},
    )

    runner_state.active_test_procedure = active_test_procedure

    return StartResult(
        True,
        http.HTTPStatus.OK,
        "application/json",
        StartResponseBody(
            status="Test procedure started.",
            test_procedure=active_test_procedure.name,
            timestamp=datetime.now(UTC),
        ).to_json(),
    )


async def setup_test_procedure_from_request(
    run_request: RunRequest,
    client_lfdi: str,
    client_aggregator_id: str,
    client_type: ClientCertificateType,
) -> ActiveTestProcedure:
    """Create an ActiveTestProcedure from a RunRequest.

    Args:
        run_request: The run request containing test definition and metadata
        client_lfdi: The LFDI of the client certificate
        client_aggregator_id: The aggregator ID for the client
        client_type: The type of client certificate (AGGREGATOR or DEVICE)

    Returns:
        Configured ActiveTestProcedure instance

    Raises:
        ValueError: If test procedure definition is invalid
    """
    # Get the definition of the test procedure
    try:
        definition = TestProcedure.from_yaml(run_request.test_definition.yaml_definition)
        if isinstance(definition, list):
            raise ValueError("Definition must be a TestProcedure instance and not list[TestProcedure]")
    except Exception as err:
        raise ValueError(f"Received invalid test procedure definition {err}") from err

    # Create listeners for all test procedure events
    listeners = []
    for step_name, step in definition.steps.items():
        listeners.append(Listener(step=step_name, event=step.event, actions=step.actions))

    # Set steps to pending (no created/finished time)
    step_status = {step: StepInfo() for step in definition.steps.keys()}

    # Create and return the ActiveTestProcedure
    return ActiveTestProcedure(
        name=run_request.test_definition.test_procedure_id,
        definition=definition,
        yaml_definition=run_request.test_definition.yaml_definition,
        csip_aus_version=CSIPAusVersion(run_request.run_group.csip_aus_version),
        initialised_at=datetime.now(tz=UTC),
        started_at=None,  # Test hasn't started yet
        listeners=listeners,
        step_status=step_status,
        client_lfdi=client_lfdi,
        client_sfdi=convert_lfdi_to_sfdi(client_lfdi),
        client_aggregator_id=client_aggregator_id,
        client_certificate_type=client_type,
        run_id=run_request.run_id,
        pen=run_request.test_config.pen,
        subscription_domain=run_request.test_config.subscription_domain,
        is_static_url=run_request.test_config.is_static_url,
        run_group_id=run_request.run_group.run_group_id,
        run_group_name=run_request.run_group.name,
        user_id=run_request.test_user.user_id,
        user_name=run_request.test_user.name,
    )


async def initialize_next_test(
    run_request: RunRequest,
    client_lfdi: str,
    client_aggregator_id: str,
    client_certificate_type: ClientCertificateType,
    runner_state: RunnerState,
    provider: BackendProvider,
) -> bool:
    """Initialize the next test procedure in a playlist, reusing the certificate details captured at initialisation.

    Returns True if the test was immediately started (immediate_start), False otherwise.

    Raises:
        ValueError: If the test procedure definition is invalid
        action.FailedActionError/action.UnknownActionError: If an init action fails
        RuntimeError: If an immediate start was required but failed
    """
    runner_state.client_interactions.append(
        ClientInteraction(interaction_type=ClientInteractionType.TEST_PROCEDURE_INIT, timestamp=datetime.now(UTC))
    )

    runner_state.active_test_procedure = await setup_test_procedure_from_request(
        run_request, client_lfdi, client_aggregator_id, client_certificate_type
    )

    logger.info(f"Test Procedure '{runner_state.active_test_procedure.name}' initialised (playlist).")

    # Apply init_actions and handle immediate_start
    is_started = False
    backend = await provider.create_backend(generate_plugin_context(runner_state.active_test_procedure))
    if runner_state.active_test_procedure.definition.preconditions:
        await attempt_apply_actions(
            runner_state.active_test_procedure.definition.preconditions.init_actions, runner_state, backend
        )

        if runner_state.active_test_procedure.definition.preconditions.immediate_start:
            start_result = await attempt_start_for_state(runner_state, provider)
            if not start_result.success:
                raise RuntimeError(f"Unable to trigger immediate start: {start_result.content}")
            is_started = True

    return is_started


async def initialise_handler(request: web.Request) -> web.Response:  # noqa: C901
    """Handler for initialise requests.

    Sent by the orchestrator to initialise a test procedure.

    The following initialization steps are performed:

    1. All tables in the database are truncated
    2. Register the aggregator (along with its certificate)
    3. Apply database preconditions
    4. Trigger the envoy server to start with the correction configuration.

    Args:
        request: An aiohttp.web.Request instance, the body of the request should be a json encoded instance
        of 'RunRequest'.

    Returns:
        aiohttp.web.Response:
        201 (Created) The body contains a simple json message (status msg, test name and timestamp, is_started) or
        400 (Bad Request) if a RunRequest instance can't be instantiated from the json request body or
        409 (Conflict) if there is already a test procedure initialised or
        400 (Bad Request) if both aggregator and device certificates supplied for neither supplied or
        400 (Bad Request) if invalid test procedure definition supplied or
        412 (Precondition Failed) if an error occurred when applying the test procedure preconditions or
        409 (Conflict)/412 (Precondition Failed) if a test with immediate start failed to start
    """
    try:
        raw_json = await request.text()
    except ContentTypeError:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text="Missing JSON body")

    try:
        run_request = RunRequest.from_json(raw_json)
        if isinstance(run_request, list):
            raise ValueError("Expected a single RunRequest, not a list")
    except Exception as e:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST, text=f"Unable to parse JSON body to RunRequest instance {e}"
        )

    active_test_procedure = request.app[APPKEY_RUNNER_STATE].active_test_procedure
    # We cannot initialise another test procedure if one is already active
    if active_test_procedure is not None:
        return web.Response(
            status=http.HTTPStatus.CONFLICT,
            text=f"Test Procedure ({active_test_procedure.name}) already active. Initialising another test procedure is not permitted.",  # noqa: E501
        )

    # Update last client interaction
    request.app[APPKEY_RUNNER_STATE].client_interactions.append(
        ClientInteraction(interaction_type=ClientInteractionType.TEST_PROCEDURE_INIT, timestamp=datetime.now(UTC))
    )

    # Reset backend state
    # This must happen before the aggregator is registered or any test preconditions applied
    provider = request.app[APPKEY_BACKEND_PROVIDER]
    backend_no_context = await provider.create_backend(context=None)
    logger.debug("Resetting backend state")
    await backend_no_context.reset_state()

    # Get the certificate of the aggregator to register
    aggregator_certificate = run_request.run_group.test_certificates.aggregator
    if aggregator_certificate is None:
        aggregator_lfdi = None
        logger.info("No aggregator certificate is loaded. All EndDevice's must be registered via a device certificate")
    else:
        aggregator_lfdi = LFDIAuthDepends.generate_lfdi_from_pem(aggregator_certificate)
        logger.info(f"Aggregator will created with certificate lfdi {aggregator_lfdi}.")

    # Get the device certificate to register
    device_certificate = run_request.run_group.test_certificates.device
    if device_certificate is None:
        device_lfdi = None
        logger.info("No device certificate is loaded. All EndDevice's must be registered via aggregator certificate")
    else:
        device_lfdi = LFDIAuthDepends.generate_lfdi_from_pem(device_certificate)
        logger.info(f"Device certificates will only be supported with certificate lfdi {device_lfdi}.")

    subscription_domain = run_request.test_config.subscription_domain
    if subscription_domain is None:
        logger.info("Subscriptions will NOT be creatable - no valid domain (subscription_domain not set)")
    else:
        sanitized_subscription_domain = subscription_domain.replace("\n", "").replace("\r", "")
        logger.info(f"Subscriptions will restricted to the FQDN '{sanitized_subscription_domain}'")

    if run_request.run_id is None:
        logger.info("No run ID has been assigned to this test.")
    else:
        logger.info(f"run ID {run_request.run_id} has been assigned to this test.")

    # Need EITHER device certificate or an aggregator certificate. Can't run both.
    if device_lfdi is not None and aggregator_lfdi is not None:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST,
            text="Cannot use 'aggregator_certificate' and 'device_certificate' at the same time.",
        )
    elif device_lfdi is None and aggregator_lfdi is None:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST, text="Need one of 'aggregator_certificate' or 'device_certificate'."
        )

    # Now install the certificate we intend to use
    client_aggregator_id = await backend_no_context.register_aggregator(
        lfdi=aggregator_lfdi, subscription_domain=subscription_domain
    )
    if aggregator_lfdi is None:
        client_type = ClientCertificateType.DEVICE
        client_lfdi = cast(str, device_lfdi)  # we know its set due to checks above
        client_certificate = cast(str, device_certificate)  # we know its set due to checks above
    else:
        client_type = ClientCertificateType.AGGREGATOR
        client_lfdi = aggregator_lfdi  # we know its set due to checks above
        client_certificate = cast(str, aggregator_certificate)  # we know its set due to checks above
    logger.info(f"Registering a {client_type} certificate {client_lfdi} under aggregator id {client_aggregator_id}")

    # Save the certificate details for later request validation and playlist advancement
    request.app[APPKEY_INITIALISED_CERTS].client_certificate_type = client_type
    request.app[APPKEY_INITIALISED_CERTS].client_lfdi = client_lfdi
    request.app[APPKEY_INITIALISED_CERTS].client_certificate = client_certificate
    request.app[APPKEY_INITIALISED_CERTS].client_aggregator_id = client_aggregator_id

    # Setup the test procedure
    try:
        active_test_procedure = await setup_test_procedure_from_request(
            run_request, client_lfdi, client_aggregator_id, client_type
        )
    except ValueError as e:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST,
            text=str(e),
        )

    logger.info(
        f"Test Procedure '{active_test_procedure.name}' initialised.",
        extra={"test_procedure": active_test_procedure.name},
    )

    request.app[APPKEY_RUNNER_STATE].active_test_procedure = active_test_procedure

    # if this test has "init_actions" - now is the time to fire them
    if active_test_procedure.definition.preconditions:
        try:
            backend = await provider.create_backend(context=generate_plugin_context(active_test_procedure))
            await attempt_apply_actions(
                active_test_procedure.definition.preconditions.init_actions,
                request.app[APPKEY_RUNNER_STATE],
                backend,
            )
        except (action.FailedActionError, action.UnknownActionError) as e:
            return web.Response(
                status=http.HTTPStatus.PRECONDITION_FAILED,
                text=f"Failed to apply preconditions {e}",
                content_type="text/plain",
            )

    # if this test is marked as immediate_start - we can trigger the "start" now
    is_started = False
    if (
        active_test_procedure.definition.preconditions
        and active_test_procedure.definition.preconditions.immediate_start
    ):
        is_started = True
        start_result = await attempt_start_for_state(
            request.app[APPKEY_RUNNER_STATE], request.app[APPKEY_BACKEND_PROVIDER]
        )
        if not start_result.success:
            logger.error(f"Unable to trigger immediate start: {start_result.content}")
            return web.Response(
                status=start_result.status,
                text=f"Unable to trigger immediate start: {start_result.content}",
                content_type="text/plain",
            )

    body = InitResponseBody(
        status="Test procedure initialised.",
        test_procedure=run_request.test_definition.test_procedure_id,
        timestamp=datetime.now(UTC),
        is_started=is_started,
    )
    return web.Response(status=http.HTTPStatus.CREATED, content_type="application/json", text=body.to_json())


async def start_handler(request: web.Request) -> web.Response:
    """Handler for start requests.

    This handler enables the first listener in the test procedure.

    Args:
        request: An aiohttp.web.Request instance.

    Returns:
        aiohttp.web.Response: The body contains a simple json message (status msg, test name and timestamp) or
        409 (Conflict) if there is no initialised test procedure or
        409 (Conflict) if the test procedure already has enabled listeners (and has presumably already been started)
    """

    result = await attempt_start_for_state(request.app[APPKEY_RUNNER_STATE], request.app[APPKEY_BACKEND_PROVIDER])
    return web.Response(status=result.status, text=result.content, content_type=result.content_type)


async def finalize_handler(request: web.Request) -> web.FileResponse | web.Response:
    """Handler for finalize requests.

    Finalises the test procedure and returns test artifacts in response as a zipped archive.

    The archive contains the following test procedure artifacts,

    - Test Procedure Summary ('test_procedure_summary.json')
    - The runners log ('cactus_runner.jsonl')
    - The utility server log ('envoy.jsonl')
    - A utility server database dump ('envoy_db.dump')

    Args:
        request: An aiohttp.web.Request instance.

    Returns:
        aiohttp.web.Response: The body contains the zipped artifacts from the test procedure run or
        a 400 (Bad Request) if there is no test procedure in progress.
    """
    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]

    if runner_state.active_test_procedure is not None:
        finalized_test_procedure_name = runner_state.active_test_procedure.name
        zip_path: Path | None = None
        # This will either force the active test procedure to finish
        # (or it will return the results of an earlier finish)
        provider = request.app[APPKEY_BACKEND_PROVIDER]
        backend = await provider.create_backend(generate_plugin_context(runner_state.active_test_procedure))
        try:
            zip_path = await finalize.finish_active_test(runner_state, backend)
        except Exception as exc:
            logger.error("Exception trying to finish_active_test. Will yield error zip", exc_info=exc)
            zip_path = finalize.safely_write_error_zip([f"Exception generating zip: {exc}"])

        # Clear the active test procedure and request history
        runner_state.fail_message = None
        runner_state.active_test_procedure = None
        runner_state.request_history.clear()

        logger.info(
            f"Test Procedure '{finalized_test_procedure_name}' finalized",
            extra={"test_procedure": finalized_test_procedure_name},
        )

        # Determine zip filename
        generation_timestamp = datetime.now(UTC).replace(microsecond=0)
        zip_filename = (
            f"CactusTestProcedureArtifacts_{generation_timestamp.isoformat()}_{finalized_test_procedure_name}.zip"
        )

        return web.FileResponse(
            zip_path,
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": f'attachment; filename="{zip_filename}"',
            },
        )
    else:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST,
            text="ERROR: Unable to finalize test procedure. No test procedure in progress.",
        )


async def next_test_handler(request: web.Request) -> web.Response:
    """Handler for next-test requests.

    POST /next-test

    Sent by the orchestrator (after finalising the previous test) to advance a playlist to the next test.
    Performs a partial database reset (preserving aggregator/certificate registrations) and then initialises
    the supplied test procedure, reusing the certificate details captured at initialisation.

    Args:
        request: An aiohttp.web.Request instance, the body of the request should be a json encoded instance
        of 'RunRequest'.

    Returns:
        aiohttp.web.Response:
        201 (Created) The body contains a simple json message (status msg, test name and timestamp, is_started) or
        400 (Bad Request) if a single RunRequest instance can't be instantiated from the json request body or
        400 (Bad Request) if invalid test procedure definition supplied or
        409 (Conflict) if a test procedure is currently active (it must be finalized first) or
        409 (Conflict) if the runner has never been initialised (no certificate details to reuse) or
        412 (Precondition Failed) if an error occurred when applying preconditions or triggering immediate start
    """
    try:
        raw_json = await request.text()
    except ContentTypeError:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text="Missing JSON body")

    try:
        run_request = RunRequest.from_json(raw_json)
        if isinstance(run_request, list):
            raise ValueError("Expected a single RunRequest, not a list")
    except Exception as e:
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST, text=f"Unable to parse JSON body to RunRequest instance {e}"
        )

    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]
    active_test_procedure = runner_state.active_test_procedure
    if active_test_procedure is not None:
        return web.Response(
            status=http.HTTPStatus.CONFLICT,
            text=f"Test Procedure ({active_test_procedure.name}) still active. It must be finalized before advancing to the next test.",  # noqa: E501
        )

    certs: InitialisedCertificates = request.app[APPKEY_INITIALISED_CERTS]
    if certs.client_lfdi is None or certs.client_aggregator_id is None or certs.client_certificate_type is None:
        return web.Response(
            status=http.HTTPStatus.CONFLICT,
            text="Runner has not been initialised. A test procedure must be initialised before advancing.",
        )

    # Do a partial clear of the DB for the next test (preserves aggregator/certs)
    provider = request.app[APPKEY_BACKEND_PROVIDER]
    backend = await provider.create_backend(context=None)
    await backend.reset_playlist_state()

    try:
        is_started = await initialize_next_test(
            run_request,
            certs.client_lfdi,
            certs.client_aggregator_id,
            certs.client_certificate_type,
            runner_state,
            provider,
        )
    except ValueError as e:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text=str(e))
    except (action.FailedActionError, action.UnknownActionError) as e:
        return web.Response(
            status=http.HTTPStatus.PRECONDITION_FAILED,
            text=f"Failed to apply preconditions {e}",
            content_type="text/plain",
        )
    except RuntimeError as e:
        return web.Response(status=http.HTTPStatus.PRECONDITION_FAILED, text=str(e), content_type="text/plain")

    body = InitResponseBody(
        status="Test procedure initialised.",
        test_procedure=run_request.test_definition.test_procedure_id,
        timestamp=datetime.now(UTC),
        is_started=is_started,
    )
    return web.Response(status=http.HTTPStatus.CREATED, content_type="application/json", text=body.to_json())


async def health_handler(request: web.Request) -> web.Response:
    """Handler for health requests. Serves a HTTP 200 if the Runner is fully operational - HTTP 503 otherwise

    Returns:
        aiohttp.web.Response: No response body - Either a HTTP 200 on success or 503 on failure.
    """
    provider = request.app[APPKEY_BACKEND_PROVIDER]
    backend = await provider.create_backend(context=None)
    if await backend.is_healthy():
        return web.Response(status=http.HTTPStatus.OK)
    else:
        return web.Response(status=http.HTTPStatus.SERVICE_UNAVAILABLE)


async def status_handler(request: web.Request) -> web.Response:
    """Handler for status requests; returns the status of runner.

    Args:
        request: An aiohttp.web.Request instance.

    Returns:
        aiohttp.web.Response: The body (json) contains the status of the runner.
        This will be cropped to the last 15 mins of requests and timeline data to ensure UI does not slow down.
    """
    runner_state = request.app[APPKEY_RUNNER_STATE]

    if runner_state.active_test_procedure is not None:
        provider = request.app[APPKEY_BACKEND_PROVIDER]
        backend = await provider.create_backend(context=generate_plugin_context(runner_state.active_test_procedure))
        runner_status = await status.get_active_runner_status(
            active_test_procedure=runner_state.active_test_procedure,
            request_history=runner_state.request_history,
            last_client_interaction=runner_state.last_client_interaction,
            backend=backend,
            fail_message=runner_state.fail_message,
            crop_minutes=15,
        )

    else:
        runner_status = status.get_runner_status(last_client_interaction=runner_state.last_client_interaction)
        logger.warning("Status of non-existent test procedure requested.")

    return web.Response(status=http.HTTPStatus.OK, content_type="application/json", text=runner_status.to_json())


async def get_request_raw_data_handler(request: web.Request) -> web.Response:
    """
    GET /request/{request_id}

    Retrieve raw request/response data for a specific request ID.

    Returns:
        JSON response with request and response content, or 404 if not found.
    """
    try:
        request_id = int(request.match_info["request_id"])
    except (KeyError, ValueError):
        request_data = RequestData(request_id=-1, request=None, response=None)
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST, content_type="application/json", text=request_data.to_json()
        )

    request_content, response_content = read_request_response_files(request_id)

    if request_content is None and response_content is None:
        return web.Response(status=http.HTTPStatus.NOT_FOUND, content_type="application/json")

    request_data = RequestData(request_id=request_id, request=request_content, response=response_content)

    return web.Response(status=http.HTTPStatus.OK, content_type="application/json", text=request_data.to_json())


async def list_request_ids_handler(request: web.Request) -> web.Response:
    """
    GET /requests

    List all available request IDs.

    Returns:
        JSON response with list of request IDs.
    """
    request_ids = get_all_request_ids()

    request_list = RequestList(request_ids=request_ids, count=len(request_ids))

    return web.Response(status=http.HTTPStatus.OK, content_type="application/json", text=request_list.to_json())


# RFC 9110 12.4.2 qvalue
QVALUE_PATTERN = re.compile(r"0(\.\d{0,3})?|1(\.0{0,3})?")


def parse_media_type_header(raw_value: str) -> tuple[str, dict]:
    """Parse a Content-Type-like field value into a normalized (type/subtype, params) pair.

    Args:
        raw_value: raw Content-Type header

    Returns:
        (type/subtype, params) where
        - type/subtype -> lowercased
        - parameter names -> lowercased
        - parameter values -> unquoted if quoted
    """
    msg = message.Message(policy=policy.default)
    # Reassign arg to Content-Type field
    msg["Content-Type"] = raw_value or ""

    # Message api normalizes the media type to lowercase
    ctype = msg.get_content_type()

    # Returning the param pairs from the supplied
    params = dict()
    for k, v in (msg.get_params() or [])[1:]:
        params[(k or "").lower()] = v

    return ctype.lower(), params


def media_type_header_check(raw_value: str) -> bool:
    """Performs checking on an individually supplied media type header e.g. content-type or accept."""
    ctype, params = parse_media_type_header(raw_value)
    if ctype != HEADER_MEDIA_TYPE:
        return False

    # Here the parameter value is case sensitive.
    return params.get(HEADER_MEDIA_PARAM_NAME.lower()) == HEADER_MEDIA_PARAM_VALUE


def accept_header_check(raw_value: str) -> bool:
    """Performs checking on a raw Accept header, which is a comma separated list of media ranges that may each carry
    an RFC 9110 quality value (e.g. "application/sep+xml;csipaus=v1.3;q=0.5, application/sep+xml;csipaus=v1.2").

    The server only offers a single media type so the relative preference between list entries is irrelevant - this
    passes if ANY entry names the supported media type with a nonzero weight. A weight of 0 means "not acceptable" and
    an entry with a malformed weight doesn't indicate support.
    """
    for media_range in parse_http_list(raw_value):
        if not media_type_header_check(media_range):
            continue

        _, params = parse_media_type_header(media_range)
        weight = params.get("q", "1")
        if QVALUE_PATTERN.fullmatch(weight) and float(weight) > 0:
            return True

    return False


async def media_headers_check(request: web.Request) -> list[tuple[http.HTTPStatus, str]]:
    """Performs media type checks.

    If an accept header is missing on get requests, an error is generated
    If a content-type is missing on put or post requests, an error is generated
    If a header value is provided on any requests for either content-type and accept that doesn't match
    that supported by the server, an error is generated regardless if it is used in the context of the
    request method. An accept header matches if it lists the supported media type amongst its (possibly
    weighted) entries - see accept_header_check.

    Args:
        request: request to be proxied through to the utility server.

    Returns:
        list of tuples with expected return status and explanation for response body
    """
    # Fail the request if the incorrect media type headers supplied
    headers = request.headers.copy()
    accept = headers.get("accept")
    accept_sanitized = accept.replace("\r", "").replace("\n", "") if accept else accept
    content_type = headers.get("content-type")
    content_type_sanitized = content_type.replace("\r", "").replace("\n", "") if content_type else content_type

    # Collect erroring outcomes
    results = []

    if not accept and request.method in ["GET"]:
        msg = f"Request header 'Accept' missing; should be 'Accept: {HEADER_MEDIA_ALL}"
        logger.error(msg)
        results.append((http.HTTPStatus.BAD_REQUEST, msg))

    if not content_type and request.method in ["POST", "PUT"]:
        msg = f"Request header 'Content-Type' missing; should be 'Content-Type: {HEADER_MEDIA_ALL}"
        logger.error(msg)
        results.append((http.HTTPStatus.BAD_REQUEST, msg))

    if accept and not accept_header_check(accept):
        msg = f"Request header 'Accept: {accept_sanitized}' incorrect; should be 'Accept: {HEADER_MEDIA_ALL}'"
        logger.error(msg)
        results.append((http.HTTPStatus.NOT_ACCEPTABLE, msg))

    if content_type and not media_type_header_check(content_type):
        # Even if Content-Type didn't need to be provided and was then it should match the required media type
        msg = (
            f"Request header 'Content-Type: {content_type_sanitized}' incorrect; "
            f"should be 'Content-Type: {HEADER_MEDIA_ALL}'"
        )
        logger.error(msg)
        results.append((http.HTTPStatus.UNSUPPORTED_MEDIA_TYPE, msg))

    # Collate results by joining messages per response code
    results.sort(key=lambda x: x[0])
    grouped = groupby(results, key=lambda x: x[0])
    collated = [(k, "\n".join([v[1] for v in group])) for (k, group) in grouped]

    return collated


async def proxied_request_handler(request: web.Request) -> web.Response:
    """Handler for requests that should be forwarded to the utility server.

    The handler also logs all requests to `request.app[APPKEY_RUNNER_STATE].request_history`, tagging
    them with the test procedure step if appropriate otherwise with "IGNORED" if they didn't
    contribute to the progress of the test procedure.

    Requests are not forwarded if there is no active test procedure. Without an active test
    procedure there is no where to record the history of requests which could complicate
    interpreting test artifacts.

    Before forwarding any request to the utility server, the handler performs an authorization check,
    comparing the forwarded certificate (request object) and the aggregator registered with
    the utility server. This check can be disabled by setting the environment variable
    `DEV_SKIP_AUTHORIZATION_CHECK` to True.

    Args:
        request: An aiohttp.web.Request instance.

    Returns:
        aiohttp.web.Response: The forwarded response from the utility server or
        a 403 (forbidden) if the handler's authorization check fails.
    """
    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]
    active_test_procedure = runner_state.active_test_procedure

    # Don't proxy requests if there is no active test procedure
    if active_test_procedure is None:
        logger.error(
            f"Request (path={request.path}) not forwarded. An active test procedure is required before requests are proxied."  # noqa: E501
        )
        return web.Response(
            status=http.HTTPStatus.BAD_REQUEST, text="Unable to handle request. An active test procedure is required."
        )

    if active_test_procedure.is_finished():
        logger.error(
            f"Request (path={request.path}) not forwarded. {active_test_procedure.name} has been marked as finished."
        )
        return web.Response(
            status=http.HTTPStatus.GONE,
            text=f"{active_test_procedure.name} has been marked as finished. This request will not be logged.",
        )

    # Store timestamp of when the request was received
    request_timestamp = datetime.now(UTC)

    # Fail the request if the incorret media type headers are supplied
    if header_problems := await media_headers_check(request):
        # Send the lowest order response header
        res_status, res_msg = header_problems[0]
        return web.Response(status=res_status, text=res_msg)

    # Only proceed if authorized
    if not (DEV_SKIP_AUTHORIZATION_CHECK or auth.request_is_authorized(request=request)):
        return web.Response(
            status=http.HTTPStatus.FORBIDDEN, text="Forwarded certificate does not match for registered aggregator"
        )

    # Update last client interaction - replace rather than append to avoid unbounded list growth
    new_interaction = ClientInteraction(
        interaction_type=ClientInteractionType.PROXIED_REQUEST, timestamp=request_timestamp
    )
    if (
        runner_state.client_interactions
        and runner_state.client_interactions[-1].interaction_type == ClientInteractionType.PROXIED_REQUEST
    ):
        runner_state.client_interactions[-1] = new_interaction
    else:
        runner_state.client_interactions.append(new_interaction)

    # Determine paths, url and HTTP method
    proxy_parts = uri_proxy_path_extract(MOUNT_POINT, ENVOY_PROXY_PREFIX, request)
    relative_url = proxy_parts.path
    remote_url = calculate_proxy_uri(SERVER_URL, proxy_parts, active_test_procedure.proxy_route_overrides)
    method = request.method
    logger.debug(f"{relative_url=} {remote_url=} {method=}")

    # Fire "before request" event trigger, proxy, then fire "after request" event trigger.
    # The lock serialises this entire block so concurrent device requests cannot interleave.
    async with request.app[APPKEY_PROXY_LOCK]:
        provider = request.app[APPKEY_BACKEND_PROVIDER]
        backend = await provider.create_backend(generate_plugin_context(active_test_procedure))
        trigger_handled = await event.handle_event_trigger(
            trigger=event.generate_client_request_trigger(proxy_parts, mount_point=MOUNT_POINT, before_serving=True),
            runner_state=runner_state,
            backend=backend,
        )

        # Proxy the request to the utility server
        proxy_result = await proxy.proxy_request(
            request=request,
            remote_url=remote_url,
            relative_url=relative_url,
            active_test_procedure=active_test_procedure,
        )

        # Fire "after request" event trigger (only if an event didn't handle the before event)
        if not trigger_handled:
            backend = await provider.create_backend(generate_plugin_context(active_test_procedure))
            trigger_handled = await event.handle_event_trigger(
                trigger=event.generate_client_request_trigger(
                    proxy_parts, mount_point=MOUNT_POINT, before_serving=False
                ),
                runner_state=runner_state,
                backend=backend,
            )

    # There will only ever be a maximum of 1 entry in this list
    # The request events will only trigger a max of one listener
    step_name: str = event.INIT_STAGE_STEP_NAME
    if active_test_procedure.is_started():
        step_name = event.UNMATCHED_STEP_NAME
    if trigger_handled:
        handling_listener = trigger_handled[0]
        step_name = handling_listener.step

    # check any request body for schema validity (assumption being that it's XML)
    body_xml_errors = validate_proxy_request_schema(proxy_result)

    # Generate sequential request ID
    request_id = len(runner_state.request_history)

    # Record in request history
    request_entry = RequestEntry(
        url=remote_url,
        path=relative_url,
        method=http.HTTPMethod(method),
        status=http.HTTPStatus(proxy_result.response.status),
        timestamp=request_timestamp,
        step_name=step_name,
        body_xml_errors=body_xml_errors,
        request_id=request_id,
    )
    runner_state.request_history.append(request_entry)

    # Write request/response files to disk, then prune the oldest pair out of the rolling window
    write_request_response_files(request_id=request_id, proxy_result=proxy_result, entry=request_entry)
    prune_old_request_response_pairs(current_request_id=request_id, max_pairs=MAX_REQUEST_PAIRS)

    return proxy_result.response


async def proceed_handler(request: web.Request) -> web.Response:
    """Handles a proceed (with test) signal

    GET /proceed

    There must be an active test that is not finished for the proceed to be handled.

    This is manual intervention step i.e. not a request sent by the client device.
    This means the following part of the runner state won't be updated:
    - client interactions
    - request history

    Returns:
        aiohttp.web.Response: With a JSON body containing a ProceedResponse.
    """

    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]
    active_test_procedure = runner_state.active_test_procedure
    provider: BackendProvider = request.app[APPKEY_BACKEND_PROVIDER]

    # It shouldn't be possible to send a 'proceed' if there is no active test procedure
    if active_test_procedure is None:
        msg = "'Proceed' signal ignored. No active test procedure."  # noqa: E501
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text=msg)

    if active_test_procedure.is_finished():
        msg = "'Proceed' signal ignored. Test procedure has been finalised."
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.GONE, text=msg)

    backend = await provider.create_backend(generate_plugin_context(active_test_procedure))
    trigger_handled = await event.handle_event_trigger(
        trigger=event.generate_proceed_trigger(),
        runner_state=runner_state,
        backend=backend,
    )

    body = ProceedResponse(handled=bool(trigger_handled)).to_json()
    return web.Response(status=http.HTTPStatus.OK, content_type="application/json", text=body)


async def test_definition_handler(request: web.Request) -> web.Response:
    """Returns the definition of the active test procedure, exactly as it was supplied at initialise/next-test.

    GET /test_definition

    Returns:
        aiohttp.web.Response: 200 with a JSON TestDefinition body or
        400 (Bad Request) if there is no active test procedure
    """
    active_test_procedure = request.app[APPKEY_RUNNER_STATE].active_test_procedure
    if active_test_procedure is None:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text="No active test procedure.")

    body = TestDefinition(
        test_procedure_id=active_test_procedure.name, yaml_definition=active_test_procedure.yaml_definition
    ).to_json()
    return web.Response(status=http.HTTPStatus.OK, content_type="application/json", text=body)


async def manual_action_handler(request: web.Request) -> web.Response:
    """Applies a single action to the active test procedure, independent of the test procedure's steps.

    POST /manual_action

    Like 'proceed', this is a manual intervention (not a request sent by the client device) so client interactions
    and request history aren't updated. The action is validated against the test definition's action schema and then
    applied. Every action that is applied (successfully or not) is recorded in the manual_action_history.

    Returns:
        aiohttp.web.Response: A text/plain message with HTTP status of
        200 (OK) if the action was applied or
        400 (Bad Request) if there is no active test procedure or the action is invalid or
        410 (Gone) if the active test procedure has finished or
        409 (Conflict) if the action was valid but failed when applied (eg: creating a control before the client has
        registered an EndDevice)
    """
    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]
    active_test_procedure = runner_state.active_test_procedure
    provider: BackendProvider = request.app[APPKEY_BACKEND_PROVIDER]

    if active_test_procedure is None:
        msg = "Manual action ignored. No active test procedure."
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text=msg)

    if active_test_procedure.is_finished():
        msg = "Manual action ignored. Test procedure has been finalised."
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.GONE, text=msg)

    try:
        manual_action = ManualAction.from_json(await request.text())
        if isinstance(manual_action, list):
            raise ValueError("Expected a single ManualAction, not a list.")
    except Exception as exc:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text=f"Unable to parse body as ManualAction: {exc}")

    # Action.__post_init__ replaces variable expressions in place - copy so the logged ManualAction stays serialisable
    try:
        to_apply = Action(type=manual_action.action_id, parameters=deepcopy(manual_action.parameters))
        parameter_schema = ACTION_PARAMETER_SCHEMA.get(to_apply.type, {})
        for name, value in to_apply.parameters.items():
            # JSON has no datetime type - DateTime params will arrive as ISO 8601 strings
            if name in parameter_schema and parameter_schema[name].expected_type == ParameterType.DateTime:
                if isinstance(value, str):
                    parsed = datetime.fromisoformat(value)
                    if parsed.tzinfo is None:
                        raise ValueError(f"Parameter {name} must be a timezone aware datetime. Got '{value}'.")
                    to_apply.parameters[name] = parsed
        validate_action_parameters(active_test_procedure.name, "ManualAction", to_apply)
    except (TestProcedureDefinitionError, UnparseableVariableExpressionError, ValueError) as exc:
        return web.Response(status=http.HTTPStatus.BAD_REQUEST, text=f"Invalid manual action: {exc}")

    log = ManualActionLog(action=manual_action, executed_at=datetime.now(UTC), error=None)
    backend = await provider.create_backend(generate_plugin_context(active_test_procedure))
    try:
        await action.apply_action(to_apply, runner_state, backend)
    except action.FailedActionError as exc:
        log.error = str(exc)
    active_test_procedure.manual_action_history.append(log)

    if log.error is not None:
        logger.error(f"Manual action {manual_action.action_id} failed: {log.error}")
        return web.Response(status=http.HTTPStatus.CONFLICT, text=log.error)

    return web.Response(status=http.HTTPStatus.OK, text=f"Manual action {manual_action.action_id} applied.")


async def csipaus_wellknown_handler(request: web.Request) -> web.Response:
    """Handler for .well-known requests. Returns the .well-known file for the current active test (or prefills in a
    suitable default)

    Returns:
        aiohttp.web.Response: HTTP 503.
    """
    runner_state: RunnerState = request.app[APPKEY_RUNNER_STATE]
    active_test_procedure = runner_state.active_test_procedure

    # It shouldn't be possible to send a 'proceed' if there is no active test procedure
    if active_test_procedure is None:
        msg = "Test has not finished initialising..."
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.INTERNAL_SERVER_ERROR, text=msg)

    if active_test_procedure.csip_aus_version == CSIPAusVersion.RELEASE_1_2:
        msg = f"CSIP-Aus {CSIPAusVersion.RELEASE_1_2} does NOT guarantee the existence of the .well-known file."
        logger.error(msg)
        return web.Response(status=http.HTTPStatus.GONE, text=msg)

    # Serve a "default"
    if not active_test_procedure.well_known_entries:
        contents = generate_default_well_known_file(
            active_test_procedure.csip_aus_version, MOUNT_POINT, ENVOY_PROXY_PREFIX
        )
    else:
        contents = generate_well_known_file(active_test_procedure.well_known_entries, MOUNT_POINT, ENVOY_PROXY_PREFIX)

    return web.json_response(status=http.HTTPStatus.OK, data=contents)
