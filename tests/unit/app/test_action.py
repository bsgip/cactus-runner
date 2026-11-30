import unittest.mock as mock
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from typing import Any

import pytest
from assertical.asserts.time import assert_nowish
from assertical.asserts.type import assert_list_type
from assertical.fake.generator import generate_class_instance
from assertical.fixtures.postgres import generate_async_session
from cactus_test_definitions.client import ACTION_PARAMETER_SCHEMA, Action, Event
from envoy.server.model import SiteGroup, SiteGroupAssignment
from envoy.server.model.doe import (
    DynamicOperatingEnvelope,
    SiteControlGroup,
    SiteControlGroupDefault,
)
from envoy.server.model.server import RuntimeServerConfig
from envoy.server.model.site import Site
from sqlalchemy import func, select

from cactus_runner.app.action import (
    INT16_MAX,
    UnknownActionError,
    _effective_pow10_multiplier,
    action_add_proxy_route,
    action_cancel_active_controls,
    action_communications_status,
    action_create_der_control,
    action_create_der_program,
    action_edev_registration_links,
    action_enable_steps,
    action_force_response_status,
    action_override_link_href,
    action_register_end_device,
    action_remove_function_set_assignment,
    action_remove_steps,
    action_rewrite_xml_namespaces,
    action_set_comms_rate,
    action_set_default_der_control,
    apply_action,
    apply_actions,
)
from cactus_runner.app.envoy_common import get_all_site_control_groups
from cactus_runner.models import (
    ActiveTestProcedure,
    ClientCertificateType,
    ForcedResponseStatusOverride,
    LinkHrefOverride,
    Listener,
    ProxyRouteOverride,
    ResourceAnnotations,
    RunnerState,
    StepInfo,
    StepStatus,
)
from cactus_runner.plugin.backends.common import RunnerBackend
from cactus_runner.plugin.backends.envoy import EnvoyBackend
from cactus_runner.plugin.backends.resolver import ExpressionResolver

# This is a list of every action type paired with the handler function. This must be kept in sync with
# the actions defined in cactus test definitions (via ACTION_PARAMETER_SCHEMA). This sync will be enforced
ACTION_TYPE_TO_HANDLER: dict[str, str | None] = {
    "enable-steps": "action_enable_steps",
    "remove-steps": "action_remove_steps",
    "finish-test": "action_finish_test",
    "set-default-der-control": "action_set_default_der_control",
    "create-der-control": "action_create_der_control",
    "create-der-program": "action_create_der_program",
    "cancel-active-der-controls": "action_cancel_active_controls",
    "set-comms-rate": "action_set_comms_rate",
    "register-end-device": "action_register_end_device",
    "communications-status": "action_communications_status",
    "edev-registration-links": "action_edev_registration_links",
    "create-tariff-profile": None,  # Not supported in v1.2
    "create-rate-component": None,  # Not supported in v1.2
    "create-time-tariff-interval": None,  # Not supported in v1.2
    "cancel-time-tariff-intervals": None,  # Not supported in v1.2
    "delete-rate-component": None,  # Not supported in v1.2
    "remove-function-set-assignment": "action_remove_function_set_assignment",
    "create-wellknown-route": None,  # Not supported in v1.2
    "add-proxy-route": "action_add_proxy_route",  # Not supported in v1.2
    "force-response-status": "action_force_response_status",
    "rewrite-xml-namespaces": "action_rewrite_xml_namespaces",
    "override-link-href": "action_override_link_href",
}


def test_ACTION_TYPE_TO_HANDLER_in_sync():
    """Tests that every action defined in ACTION_TYPE_TO_HANDLER has an appropriate entry in ACTION_NAMES_WITH_HANDLER

    Failures in this test indicate that ACTION_NAMES_WITH_HANDLER hasn't been kept up to date"""

    # Make sure that every cactus-test-definition action is found in ACTION_TYPE_TO_HANDLER
    for action_type in ACTION_PARAMETER_SCHEMA.keys():
        assert action_type in ACTION_TYPE_TO_HANDLER, f"The action type {action_type} doesn't have a known handler fn"

    # Make sure we don't have any extra definitions not found in cactus-test-definitions
    for action_type in ACTION_TYPE_TO_HANDLER.keys():
        assert action_type in ACTION_PARAMETER_SCHEMA, (
            f"The action type {action_type} isn't defined in the test definitions (has it been removed/renamed)"
        )

    supported_actions = dict(((k, v) for k, v in ACTION_TYPE_TO_HANDLER.items() if v is not None))
    assert len(set(supported_actions.values())) == len(supported_actions), (
        "At least 1 action type have listed the same action handler. This is likely a bug"
    )


def create_testing_runner_state(listeners: list[Listener]) -> RunnerState:
    return RunnerState(
        generate_class_instance(
            ActiveTestProcedure,
            step_status={listener.step: StepInfo() for listener in listeners},
            finished_zip_path=None,
            listeners=listeners,
        ),
        [],
        [],
    )


@pytest.mark.anyio
async def test_action_enable_steps():
    # Arrange
    step_name = "step"
    steps_to_enable = [step_name]
    original_steps_to_enable = steps_to_enable.copy()
    listeners = [
        Listener(step=step_name, event=Event(type="", parameters={}), actions=[])
    ]  # listener defaults to disabled but should be enabled during this test
    runner_state = create_testing_runner_state(listeners)
    resolved_parameters = {"steps": steps_to_enable}
    assert runner_state.active_test_procedure is not None

    # Act
    await action_enable_steps(runner_state.active_test_procedure, resolved_parameters)

    # Assert
    assert listeners[0].enabled_time is not None
    assert_nowish(listeners[0].enabled_time)
    assert listeners[0].enabled_time.tzinfo, "Need timezone aware datetime"
    assert steps_to_enable == original_steps_to_enable  # Ensure we are not mutating step_to_enable
    for step in steps_to_enable:
        assert runner_state.active_test_procedure.step_status[step].get_step_status() == StepStatus.ACTIVE, (
            "Check we update step_status"
        )


