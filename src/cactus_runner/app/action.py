import logging
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from operator import attrgetter
from typing import Any, cast

from cactus_test_definitions.client import Action
from envoy_schema.server.schema.sep2.types import DeviceCategory

from cactus_runner.app.evaluator import (
    resolve_variable_expressions_from_parameters,
)
from cactus_runner.app.finalize import finish_active_test
from cactus_runner.models import (
    ActiveTestProcedure,
    ClientCertificateType,
    ForcedResponseStatusOverride,
    LinkHrefOverride,
    Listener,
    ProxyRouteOverride,
    RunnerState,
)
from cactus_runner.plugin import dtos
from cactus_runner.plugin.backends.common import RunnerBackend, get_site_control_groups_ordered

logger = logging.getLogger(__name__)


INT16_MAX = 32767


def _effective_pow10_multiplier(requested_multiplier: int, watt_values: list[Decimal | float | None]) -> int:
    """Compute the effective pow10 multiplier, increasing it if any watt value would overflow Int16.

    This mirrors the server-side logic in DERControlMapper.map_to_active_power - if a value divided by
    10^multiplier exceeds the Int16 range, the multiplier is automatically increased to fit.

    By pre-computing this in the test runner, the runtime config we send to the server matches
    what the server would actually use, keeping test expectations aligned with reality.
    """
    effective = requested_multiplier
    for value in watt_values:
        if value is None or value == 0:
            continue
        abs_value = abs(float(value))
        # Check if the value fits in Int16 at the current effective multiplier
        if abs_value / 10**effective > INT16_MAX:
            required = math.ceil(math.log10(abs_value / INT16_MAX))
            effective = max(effective, required)
    return effective


class UnknownActionError(Exception):
    """Unknown Cactus Runner Action"""


class FailedActionError(Exception):
    """Error raised when an action failed to execute"""


async def action_enable_steps(
    active_test_procedure: ActiveTestProcedure,
    resolved_parameters: dict[str, Any],
) -> None:
    """Applies the enable-steps action to the active test procedures.

    Each listener has a single test procedure step associated with it. A list of step names to enable is therefore
    sufficient to identify the corresponding steps which are the actual objects that get disabled.

    Step names are defined by the test procedures. They are strings of the form "ALL-01-001", which is the first step
    "001" in the "ALL-01" test procedure.

    In addition to enabling steps, this function also records the start time for (newly enabled) steps with
    wait events.

    Args:
        session: DB session for accessing the envoy database
        active_test_procedure: The currently active test procedure
        resolved_parameters: The fully resolved (expressions replaced with their values) set of action parameters
    """
    steps_to_enable: list[str] = resolved_parameters["steps"]
    for listener in active_test_procedure.listeners:
        if listener.step in steps_to_enable:
            logger.info(f"ACTION enable-steps: Enabling step {listener.step}")
            dt_now = datetime.now(tz=UTC)
            listener.enabled_time = dt_now
            active_test_procedure.step_status[listener.step].started_at = dt_now


async def action_remove_steps(
    active_test_procedure: ActiveTestProcedure,
    resolved_parameters: dict[str, Any],
) -> None:
    """Applies the remove-steps action to the active test procedure.

    Each listener has a single test procedure step associated with it. A list of step names to disable is therefore
    sufficient to identify the corresponding steps which are the actual objects that get disabled.

    Step names are defined by the test procedures. They are strings of the form "ALL-01-001", which is the first step
    "001" in the "ALL-01" test procedure.

    Args:
        session: DB session for accessing the envoy database
        active_test_procedure: The currently active test procedure
        resolved_parameters: The fully resolved (expressions replaced with their values) set of action parameters
    """
    steps_to_remove: list[str] = resolved_parameters["steps"]

    listeners_to_remove: list[Listener] = []
    for listener in active_test_procedure.listeners:
        if listener.step in steps_to_remove:
            listeners_to_remove.append(listener)

    for listener in listeners_to_remove:
        logger.info(f"ACTION remove-steps: Removing listener: {listener}")
        active_test_procedure.listeners.remove(listener)  # mutate the original listeners list
        active_test_procedure.step_status[listener.step].completed_at = datetime.now(tz=UTC)


async def action_finish_test(runner_state: RunnerState, backend: RunnerBackend) -> None:
    await finish_active_test(runner_state, backend)


