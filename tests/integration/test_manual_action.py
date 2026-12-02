from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from aiohttp import ClientSession, ClientTimeout
from assertical.fixtures.postgres import generate_async_session
from cactus_schema.runner import ManualAction, RunRequest, TestDefinition
from cactus_test_definitions import CSIPAusVersion
from cactus_test_definitions.client import TestProcedureId
from envoy.server.model.doe import DynamicOperatingEnvelope
from envoy.server.model.server import RuntimeServerConfig
from pytest_aiohttp.plugin import TestClient
from sqlalchemy import select

from cactus_runner.client import RunnerClient
from tests.integration.certificate1 import TEST_CERTIFICATE_PEM


@pytest.mark.slow
@pytest.mark.anyio
async def test_client_test_definition_and_manual_action(
    cactus_runner_client: TestClient, pg_empty_config, run_request_generator
):
    """Tests that RunnerClient.test_definition and RunnerClient.manual_action work against a full test stack"""

    run_request: RunRequest = run_request_generator(
        TestProcedureId.ALL_01, TEST_CERTIFICATE_PEM.decode(), None, CSIPAusVersion.RELEASE_1_2, None
    )

    async with ClientSession(base_url=cactus_runner_client.make_url("/"), timeout=ClientTimeout(30)) as session:
        # ALL-01 is immediate start - its preconditions register an EndDevice + DERProgram
        init_response = await RunnerClient.initialise(session, run_request)
        assert init_response.is_started

        #
        # test_definition
        #
        test_definition = await RunnerClient.test_definition(session)
        assert isinstance(test_definition, TestDefinition)
        assert test_definition.test_procedure_id == TestProcedureId.ALL_01
        assert test_definition.yaml_definition == run_request.test_definition.yaml_definition

        #
        # manual_action: create-der-control
        #
        start = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=5)
        await RunnerClient.manual_action(
            session,
            ManualAction(
                action_id="create-der-control",
                parameters={"start": start, "duration_seconds": 300, "opModExpLimW": 1234.5},
            ),
        )

        #
        # manual_action: set-comms-rate
        #
        await RunnerClient.manual_action(
            session, ManualAction(action_id="set-comms-rate", parameters={"dcap_poll_seconds": 123})
        )

        # Both actions should be recorded (without error) in the status
        status = await RunnerClient.status(session)
        assert [log.action.action_id for log in status.manual_action_history] == [
            "create-der-control",
            "set-comms-rate",
        ]
        assert all(log.error is None for log in status.manual_action_history)

    # Check the actions were applied to the underlying envoy DB
    async with generate_async_session(pg_empty_config) as db_session:
        does = (await db_session.execute(select(DynamicOperatingEnvelope))).scalars().all()
        assert len(does) == 1
        assert does[0].start_time == start
        assert does[0].duration_seconds == 300
        assert does[0].export_limit_watts == Decimal("1234.5")

        runtime_config = (await db_session.execute(select(RuntimeServerConfig))).scalar_one()
        assert runtime_config.dcap_pollrate_seconds == 123