@pytest.mark.parametrize(
    "steps_to_disable,listeners",
    [
        (
            ["step1"],
            [
                Listener(
                    step="step1",
                    event=Event(type="", parameters={}),
                    actions=[],
                    enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
                ),
            ],
        ),
        (
            ["step1"],
            [
                Listener(step="step1", event=Event(type="", parameters={}), actions=[], enabled_time=None),
            ],
        ),
        (
            ["step1", "step2"],
            [
                Listener(
                    step="step1",
                    event=Event(type="", parameters={}),
                    actions=[],
                    enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
                ),
                Listener(
                    step="step2",
                    event=Event(type="", parameters={}),
                    actions=[],
                    enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
                ),
            ],
        ),
    ],
)
@pytest.mark.anyio
async def test_action_remove_steps(steps_to_disable: list[str], listeners: list[Listener]):
    # Arrange
    original_steps_to_disable = steps_to_disable.copy()
    runner_state = create_testing_runner_state(listeners)
    resolved_parameters = {"steps": steps_to_disable}
    assert runner_state.active_test_procedure is not None

    # Act
    await action_remove_steps(runner_state.active_test_procedure, resolved_parameters)

    # Assert
    assert len(listeners) == 0  # all steps removed from list of listeners
    assert steps_to_disable == original_steps_to_disable  # check we are mutating 'steps_to_diable'
    for step in steps_to_disable:
        assert runner_state.active_test_procedure.step_status[step].get_step_status() == StepStatus.RESOLVED, (
            "Check we update step_status"
        )


@pytest.mark.parametrize(
    "action, apply_function_name",
    [
        (Action(type=action_type, parameters={}), handler_fn)
        for action_type, handler_fn in ACTION_TYPE_TO_HANDLER.items()
        if handler_fn is not None
    ],
)
@pytest.mark.anyio
async def test_apply_action(mocker, action: Action, apply_function_name: str):
    """This test is fully dynamic and pulls from ACTION_TYPE_TO_HANDLER to ensure every action type is tested
    and mocked."""

    # Arrange
    mock_apply_function = mocker.patch(f"cactus_runner.app.action.{apply_function_name}")
    mock_backend = mocker.Mock(spec=RunnerBackend)
    mock_resolver = mocker.Mock(spec=ExpressionResolver)
    mock_backend.get_expression_resolver.return_value = mock_resolver

    # Act
    await apply_action(action, create_testing_runner_state([]), mock_backend)

    # Assert
    mock_apply_function.assert_called_once()
    assert not mock_resolver.mock_calls
    mock_backend.get_expression_resolver.assert_called_once()
    assert len(mock_backend.mock_calls) == 1


@pytest.mark.anyio
async def test_apply_action_raise_exception_for_unknown_action_type():
    runner_state = mock.MagicMock()
    mock_backend = mock.Mock(spec=RunnerBackend)

    with pytest.raises(UnknownActionError):
        await apply_action(
            action=Action(type="NOT-A-VALID-ACTION-TYPE", parameters={}),
            runner_state=runner_state,
            backend=mock_backend,
        )

    mock_backend.get_expression_resolver.assert_called_once()
    assert len(mock_backend.mock_calls) == 1


@pytest.mark.parametrize(
    "listener",
    [
        Listener(
            step="step",
            event=Event(type="GET-request-received", parameters={"endpoint": "/dcap"}),
            actions=[],
            enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
        ),  # no actions for listener
        Listener(
            step="step",
            event=Event(type="GET-request-received", parameters={"endpoint": "/dcap"}),
            actions=[Action(type="enable-steps", parameters={})],
            enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
        ),  # 1 action for listener
        Listener(
            step="step",
            event=Event(type="GET-request-received", parameters={"endpoint": "/dcap"}),
            actions=[
                Action(type="enable-steps", parameters={}),
                Action(type="remove-steps", parameters={}),
            ],
            enabled_time=datetime(2000, 1, 1, tzinfo=UTC),
        ),  # 2 actions for listener
    ],
)
@pytest.mark.anyio
async def test_apply_actions(mocker, listener: Listener):
    # Arrange
    runner_state = mock.MagicMock()
    mock_apply_action = mocker.patch("cactus_runner.app.action.apply_action")
    mock_backend = mock.Mock(spec=RunnerBackend)

    # Act
    await apply_actions(
        listener=listener,
        runner_state=runner_state,
        backend=mock_backend,
    )

    # Assert
    assert mock_apply_action.call_count == len(listener.actions)
    assert not mock_backend.mock_calls


@pytest.mark.parametrize("cancelled", [True, False, None])
@pytest.mark.anyio
async def test_action_set_default_der_control_with_derp_id(pg_base_config, envoy_admin_client, cancelled: bool | None):
    """Success tests"""
    # Arrange
    derp_id = 123
    async with generate_async_session(pg_base_config) as session:
        session.add(
            generate_class_instance(
                SiteControlGroup, seed=101, site_control_group_id=derp_id + 1, required_site_group_id=None
            )
        )
        session.add(
            generate_class_instance(
                SiteControlGroup, seed=202, site_control_group_id=derp_id, required_site_group_id=None
            )
        )
        await session.commit()
    resolved_params = {
        "opModImpLimW": 10,
        "opModExpLimW": 11,
        "opModGenLimW": 12,
        "opModLoadLimW": 13,
        "setGradW": 14,
        "derp_id": derp_id,
    }
    if cancelled is not None:
        resolved_params["cancelled"] = cancelled

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_set_default_der_control(backend=backend, resolved_parameters=resolved_params)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        result = await session.execute(
            select(SiteControlGroupDefault).where(SiteControlGroupDefault.site_control_group_id == derp_id)
        )
        saved_result = result.scalar_one()
        assert saved_result.import_limit_active_watts == 10
        assert saved_result.export_limit_active_watts == 11
        assert saved_result.generation_limit_active_watts == 12
        assert saved_result.load_limit_active_watts == 13
        assert saved_result.ramp_rate_percent_per_second == 14