async def action_set_default_der_control(resolved_parameters: dict[str, Any], backend: RunnerBackend) -> None:

    derp_id: int | str | None = resolved_parameters.get("derp_id", None)
    import_limit_watts = resolved_parameters.get("opModImpLimW", None)
    export_limit_watts = resolved_parameters.get("opModExpLimW", None)
    gen_limit_watts = resolved_parameters.get("opModGenLimW", None)
    load_limit_watts = resolved_parameters.get("opModLoadLimW", None)
    set_grad_w = resolved_parameters.get("setGradW", None)
    cancelled = resolved_parameters.get("cancelled", False)

    # if the test doesn't specifically call out a DERProgram - we select the first one (lowest primacy)
    if derp_id is None:
        all_site_control_groups = await get_site_control_groups_ordered(backend, fsa_ids=None)

        if len(all_site_control_groups) == 0:
            raise Exception("There are no configured DERPrograms - unable to set the DefaultDERControl")
        derp_id = all_site_control_groups[0].site_control_group_id

    await backend.set_site_control_default(
        site_control_group_id=f"{derp_id}",
        default=dtos.SiteControlGroupDefaultWrite(
            import_limit_watts=import_limit_watts,
            export_limit_watts=export_limit_watts,
            generation_limit_watts=gen_limit_watts,
            load_limit_watts=load_limit_watts,
            ramp_rate_percent_per_second=set_grad_w,
            cancelled=cancelled,
        ),
    )


async def action_create_der_program(
    resolved_parameters: dict[str, Any],
    active_test_procedure: ActiveTestProcedure,
    backend: RunnerBackend,
) -> None:
    primacy: int = int(resolved_parameters["primacy"])  # mandatory param
    fsa_id_int: int = int(resolved_parameters.get("fsa_id", 1))
    fsa_id = f"{fsa_id_int}"
    end_device_indexes: list[int] | None = resolved_parameters.get("end_device_indexes", None)
    tag: str | None = resolved_parameters.get("tag", None)

    display_id: int | None = None
    if end_device_indexes:
        # We can't fully implement this for a subset of end_device_indexes - so we just apply it globally
        display_id = len(await backend.get_site_control_groups(fsa_ids=None)) + 1

    site_control_group_id = await backend.create_site_control_group(
        dtos.SiteControlGroupWrite(
            description=f"Primacy {primacy}", primacy=primacy, fsa_id=fsa_id, display_id=display_id
        )
    )

    if tag is not None:
        active_test_procedure.resource_annotations.der_program_ids_by_alias[tag] = site_control_group_id