@pytest.mark.parametrize(
    "site_control_groups, expected_scg_id",
    [
        (
            [
                generate_class_instance(
                    SiteControlGroup, seed=101, site_control_group_id=1, primacy=11, required_site_group_id=None
                )
            ],
            1,
        ),
        (
            [
                generate_class_instance(
                    SiteControlGroup, seed=101, site_control_group_id=1, primacy=11, required_site_group_id=None
                ),
                generate_class_instance(
                    SiteControlGroup, seed=202, site_control_group_id=2, primacy=5, required_site_group_id=None
                ),
                generate_class_instance(
                    SiteControlGroup, seed=303, site_control_group_id=3, primacy=22, required_site_group_id=None
                ),
            ],
            2,
        ),
    ],
)
@pytest.mark.anyio
async def test_action_set_default_der_control_missing_derp_id(
    pg_base_config, envoy_admin_client, site_control_groups: list[SiteControlGroup], expected_scg_id: int
):
    """Success tests when the derp_id is missing (and the DB has to be consulted for a matching DERProgram)"""
    # Arrange
    async with generate_async_session(pg_base_config) as session:
        if site_control_groups:
            session.add_all(site_control_groups)
        await session.commit()
    resolved_params = {
        "opModImpLimW": 10,
        "opModExpLimW": 11,
        "opModGenLimW": 12,
        "opModLoadLimW": 13,
        "setGradW": 14,
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_set_default_der_control(backend=backend, resolved_parameters=resolved_params)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        assert (await session.execute(select(func.count()).select_from(SiteControlGroupDefault))).scalar() == 1
        updated_rec = await session.execute(
            select(SiteControlGroupDefault).where(SiteControlGroupDefault.site_control_group_id == expected_scg_id)
        )
        saved_result = updated_rec.scalar_one()
        assert saved_result.import_limit_active_watts == 10
        assert saved_result.export_limit_active_watts == 11
        assert saved_result.generation_limit_active_watts == 12
        assert saved_result.load_limit_active_watts == 13
        assert saved_result.ramp_rate_percent_per_second == 14


@pytest.mark.anyio
async def test_action_set_default_der_control_cancelled(pg_base_config, envoy_admin_client):
    """Success tests when cancelling"""
    # Arrange
    derp_id = 456
    async with generate_async_session(pg_base_config) as session:
        session.add(
            generate_class_instance(
                SiteControlGroup, seed=101, site_control_group_id=derp_id, required_site_group_id=None
            )
        )
        await session.commit()
    resolved_params = {
        "cancelled": True,
    }
    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_set_default_der_control(backend=backend, resolved_parameters=resolved_params)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        result = await session.execute(
            select(SiteControlGroupDefault).where(SiteControlGroupDefault.site_control_group_id == derp_id)
        )
        saved_result = result.scalar_one()
        assert saved_result.import_limit_active_watts is None
        assert saved_result.export_limit_active_watts is None
        assert saved_result.generation_limit_active_watts is None
        assert saved_result.load_limit_active_watts is None
        assert saved_result.ramp_rate_percent_per_second is None


@pytest.mark.parametrize(
    "requested_mult, watt_values, expected_mult",
    [
        # No adjustment needed - values fit at requested multiplier
        (0, [Decimal("1000")], 0),
        (0, [Decimal("32767")], 0),
        (2, [Decimal("3276700")], 2),  # 3276700 / 100 = 32767, fits exactly
        # Adjustment needed - values overflow Int16
        (0, [Decimal("100000")], 1),  # 100000 / 10^1 = 10000, fits
        (2, [Decimal("15000000")], 3),  # 15000000 / 10^3 = 15000, fits
        # None and zero values ignored
        (0, [None, Decimal("100"), None], 0),
        (0, [Decimal("0"), Decimal("100")], 0),
        (2, [None, None], 2),
        (2, [], 2),
        # Negative watt values handled via abs
        (0, [Decimal("-100000")], 1),
        # Max across multiple values
        (0, [Decimal("100"), Decimal("100000")], 1),
    ],
)
def test_effective_pow10_multiplier(requested_mult, watt_values, expected_mult):
    """Verify _effective_pow10_multiplier adjusts the multiplier to keep watt values within Int16 range"""
    result = _effective_pow10_multiplier(requested_mult, watt_values)
    assert result == expected_mult

    # Also verify the returned multiplier actually results in Int16-safe values
    for v in watt_values:
        if v is not None and v != 0:
            assert abs(v) / Decimal(10**result) <= INT16_MAX


@pytest.mark.parametrize("fsa_id", [None, 6812])
@pytest.mark.anyio
async def test_action_create_der_control_no_group(pg_base_config, envoy_admin_client, fsa_id):
    # Arrange
    active_test_procedure = generate_class_instance(ActiveTestProcedure, step_status={}, finished_zip_path=None)
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        await session.commit()
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
    }
    if fsa_id is not None:
        resolved_params["fsa_id"] = fsa_id

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from runtime_server_config;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from site_control_group;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 1

    async with generate_async_session(pg_base_config) as session:
        new_scg = (await session.execute(select(SiteControlGroup))).scalar_one()
        if fsa_id is None:
            assert new_scg.fsa_id == 1
        else:
            assert new_scg.fsa_id == fsa_id


@pytest.mark.parametrize("fsa_id, end_device_indexes, tag", product([None, 6812], [None, [0, 1]], [None, "Foo"]))
@pytest.mark.anyio
async def test_action_create_der_program(pg_base_config, envoy_admin_client, fsa_id, end_device_indexes, tag):
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure, step_status={}, finished_zip_path=None, resource_annotations=ResourceAnnotations()
    )
    resolved_params = {
        "primacy": 17,
    }
    if fsa_id is not None:
        resolved_params["fsa_id"] = fsa_id
    if end_device_indexes is not None:
        resolved_params["end_device_indexes"] = end_device_indexes
    if tag is not None:
        resolved_params["tag"] = tag

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_program(resolved_params, active_test_procedure, backend)

    # Assert
    if tag is not None:
        assert tag in active_test_procedure.resource_annotations.der_program_ids_by_alias
        expected_id = active_test_procedure.resource_annotations.der_program_ids_by_alias[tag]
        assert isinstance(expected_id, str) and expected_id != "0" and expected_id != "None"
    else:
        assert len(active_test_procedure.resource_annotations.der_program_ids_by_alias) == 0
        expected_id = None

    if fsa_id is None:
        expected_fsa_id = 1
    else:
        expected_fsa_id = fsa_id
    if end_device_indexes is None:
        display_id_clause = "is null"
    else:
        display_id_clause = "> 0"

    if expected_id is None:
        pk_clause = " and site_control_group_id > 0"
    else:
        pk_clause = f" and site_control_group_id = {expected_id}"

    assert (
        pg_base_config.execute(
            f"select count(*) from site_control_group where primacy = 17 and fsa_id = {expected_fsa_id} and"
            f" display_id {display_id_clause} {pk_clause};"
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("fsa_id", [2134, None])
@pytest.mark.anyio
async def test_action_create_der_control_existing_group(pg_base_config, envoy_admin_client, fsa_id):
    # Arrange
    active_test_procedure = generate_class_instance(ActiveTestProcedure, step_status={}, finished_zip_path=None)
    existing_fsa_id = fsa_id if fsa_id is not None else 21515215
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        session.add(
            generate_class_instance(SiteControlGroup, primacy=2, fsa_id=existing_fsa_id, required_site_group_id=None)
        )
        await session.commit()
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
    }
    if fsa_id is not None:
        resolved_params["fsa_id"] = fsa_id

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from runtime_server_config;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from site_control_group;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 1

    async with generate_async_session(pg_base_config) as session:
        new_scg = (await session.execute(select(SiteControlGroup))).scalar_one()
        assert new_scg.fsa_id == existing_fsa_id


@pytest.mark.parametrize("tag", [None, "456-ABC"])
@pytest.mark.anyio
async def test_action_create_der_control_existing_group_with_tag(pg_base_config, envoy_admin_client, tag):
    # Arrange
    derp_tag = "abc-DEF-123"
    existing_scg_id = 1251161
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure,
        step_status={},
        finished_zip_path=None,
        resource_annotations=ResourceAnnotations(
            der_program_ids_by_alias={(derp_tag + "foo"): f"{existing_scg_id + 1}", derp_tag: f"{existing_scg_id}"}
        ),
    )
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        session.add(
            generate_class_instance(
                SiteControlGroup, primacy=2, site_control_group_id=existing_scg_id, required_site_group_id=None
            )
        )
        await session.commit()
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
        "der_program_tag": derp_tag,
        "tag": tag,
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from runtime_server_config;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from site_control_group;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 1

    async with generate_async_session(pg_base_config) as session:
        existing_scg = (await session.execute(select(SiteControlGroup))).scalar_one()
        assert existing_scg.site_control_group_id == existing_scg_id
    assert len(active_test_procedure.resource_annotations.der_program_ids_by_alias) == 2

    if tag is None:
        assert len(active_test_procedure.resource_annotations.der_control_ids_by_alias) == 0
    else:
        assert len(active_test_procedure.resource_annotations.der_control_ids_by_alias) == 1


@pytest.mark.anyio
async def test_action_create_der_control_derp_tag_missing(pg_base_config, envoy_admin_client):
    # Arrange
    derp_tag = "abc-DEF-123"
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure, step_status={}, finished_zip_path=None, resource_annotations=ResourceAnnotations()
    )
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        session.add(generate_class_instance(SiteControlGroup, primacy=2, required_site_group_id=None))
        await session.commit()
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
        "der_program_tag": derp_tag,
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        with pytest.raises(Exception):  # noqa: B017
            await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from site_control_group;").fetchone()[0] == 1
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 0

    assert len(active_test_procedure.resource_annotations.der_control_ids_by_alias) == 0
    assert len(active_test_procedure.resource_annotations.der_program_ids_by_alias) == 0


@pytest.mark.parametrize("value_seed", [None, 101, 202])
@pytest.mark.anyio
async def test_action_create_der_control_control_values(pg_base_config, envoy_admin_client, value_seed: int | None):
    """Checks that the various DERControl values are properly set for a few variations"""
    # Arrange
    active_test_procedure = generate_class_instance(ActiveTestProcedure, step_status={}, finished_zip_path=None)
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        await session.commit()

    def gen_bool(s: int | None, offset: int) -> bool | None:
        if s is None:
            return None

        return ((s + offset) % 2) == 0

    def gen_float(s: int | None, offset: int) -> float | None:
        if s is None:
            return None

        return float(s + offset)

    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "randomizeStart_seconds": 0,
        "opModEnergize": gen_bool(value_seed, 1),
        "opModConnect": gen_bool(value_seed, 2),
        "opModImpLimW": gen_float(value_seed, 3),
        "opModExpLimW": gen_float(value_seed, 4),
        "opModGenLimW": gen_float(value_seed, 5),
        "opModLoadLimW": gen_float(value_seed, 6),
        "opModFixedW": gen_float(value_seed, 7),
        "ramp_time_seconds": gen_float(value_seed, 8),
    }
    for k in list(resolved_params.keys()):
        if resolved_params[k] is None:
            del resolved_params[k]

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 1
    async with generate_async_session(pg_base_config) as session:
        doe = (await session.execute(select(DynamicOperatingEnvelope).limit(1))).scalar_one()
        assert doe.set_energized == gen_bool(value_seed, 1)
        assert doe.set_connected == gen_bool(value_seed, 2)
        assert doe.import_limit_active_watts == gen_float(value_seed, 3)
        assert doe.export_limit_watts == gen_float(value_seed, 4)
        assert doe.generation_limit_active_watts == gen_float(value_seed, 5)
        assert doe.load_limit_active_watts == gen_float(value_seed, 6)
        assert doe.set_point_percentage == gen_float(value_seed, 7)
        assert doe.ramp_time_seconds == gen_float(value_seed, 8)


@pytest.mark.anyio
async def test_action_create_der_control_with_tag(pg_base_config, envoy_admin_client):
    """Verifies that creating a DER control with a tag properly annotates it in the active test procedure"""
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure, step_status={}, finished_zip_path=None, resource_annotations=ResourceAnnotations()
    )
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        await session.commit()
    tag = "DERC1"
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
        "tag": tag,
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 1

    # Verify the tag was added to the active test procedure
    assert tag in active_test_procedure.resource_annotations.der_control_ids_by_alias

    # Verify the tagged control ID matches the created control
    async with generate_async_session(pg_base_config) as session:
        doe = (await session.execute(select(DynamicOperatingEnvelope).limit(1))).scalar_one()
        tagged_control_id = active_test_procedure.resource_annotations.der_control_ids_by_alias[tag]
        assert tagged_control_id == f"{doe.dynamic_operating_envelope_id}"