async def action_create_der_control(  # noqa: C901
    resolved_parameters: dict[str, Any],
    backend: RunnerBackend,
    active_test_procedure: ActiveTestProcedure,
) -> None:

    start_time: datetime = resolved_parameters["start"]
    duration_seconds: int = resolved_parameters["duration_seconds"]
    annotation: str | None = resolved_parameters.get("tag")
    end_device_indexes: list[int] | None = resolved_parameters.get("end_device_indexes", None)

    display_id: int | None = None

    site_group_ids: list[str]
    if not end_device_indexes:
        # We need to know the "active" site - we are interpreting that as the LAST site created/modified by the client
        active_site = await backend.get_active_site()
        if active_site is None:
            raise Exception("No active EndDevice could be resolved. Has an EndDevice been registered?")

        active_site_group = await backend.get_exclusive_site_group(active_site.site_id)
        site_group_ids = [active_site_group.site_group_id]
    else:
        site_group_ids = []
        all_sites = await backend.get_all_sites()
        for idx in end_device_indexes:
            if idx < 0 or idx >= len(all_sites):
                raise Exception(f"end_device_index {idx} doesn't map to a valid EndDevice. {len(all_sites)} registered")
            exclusive_site_group = await backend.get_exclusive_site_group(all_sites[idx].site_id)
            site_group_ids.append(exclusive_site_group.site_group_id)

        # We also need a unique display_id if we are "sharing" this DERControl virtually across multiple EndDevices
        # We could just use the current count of DERControls but that will recycle between test runs - not ideal
        # so we ALSO combine that with a timestamp to get a 64 bit display_id
        existing_controls = await backend.get_site_controls()
        existing_control_count = len(existing_controls)

        now_seconds = int(datetime.now(UTC).timestamp())
        display_id = existing_control_count << 32 | (now_seconds & 0xFFFFFFFF)

    if len(site_group_ids) > 1 and annotation:
        raise Exception("Cannot combine 'tag' and 'end_device_indexes' parameters. This is a test definition error.")

    # We need the parent SiteControlGroup.site_control_group_id to nest this control under. This can be resolved via
    # a direct tag reference - or it can be implied via primacy / fsa_id values.
    der_program_tag: str | None = resolved_parameters.get("der_program_tag", None)
    site_control_group_id: str | None = None
    if der_program_tag is not None:
        site_control_group_id = active_test_procedure.resource_annotations.der_program_ids_by_alias.get(der_program_tag)
        if site_control_group_id is None:
            raise Exception(f"Couldn't find DERProgram with tag '{der_program_tag}'. This is a test definition error.")

    else:
        # For primacy/fsa_id - we need to find the site_control_group with the specified values (creating if required)
        primacy: int = resolved_parameters.get("primacy", 0)
        fsa_id_int: int | None = resolved_parameters.get("fsa_id", None)
        fsa_id: str | None = f"{fsa_id_int}" if fsa_id_int is not None else None
        site_control_groups = await backend.get_site_control_groups()
        if site_control_groups:
            for g in site_control_groups:
                if g.primacy == primacy and (fsa_id is None or fsa_id == g.fsa_id):
                    site_control_group_id = g.site_control_group_id
                    break

        # TODO [2026-08-06 17:00 Copilot]: Replace with backend.create_site_control_group(SiteControlGroupWrite(...)).
        # create_site_control_group returns the int ID directly; the str cast below can remain.
        if site_control_group_id is None:
            site_control_group_id_int = await backend.create_site_control_group(
                dtos.SiteControlGroupWrite(
                    description=f"Primacy {primacy}",
                    primacy=primacy,
                    fsa_id=fsa_id if fsa_id is not None else "1",
                    display_id=None,
                )
            )
            # TODO: temporarily in place as part of plugin architecture implementation.
            site_control_group_id = f"{site_control_group_id_int}"

    randomize_seconds: int | None = resolved_parameters.get("randomizeStart_seconds", None)
    ramp_time_seconds: float | None = resolved_parameters.get("ramp_time_seconds", None)
    energize: bool | None = resolved_parameters.get("opModEnergize", None)
    connect: bool | None = resolved_parameters.get("opModConnect", None)
    import_limit_watts: float | None = resolved_parameters.get("opModImpLimW", None)
    export_limit_watts: float | None = resolved_parameters.get("opModExpLimW", None)
    gen_limit_watts: float | None = resolved_parameters.get("opModGenLimW", None)
    load_limit_watts: float | None = resolved_parameters.get("opModLoadLimW", None)
    set_point_percent: float | None = resolved_parameters.get("opModFixedW", None)

    # Update the pow10 multiplier system config - adjusting upward if any watt values would overflow Int16
    # at the requested multiplier. This mirrors the server's auto-scaling in DERControlMapper.map_to_active_power
    pow_10mult: int | None = resolved_parameters.get("pow_10_multipliers", None)
    if pow_10mult is not None:
        effective_mult = _effective_pow10_multiplier(
            pow_10mult, [import_limit_watts, export_limit_watts, gen_limit_watts, load_limit_watts]
        )
        if effective_mult != pow_10mult:
            logger.info(
                f"Adjusting pow10 multiplier from {pow_10mult} to {effective_mult} "
                f"to fit watt values within Int16 range"
            )
        await backend.update_runtime_config(dtos.RuntimeConfigWrite(site_control_pow10_encoding=effective_mult))

    for site_group_id in site_group_ids:
        await backend.create_site_control(
            site_control_group_id=site_control_group_id,
            control=dtos.SiteControlWrite(
                calculation_log_id=None,
                site_group_id=site_group_id,
                duration_seconds=duration_seconds,
                start_time=start_time,
                randomize_start_seconds=randomize_seconds,
                display_id=display_id,
                set_energized=energize,
                set_connect=connect,
                import_limit_watts=import_limit_watts,
                export_limit_watts=export_limit_watts,
                generation_limit_watts=gen_limit_watts,
                load_limit_watts=load_limit_watts,
                set_point_percentage=set_point_percent,
                ramp_time_seconds=ramp_time_seconds,
            ),
        )

    # If we have tagged a control, we now need to find the site_control_id and add it to the test procedure annotations
    # Ideally this would be part of the admin client return functionality, but for now we will just grab the latest
    # control we made, and match it to the tag
    if annotation is not None:
        controls_raw: Sequence[dtos.SiteControl] = await backend.get_site_controls()
        controls = [c for c in controls_raw if c.site_control_group_id == site_control_group_id]

        if controls:
            sorted_controls = sorted(controls, key=attrgetter("created_time"), reverse=True)
            latest_site_control_id = sorted_controls[0].site_control_id
        else:
            raise FailedActionError("No controls exist for this site control group despite creation in this action.")

        # We know due to an earlier check that if we have a tag annotation - there will ONLY be a single control created
        active_test_procedure.resource_annotations.der_control_ids_by_alias[annotation] = latest_site_control_id


async def action_cancel_active_controls(backend: RunnerBackend) -> None:
    site_control_groups = await backend.get_site_control_groups()
    if site_control_groups:
        await backend.cancel_active_site_controls()


async def action_set_comms_rate(resolved_parameters: dict[str, Any], backend: RunnerBackend) -> None:
    dcap_poll_seconds: int | None = resolved_parameters.get("dcap_poll_seconds", None)
    edev_list_poll_seconds: int | None = resolved_parameters.get("edev_list_poll_seconds", None)
    fsa_list_poll_seconds: int | None = resolved_parameters.get("fsa_list_poll_seconds", None)
    derp_list_poll_seconds: int | None = resolved_parameters.get("derp_list_poll_seconds", None)
    der_list_poll_seconds: int | None = resolved_parameters.get("der_list_poll_seconds", None)
    mup_post_seconds: int | None = resolved_parameters.get("mup_post_seconds", None)
    mup_list_poll_seconds: int | None = resolved_parameters.get("mup_list_poll_seconds", None)
    edev_post_seconds: int | None = resolved_parameters.get("edev_post_seconds", None)

    # If we have any of the server config values set - send that request
    if any(
        [
            dcap_poll_seconds,
            edev_list_poll_seconds,
            der_list_poll_seconds,
            derp_list_poll_seconds,
            fsa_list_poll_seconds,
            mup_post_seconds,
            mup_list_poll_seconds,
        ]
    ):
        await backend.update_runtime_config(
            dtos.RuntimeConfigWrite(
                dcap_pollrate_seconds=dcap_poll_seconds,
                edevl_pollrate_seconds=edev_list_poll_seconds,
                derl_pollrate_seconds=der_list_poll_seconds,
                derpl_pollrate_seconds=derp_list_poll_seconds,
                fsal_pollrate_seconds=fsa_list_poll_seconds,
                mup_postrate_seconds=mup_post_seconds,
                mupl_pollrate_seconds=mup_list_poll_seconds,
            )
        )

    # If we are updating the active EndDevice postRate - send that request
    if edev_post_seconds is not None:
        active_site = await backend.get_active_site()
        if active_site is None:
            raise Exception("No active EndDevice could be resolved. Has an EndDevice been registered?")

        await backend.update_site_post_rate(site_id=active_site.site_id, post_rate_seconds=edev_post_seconds)


async def action_register_end_device(
    active_test_procedure: ActiveTestProcedure, resolved_parameters: dict[str, Any], backend: RunnerBackend
) -> None:
    """
    Register an end device for the test. Skip if a site with the same lfdi already exists, allowing the action to be
    re-run in playlist mode where site data is preserved between tests.
    """
    nmi: str | None = resolved_parameters.get("nmi", None)
    registration_pin: int | None = resolved_parameters.get("registration_pin", None)
    aggregator_lfdi: str | None = resolved_parameters.get("aggregator_lfdi", None)
    aggregator_sfdi: int | None = resolved_parameters.get("aggregator_sfdi", None)
    now = datetime.now(tz=UTC)

    lfdi: str
    sfdi: int
    if (
        active_test_procedure.client_certificate_type == ClientCertificateType.AGGREGATOR
        and aggregator_lfdi is not None
        and aggregator_sfdi is not None
    ):
        lfdi = (aggregator_lfdi[0:32] + f"{active_test_procedure.pen:08}").upper()
        sfdi = aggregator_sfdi
    else:
        lfdi = active_test_procedure.client_lfdi.upper()
        sfdi = active_test_procedure.client_sfdi

    # Check if site already exists
    lfdi_upper = lfdi.upper()
    all_sites = await backend.get_all_sites()
    existing_sites = [s for s in all_sites if s.lfdi.upper() == lfdi_upper]
    if existing_sites:
        logger.info(f"Site with lfdi {lfdi_upper} already exists, skipping registration")
        return

    await backend.register_site(
        site=dtos.SiteWrite(
            nmi=nmi,
            aggregator_id=active_test_procedure.client_aggregator_id,
            timezone_id="Australia/Brisbane",
            created_time=now,
            changed_time=now,
            lfdi=lfdi_upper,
            sfdi=sfdi,
            device_category=cast(DeviceCategory, 0),
            registration_pin=registration_pin if registration_pin is not None else 1,
        )
    )