@pytest.mark.anyio
async def test_action_create_der_control_with_tag_that_supersedes(pg_base_config, envoy_admin_client):
    """Verifies that creating a DER control with a tag properly annotates it in the active test procedure (even if
    it's superseding an existing control which has caused us troubles in the past)"""

    # Arrange an existing DERControl to supersede
    existing_derc_tag = "DERC-EXISTING"
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure,
        step_status={},
        finished_zip_path=None,
        resource_annotations=ResourceAnnotations(),
    )
    existing_creation_time = datetime.now(UTC) - timedelta(seconds=20)

    async with generate_async_session(pg_base_config) as session:
        site = generate_class_instance(Site, nmi_checksum=None, aggregator_id=1)
        session.add(site)
        site_ctrl_grp = generate_class_instance(
            SiteControlGroup, primacy=2, site_control_group_id=1, required_site_group_id=None
        )
        session.add(site_ctrl_grp)
        await session.commit()

        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(
            {
                "start": existing_creation_time,
                "duration_seconds": 3600,
                "pow_10_multipliers": -1,
                "primacy": 2,
                "opModExpLimW": 123,
                "tag": existing_derc_tag,
            },
            backend,
            active_test_procedure,
        )
        await session.commit()

    inserted_tag = "DERC-NEW"
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "opModExpLimW": 456,
        "tag": inserted_tag,
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Verify the tag was added to the active test procedure
    derc_id_by_alias = active_test_procedure.resource_annotations.der_control_ids_by_alias
    assert inserted_tag in derc_id_by_alias
    assert derc_id_by_alias[existing_derc_tag] != derc_id_by_alias[inserted_tag]

    # Verify the tagged control ID matches the created control
    async with generate_async_session(pg_base_config) as session:
        does = (await session.execute(select(DynamicOperatingEnvelope))).scalars().all()
        assert len(does) == 2

        if f"{does[0].dynamic_operating_envelope_id}" == derc_id_by_alias[existing_derc_tag]:
            existing = does[0]
            inserted = does[1]
        else:
            existing = does[1]
            inserted = does[0]

        assert existing.superseded
        assert not inserted.superseded

        assert existing.changed_time == inserted.changed_time, "Both should've updated together"

        assert existing.export_limit_watts == 123
        assert inserted.export_limit_watts == 456

        assert derc_id_by_alias[existing_derc_tag] == f"{existing.dynamic_operating_envelope_id}"
        assert derc_id_by_alias[inserted_tag] == f"{inserted.dynamic_operating_envelope_id}"


@pytest.mark.anyio
async def test_action_create_der_control_with_tag_and_edev_indexes(pg_base_config, envoy_admin_client):
    """Verifies that creating a DER control with a tag AND end_device_indexes bails out"""
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure, step_status={}, finished_zip_path=None, resource_annotations=ResourceAnnotations()
    )
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, aggregator_id=1))
        await session.commit()
    tag = "DERC1"
    resolved_params = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "randomizeStart_seconds": 0,
        "ramp_time_seconds": 0,
        "opModEnergize": 0,
        "opModConnect": 0,
        "opModImpLimW": 0,
        "opModExpLimW": 0,
        "opModGenLimW": 0,
        "opModLoadLimW": 0,
        "opModFixedW": 0,
        "tag": tag,
        "end_device_indexes": [0, 1],
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        with pytest.raises(Exception):  # noqa: B017
            await action_create_der_control(resolved_params, backend, active_test_procedure)

    # Assert nothing in the DB
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 0

    # Verify the tag was NOT added to the active test procedure
    assert tag not in active_test_procedure.resource_annotations.der_control_ids_by_alias


@pytest.mark.anyio
async def test_action_create_der_control_with_end_device_indexes(pg_base_config, envoy_admin_client):
    """Verifies that creating a DER control with end_device_indexes creates multiple controls with the same display
    id for the appropriate site_ids"""
    # Arrange
    async with generate_async_session(pg_base_config) as session:
        session.add(generate_class_instance(Site, nmi_checksum=None, seed=101, site_id=11, aggregator_id=1))
        session.add(generate_class_instance(Site, nmi_checksum=None, seed=202, site_id=22, aggregator_id=1))
        session.add(generate_class_instance(Site, nmi_checksum=None, seed=303, site_id=44, aggregator_id=1))
        session.add(generate_class_instance(Site, nmi_checksum=None, seed=404, site_id=33, aggregator_id=1))
        await session.commit()

    active_test_procedure = generate_class_instance(ActiveTestProcedure, step_status={}, finished_zip_path=None)

    resolved_params_1 = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "opModExpLimW": 10,
        "end_device_indexes": [0, 2],  # These will correspond to site_id 11 and 33
    }
    resolved_params_2 = {
        "start": datetime.now(UTC),
        "duration_seconds": 300,
        "pow_10_multipliers": -1,
        "primacy": 2,
        "opModExpLimW": 20,
        "end_device_indexes": [0, 2],  # These will correspond to site_id 11 and 33
    }

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        # We do this twice so we can ensure display_id is unique PER call
        await action_create_der_control(resolved_params_1, backend, active_test_procedure)
        await action_create_der_control(resolved_params_2, backend, active_test_procedure)

    # Verify the tagged control ID matches the created control
    async with generate_async_session(pg_base_config) as session:
        all_does = (await session.execute(select(DynamicOperatingEnvelope))).scalars().all()
        assert len(all_does) == 4
        assert len(set([d.export_limit_watts for d in all_does])) == 2, "Two sets of opModExpLimW"

        # Map the underlying SiteGroup references back to the exclusive site_id
        all_site_ids_by_group_id = dict(
            (await session.execute(select(SiteGroupAssignment.site_group_id, SiteGroupAssignment.site_id)))
            .tuples()
            .all()
        )

        does_by_display_id: dict[int, list[DynamicOperatingEnvelope]] = {}
        for d in all_does:
            assert d.display_id
            existing = does_by_display_id.get(d.display_id, None)
            if existing is None:
                does_by_display_id[d.display_id] = [d]
            else:
                existing.append(d)

        for grouped_does in does_by_display_id.values():
            assert len(grouped_does) == 2
            assert len(set([d.export_limit_watts for d in grouped_does])) == 1
            assert set([all_site_ids_by_group_id[d.site_group_id] for d in all_does]) == {11, 33}


@pytest.mark.anyio
async def test_action_cancel_active_controls(pg_base_config, envoy_admin_client):
    # Arrange
    async with generate_async_session(pg_base_config) as session:
        site = generate_class_instance(Site, nmi_checksum=None, aggregator_id=1, site_id=1)
        session.add(site)
        site_group = generate_class_instance(SiteGroup, site_group_id=None)
        session.add(site_group)
        site_group_ass = generate_class_instance(
            SiteGroupAssignment, site_group_assignment_id=None, group=site_group, site=site
        )
        session.add(site_group_ass)
        await session.flush()

        site_ctrl_grp = generate_class_instance(
            SiteControlGroup, primacy=2, site_control_group_id=1, required_site_group_id=None
        )
        session.add(site_ctrl_grp)
        await session.flush()

        session.add(
            generate_class_instance(
                DynamicOperatingEnvelope,
                calculation_log_id=None,
                site_control_group=site_ctrl_grp,
                site_group_id=site_group.site_group_id,
                start_time=datetime.now(UTC),
            )
        )
        await session.commit()

    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)

        # Act
        await action_cancel_active_controls(backend)

    # Assert
    assert pg_base_config.execute("select count(*) from dynamic_operating_envelope;").fetchone()[0] == 0
    assert pg_base_config.execute("select count(*) from archive_dynamic_operating_envelope;").fetchone()[0] == 1


@pytest.mark.anyio
async def test_action_set_comms_rate_all_values(pg_base_config, envoy_admin_client):
    # Arrange
    resolved_params = {
        "dcap_poll_seconds": 10,
        "edev_post_seconds": 11,
        "edev_list_poll_seconds": 12,
        "fsa_list_poll_seconds": 13,
        "derp_list_poll_seconds": 14,
        "der_list_poll_seconds": 15,
        "mup_post_seconds": 16,
        "mup_list_poll_seconds": 17,
    }

    async with generate_async_session(pg_base_config) as session:
        site = generate_class_instance(Site, nmi_checksum=None, aggregator_id=1, site_id=1)
        session.add(site)
        await session.commit()

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_set_comms_rate(resolved_params, backend)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        runtime_config = (await session.execute(select(RuntimeServerConfig).limit(1))).scalar_one()
        site = (await session.execute(select(Site).where(Site.site_id == 1).limit(1))).scalar_one()

        assert_nowish(runtime_config.changed_time)
        assert runtime_config.dcap_pollrate_seconds == 10
        assert runtime_config.edevl_pollrate_seconds == 12
        assert runtime_config.fsal_pollrate_seconds == 13
        assert runtime_config.derpl_pollrate_seconds == 14
        assert runtime_config.derl_pollrate_seconds == 15
        assert runtime_config.mup_postrate_seconds == 16
        assert runtime_config.mupl_pollrate_seconds == 17

        assert_nowish(site.changed_time)
        assert site.post_rate_seconds == 11


@pytest.mark.anyio
async def test_action_set_comms_rate_no_values(pg_base_config, envoy_admin_client):
    # Arrange
    resolved_params = {}

    async with generate_async_session(pg_base_config) as session:
        site = generate_class_instance(Site, nmi_checksum=None, aggregator_id=1, site_id=1, post_rate_seconds=123)
        session.add(site)
        await session.commit()

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_set_comms_rate(resolved_params, backend)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        runtime_config = (await session.execute(select(RuntimeServerConfig).limit(1))).scalar_one_or_none()
        assert runtime_config is None, "No config should've been send to envoy"

        site = (await session.execute(select(Site).where(Site.site_id == 1).limit(1))).scalar_one()
        assert site.post_rate_seconds == 123, "This value shouldn't have changed"


@pytest.mark.parametrize(
    "agg_id, agg_lfdi, agg_sfdi, pin", [(0, None, None, None), (0, None, None, 456), (1, "abc", 123, None)]
)
@pytest.mark.anyio
async def test_action_register_aggregator_end_device_device_cert(
    pg_base_config, envoy_admin_client, agg_id: int, agg_lfdi: str | None, agg_sfdi: int | None, pin: int | None
):
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure,
        step_status={},
        client_certificate_type=ClientCertificateType.DEVICE,
        finished_zip_path=None,
        client_aggregator_id=agg_id,
    )
    resolved_params: dict = {
        "nmi": "1234567890",
    }
    if agg_lfdi is not None:
        resolved_params["aggregator_lfdi"] = agg_lfdi
    if agg_sfdi is not None:
        resolved_params["aggregator_sfdi"] = agg_sfdi
    if pin is not None:
        resolved_params["registration_pin"] = pin

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_register_end_device(active_test_procedure, resolved_params, backend)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        sites = (await session.execute(select(Site))).scalars().all()
        assert len(sites) == 1
        site_1 = sites[0]
        assert site_1.lfdi == active_test_procedure.client_lfdi.upper(), "Always store the uppercase lfdi"
        assert site_1.sfdi == active_test_procedure.client_sfdi
        if pin is not None:
            assert site_1.registration_pin == pin


# aggregator_lfdi: 3E4F45AB31EDFE5B67E343E5E4562E3100000000 # Trailing PEN digits set to 0
#         aggregator_sfdi: 16726121139
@pytest.mark.parametrize(
    "pen, agg_lfdi, agg_sfdi, expected_lfdi, expected_sfdi",
    [
        (
            0,
            "3E4F45AB31EDFE5B67E343E5E4562E31XXXXXXXX",
            16726121139,
            "3E4F45AB31EDFE5B67E343E5E4562E3100000000",
            16726121139,
        ),
        (
            0,
            "3e4f45ab31edfe5b67e343e5e4562e31xxxxxxxx",
            16726121139,
            "3E4F45AB31EDFE5B67E343E5E4562E3100000000",
            16726121139,
        ),
        (
            1234,
            "3E4F45AB31EDFE5B67E343E5E4562E31XXXXXXXX",
            123,
            "3E4F45AB31EDFE5B67E343E5E4562E3100001234",
            123,
        ),
        (
            99999999,
            "3E4F45AB31EDFE5B67E343E5E4562E31XXXXXXXX",
            16726121139,
            "3E4F45AB31EDFE5B67E343E5E4562E3199999999",
            16726121139,
        ),
        (
            123,
            None,
            None,
            None,
            None,
        ),
    ],
)
@pytest.mark.anyio
async def test_action_register_aggregator_end_device_agg_cert(
    pg_base_config,
    envoy_admin_client,
    pen: int,
    agg_lfdi: str | None,
    agg_sfdi: int | None,
    expected_lfdi: str | None,
    expected_sfdi: int | None,
):
    """Checks that an aggregator"""
    agg_id = 1
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure,
        step_status={},
        client_certificate_type=ClientCertificateType.AGGREGATOR,
        pen=pen,
        finished_zip_path=None,
        client_aggregator_id=agg_id,
    )
    resolved_params = {}
    if agg_lfdi is not None:
        resolved_params["aggregator_lfdi"] = agg_lfdi
    if agg_sfdi is not None:
        resolved_params["aggregator_sfdi"] = agg_sfdi

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_register_end_device(active_test_procedure, resolved_params, backend)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        sites = (await session.execute(select(Site))).scalars().all()
        assert len(sites) == 1
        site_1 = sites[0]

        if expected_lfdi is None:
            assert site_1.lfdi == active_test_procedure.client_lfdi.upper(), "Always expect uppercase LFDI"
        else:
            assert site_1.lfdi == expected_lfdi.upper(), "Always expect uppercase LFDI"

        if expected_sfdi is None:
            assert site_1.sfdi == active_test_procedure.client_sfdi
        else:
            assert site_1.sfdi == expected_sfdi