def action_communications_status(
    active_test_procedure: ActiveTestProcedure, resolved_parameters: dict[str, Any]
) -> None:
    comms_enabled: bool = resolved_parameters["enabled"]
    active_test_procedure.communications_disabled = not comms_enabled


async def action_edev_registration_links(resolved_parameters: dict[str, Any], backend: RunnerBackend) -> None:
    """Implements edev-registration-links action"""
    links_enabled: bool = resolved_parameters["enabled"]

    await backend.update_runtime_config(dtos.RuntimeConfigWrite(disable_edev_registration=not links_enabled))


async def action_remove_function_set_assignment(resolved_parameters: dict[str, Any], backend: RunnerBackend) -> None:
    # TODO: This should be changed to str to suit potentially more systems with custom test definitions.
    fsa_id: int = resolved_parameters["fsa_id"]  # Mandatory param

    # Identify which site control groups have the nominated function set assignment ID - and remove that FSA ID
    # via the an admin interface
    await backend.remove_function_set_assignment(fsa_id=f"{fsa_id}")


def action_add_proxy_route(resolved_parameters: dict[str, Any], active_test_procedure: ActiveTestProcedure) -> None:
    route: str = resolved_parameters["route"]  # Mandatory param
    proxy_to: str = resolved_parameters["proxy_to"]  # Mandatory param

    # Look for a proxy to update
    for override in active_test_procedure.proxy_route_overrides:
        if override.route == route:
            logger.info(f"Updating proxy route override '{route}' from '{override.proxy_to}' to '{proxy_to}'")
            override.proxy_to = proxy_to
            return

    active_test_procedure.proxy_route_overrides.append(ProxyRouteOverride(route=route, proxy_to=proxy_to))


def action_force_response_status(
    resolved_parameters: dict[str, Any], active_test_procedure: ActiveTestProcedure
) -> None:
    endpoint: str = resolved_parameters["endpoint"]  # Mandatory
    status: int = resolved_parameters["status"]  # Mandatory
    retry_after_seconds: int | None = resolved_parameters.get("retry_after_seconds")
    duration_seconds: int | None = resolved_parameters.get("duration_seconds")

    expires_at = datetime.now(UTC) + timedelta(seconds=duration_seconds) if duration_seconds is not None else None

    # Look for an existing override to replace (also acts as the "clear" mechanism - calling this action again
    # for the same endpoint always replaces whatever override was previously in effect)
    for override in active_test_procedure.forced_response_status_overrides:
        if override.route == endpoint:
            logger.info(f"Updating forced response status override '{endpoint}' to {status}")
            override.status = status
            override.retry_after_seconds = retry_after_seconds
            override.expires_at = expires_at
            return

    active_test_procedure.forced_response_status_overrides.append(
        ForcedResponseStatusOverride(
            route=endpoint, status=status, retry_after_seconds=retry_after_seconds, expires_at=expires_at
        )
    )


def action_rewrite_xml_namespaces(
    resolved_parameters: dict[str, Any], active_test_procedure: ActiveTestProcedure
) -> None:
    namespace_prefixes: dict[str, str] = {
        k: resolved_parameters[k] for k in ("sep2", "csipaus") if resolved_parameters.get(k) is not None
    }
    if len(set(namespace_prefixes.values())) != len(namespace_prefixes):
        raise ValueError(f"sep2 and csipaus must use different prefixes. Got {namespace_prefixes}")

    active_test_procedure.namespace_prefixes = namespace_prefixes


def action_override_link_href(resolved_parameters: dict[str, Any], active_test_procedure: ActiveTestProcedure) -> None:
    link: str = resolved_parameters["link"]  # Mandatory param
    href: str = resolved_parameters["href"]  # Mandatory param

    # Look for an override to update
    for override in active_test_procedure.link_href_overrides:
        if override.link == link:
            logger.info(f"Updating link href override '{link}' from '{override.href}' to '{href}'")
            override.href = href
            return

    active_test_procedure.link_href_overrides.append(LinkHrefOverride(link=link, href=href))


async def apply_action(  # noqa: C901
    action: Action,
    runner_state: RunnerState,
    backend: RunnerBackend,
) -> None:
    """Applies the action to the active test procedure.

    Actions describe operations such as activate or disabling steps.

    Args:
        action (Action): The Action to apply to the active test procedure.
        runner_state (RunnerState): The current state of the runner. If not active_test_procedure then this exits early.
        backend (RunnerBackend): Object tasked with interacting with the underlying utility server to complete
            protocol tasks.

    Raises:
        UnknownActionError: Raised if this function has no implementation for the provided `action.type`.
    """
    active_test_procedure = runner_state.active_test_procedure
    if not active_test_procedure:
        return

    resolver = backend.get_expression_resolver()
    resolved_with_metadata_parameters = await resolve_variable_expressions_from_parameters(
        resolver, active_test_procedure, action.parameters
    )
    resolved_parameters = {k: v.value for k, v in resolved_with_metadata_parameters.items()}
    logger.info(f"Executing action {action} with parameters {resolved_parameters}")
    try:
        match action.type:
            case "enable-steps":
                await action_enable_steps(active_test_procedure, resolved_parameters)
                return
            case "remove-steps":
                await action_remove_steps(active_test_procedure, resolved_parameters)
                return
            case "finish-test":
                await action_finish_test(runner_state, backend)
                return
            case "set-default-der-control":
                await action_set_default_der_control(resolved_parameters, backend)
                return
            case "create-der-control":
                await action_create_der_control(resolved_parameters, backend, active_test_procedure)
                return
            case "create-der-program":
                await action_create_der_program(resolved_parameters, active_test_procedure, backend)
                return
            case "cancel-active-der-controls":
                await action_cancel_active_controls(backend)
                return
            case "set-comms-rate":
                await action_set_comms_rate(resolved_parameters, backend)
                return
            case "register-end-device":
                await action_register_end_device(active_test_procedure, resolved_parameters, backend)
                return
            case "communications-status":
                action_communications_status(active_test_procedure, resolved_parameters)
                return
            case "edev-registration-links":
                await action_edev_registration_links(resolved_parameters, backend)
                return
            case "remove-function-set-assignment":
                await action_remove_function_set_assignment(resolved_parameters, backend)
                return
            case "add-proxy-route":
                action_add_proxy_route(resolved_parameters, active_test_procedure)
                return
            case "force-response-status":
                action_force_response_status(resolved_parameters, active_test_procedure)
                return
            case "rewrite-xml-namespaces":
                action_rewrite_xml_namespaces(resolved_parameters, active_test_procedure)
                return
            case "override-link-href":
                action_override_link_href(resolved_parameters, active_test_procedure)
                return

    except Exception as exc:
        logger.error(f"Failed executing action {action}", exc_info=exc)
        raise FailedActionError(f"Failed executing action '{action.type}', with exception {exc}") from None

    raise UnknownActionError(f"Unrecognised action '{action.type}'. This is a problem with the test definition")


async def apply_actions(
    listener: Listener,
    runner_state: RunnerState,
    backend: RunnerBackend,
) -> None:
    """Applies all actions for the given listener.

    Logs an error if the action was able to be executed.

    Args:
        listener (Listener): An instance of Listener whose actions will be applied.
        active_test_procedure (ActiveTestProcedure): The currently active test procedure.
    """
    for action in listener.actions:
        try:
            await apply_action(action=action, runner_state=runner_state, backend=backend)
        except (UnknownActionError, FailedActionError) as e:
            logger.error(f"Error. Unable to execute action for step={listener.step}: {repr(e)}")