@pytest.mark.anyio
async def test_action_reregister_existing_device(pg_base_config, envoy_admin_client):
    """Test that re-registering an existing end-device doesn't raise an error or create a duplicate site."""
    # Arrange
    active_test_procedure = generate_class_instance(
        ActiveTestProcedure,
        step_status={},
        client_certificate_type=ClientCertificateType.DEVICE,
        finished_zip_path=None,
        client_aggregator_id=0,
    )
    resolved_params = {"nmi": "1234567890"}

    # Act - register the device twice
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_register_end_device(active_test_procedure, resolved_params, backend)

    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        # This should not raise an error
        await action_register_end_device(active_test_procedure, resolved_params, backend)

    # Assert - only one site should exist
    async with generate_async_session(pg_base_config) as session:
        sites = (await session.execute(select(Site))).scalars().all()
        assert len(sites) == 1
        assert sites[0].lfdi == active_test_procedure.client_lfdi.upper()


@pytest.mark.parametrize(
    "resolved_params, expected",
    [
        ({}, KeyError),
        ({"blah": 123}, KeyError),
        ({"enabled": True}, False),
        ({"enabled": False}, True),
        ({"other": False, "enabled": True}, False),
    ],
)
def test_action_communications_status(resolved_params: dict[str, Any], expected: bool | type[Exception]):
    """NOTE: The expected value is the expected value for comms DISABLED"""
    for initial_comms_disabled_value in [True, False]:
        active_test_procedure = create_testing_runner_state([]).active_test_procedure
        assert active_test_procedure is not None
        active_test_procedure.communications_disabled = initial_comms_disabled_value

        if isinstance(expected, type):
            with pytest.raises(expected):
                action_communications_status(active_test_procedure, resolved_params)
            assert active_test_procedure.communications_disabled == initial_comms_disabled_value, "No change on error"
        else:
            action_communications_status(active_test_procedure, resolved_params)
            assert active_test_procedure.communications_disabled == expected


@pytest.mark.parametrize(
    "resolved_params, expected_db_value",
    [
        ({}, KeyError),
        ({"enabled": True}, False),
        ({"enabled": False}, True),
    ],
)
@pytest.mark.anyio
async def test_action_edev_registration_links(
    pg_base_config, envoy_admin_client, resolved_params: dict[str, Any], expected_db_value: bool | type[Exception]
):
    """NOTE: The expected value is the expected value for DISABLE edev registrations"""
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)

        if isinstance(expected_db_value, type):
            with pytest.raises(expected_db_value):
                await action_edev_registration_links(resolved_params, backend)
            assert pg_base_config.execute("select count(*) from runtime_server_config;").fetchone()[0] == 0, (
                "No DB update"
            )
        else:
            await action_edev_registration_links(resolved_params, backend)
            assert (
                pg_base_config.execute("select disable_edev_registration from runtime_server_config;").fetchone()[0]
                == expected_db_value
            )


@pytest.mark.parametrize(
    "scg_fsa_ids, fsa_id, expected_update_indexes",
    [
        ([], 1, []),
        ([1, 2, 3], 1, [0]),
        ([1, 2, 3], 2, [1]),
        ([1, None, 3, 1, 2, 11, None], 1, [0, 3]),
        ([1, 1], 1, [0, 1]),
        ([1, 1], 2, []),
    ],
)
@pytest.mark.anyio
async def test_action_remove_function_set_assignment(
    pg_base_config, envoy_admin_client, scg_fsa_ids: list[int | None], fsa_id: int, expected_update_indexes: list[int]
):
    # Arrange
    primacies: list[int] = []
    descriptions: list[str] = []
    async with generate_async_session(pg_base_config) as session:
        for idx, scg_fsa_id in enumerate(scg_fsa_ids):
            new_instance = generate_class_instance(
                SiteControlGroup,
                seed=idx * 101,
                fsa_id=scg_fsa_id,
                site_control_group_id=(idx + 1),
                required_site_group_id=None,
            )
            primacies.append(new_instance.primacy)
            descriptions.append(new_instance.description)
            session.add(new_instance)
        await session.commit()

    # Act
    async with generate_async_session(pg_base_config) as session:
        backend = EnvoyBackend(session_factory=lambda: session, admin_client=envoy_admin_client)
        await action_remove_function_set_assignment({"fsa_id": fsa_id}, backend)

    # Assert
    async with generate_async_session(pg_base_config) as session:
        scgs = await get_all_site_control_groups(session)
        assert len(scgs) == len(scg_fsa_ids)
        for idx, original_fsa_id, original_primacy, original_description, site_control_group in zip(
            range(len(scg_fsa_ids)), scg_fsa_ids, primacies, descriptions, scgs, strict=True
        ):
            assert site_control_group.primacy == original_primacy
            assert site_control_group.description == original_description
            if idx in expected_update_indexes:
                assert site_control_group.fsa_id is None
                assert_nowish(site_control_group.changed_time)
            else:
                assert site_control_group.fsa_id == original_fsa_id


def test_action_add_proxy_route_empty():

    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        proxy_route_overrides=[],
    )
    resolved_params = {
        "route": "/abc123",
        "proxy_to": "/def456",
    }

    # Act
    action_add_proxy_route(resolved_params, atp)

    # Assert
    assert_list_type(ProxyRouteOverride, atp.proxy_route_overrides, count=1)
    assert atp.proxy_route_overrides[0].route == "/abc123"
    assert atp.proxy_route_overrides[0].proxy_to == "/def456"


def test_action_add_proxy_route_update():
    """Specifying an existing proxy override updates the list"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        proxy_route_overrides=[
            ProxyRouteOverride("/r1", "/11"),
            ProxyRouteOverride("/r2", "/22"),
            ProxyRouteOverride("/r3", "/33"),
        ],
    )
    resolved_params = {
        "route": "/r2",
        "proxy_to": "/aaa",
    }

    # Act
    action_add_proxy_route(resolved_params, atp)

    # Assert
    assert_list_type(ProxyRouteOverride, atp.proxy_route_overrides, count=3)
    assert [o.route for o in atp.proxy_route_overrides] == ["/r1", "/r2", "/r3"]
    assert [o.proxy_to for o in atp.proxy_route_overrides] == ["/11", "/aaa", "/33"]


def test_action_add_proxy_route_insert():
    """Adding a new proxy override appends to the list"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        proxy_route_overrides=[
            ProxyRouteOverride("/r1", "/11"),
            ProxyRouteOverride("/r2", "/22"),
            ProxyRouteOverride("/r3", "/33"),
        ],
    )
    resolved_params = {
        "route": "/r4",
        "proxy_to": "/aaa",
    }

    # Act
    action_add_proxy_route(resolved_params, atp)

    # Assert
    assert_list_type(ProxyRouteOverride, atp.proxy_route_overrides, count=4)
    assert [o.route for o in atp.proxy_route_overrides] == ["/r1", "/r2", "/r3", "/r4"]
    assert [o.proxy_to for o in atp.proxy_route_overrides] == ["/11", "/22", "/33", "/aaa"]


def test_action_force_response_status_insert():
    """Forcing a status on a route with no existing override appends a new one"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        forced_response_status_overrides=[],
    )
    resolved_params = {
        "endpoint": "/edev/1/derp/1/derc",
        "status": 429,
        "retry_after_seconds": 180,
        "duration_seconds": 180,
    }

    before = datetime.now(UTC)

    # Act
    action_force_response_status(resolved_params, atp)

    after = datetime.now(UTC)

    # Assert
    assert_list_type(ForcedResponseStatusOverride, atp.forced_response_status_overrides, count=1)
    override = atp.forced_response_status_overrides[0]
    assert override.route == "/edev/1/derp/1/derc"
    assert override.status == 429
    assert override.retry_after_seconds == 180
    assert override.expires_at is not None
    assert before + timedelta(seconds=180) <= override.expires_at <= after + timedelta(seconds=180)


def test_action_force_response_status_no_duration_never_expires():
    """Omitting duration_seconds leaves the override active indefinitely (until cleared)"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        forced_response_status_overrides=[],
    )
    resolved_params = {"endpoint": "/dcap", "status": 503}

    # Act
    action_force_response_status(resolved_params, atp)

    # Assert
    assert atp.forced_response_status_overrides[0].expires_at is None


def test_action_force_response_status_update():
    """Specifying an existing override's endpoint replaces it in place (also acts as the "clear" mechanism)"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        forced_response_status_overrides=[
            ForcedResponseStatusOverride(route="/r1", status=429, retry_after_seconds=180),
            ForcedResponseStatusOverride(route="/r2", status=503),
        ],
    )
    resolved_params = {"endpoint": "/r1", "status": 200}

    # Act
    action_force_response_status(resolved_params, atp)

    # Assert
    assert_list_type(ForcedResponseStatusOverride, atp.forced_response_status_overrides, count=2)
    assert [o.route for o in atp.forced_response_status_overrides] == ["/r1", "/r2"]
    updated = atp.forced_response_status_overrides[0]
    assert updated.status == 200
    assert updated.retry_after_seconds is None
    assert updated.expires_at is None


@pytest.mark.parametrize(
    "resolved_params, expected",
    [
        ({}, {}),
        ({"sep2": "ns1", "csipaus": "ns2"}, {"sep2": "ns1", "csipaus": "ns2"}),
        ({"csipaus": "ns2"}, {"csipaus": "ns2"}),
        ({"sep2": None, "csipaus": "ns2"}, {"csipaus": "ns2"}),
    ],
)
def test_action_rewrite_xml_namespaces(resolved_params: dict[str, Any], expected: dict[str, str]):
    # Arrange
    atp = generate_class_instance(ActiveTestProcedure, finished_zip_path=None, namespace_prefixes={"sep2": "old"})

    # Act
    action_rewrite_xml_namespaces(resolved_params, atp)

    # Assert - always replaces (never merges with) whatever was previously set
    assert atp.namespace_prefixes == expected


def test_action_rewrite_xml_namespaces_duplicate_prefix():
    # Arrange
    atp = generate_class_instance(ActiveTestProcedure, finished_zip_path=None, namespace_prefixes={})

    # Act
    with pytest.raises(ValueError):
        action_rewrite_xml_namespaces({"sep2": "ns1", "csipaus": "ns1"}, atp)

    # Assert
    assert atp.namespace_prefixes == {}


def test_action_override_link_href_insert():
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        link_href_overrides=[LinkHrefOverride("EndDeviceListLink", "/abc")],
    )

    # Act
    action_override_link_href({"link": "ConnectionPointLink", "href": "/def"}, atp)

    # Assert
    assert_list_type(LinkHrefOverride, atp.link_href_overrides, count=2)
    assert [(o.link, o.href) for o in atp.link_href_overrides] == [
        ("EndDeviceListLink", "/abc"),
        ("ConnectionPointLink", "/def"),
    ]


def test_action_override_link_href_update():
    """Specifying an existing link updates its href rather than adding a duplicate"""
    # Arrange
    atp = generate_class_instance(
        ActiveTestProcedure,
        finished_zip_path=None,
        link_href_overrides=[
            LinkHrefOverride("EndDeviceListLink", "/abc"),
            LinkHrefOverride("ConnectionPointLink", "/def"),
        ],
    )

    # Act
    action_override_link_href({"link": "ConnectionPointLink", "href": "/ghi"}, atp)

    # Assert
    assert_list_type(LinkHrefOverride, atp.link_href_overrides, count=2)
    assert [(o.link, o.href) for o in atp.link_href_overrides] == [
        ("EndDeviceListLink", "/abc"),
        ("ConnectionPointLink", "/ghi"),
    ]
