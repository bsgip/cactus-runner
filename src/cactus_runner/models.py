from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

from cactus_schema.runner import (
    ClientInteraction,
    ClientInteractionType,
    ManualActionLog,
    RequestEntry,
    StepStatus,
    WarningEntry,
)
from cactus_test_definitions import CSIPAusVersion
from cactus_test_definitions.client import Event, TestProcedure
from dataclass_wizard import JSONWizard
from envoy.server.model.site import Site as EnvoySite
from envoy.server.model.site import SiteDERAvailability as EnvoySiteDERAvailability
from envoy.server.model.site import SiteDERRating as EnvoySiteDERRating
from envoy.server.model.site import SiteDERSetting as EnvoySiteDERSetting
from envoy.server.model.site import SiteDERStatus as EnvoySiteDERStatus
from envoy.server.model.site_reading import SiteReadingType
from envoy_schema.server.schema.sep2.der import (
    AbnormalCategoryType,
    AlarmStatusType,
    ConnectStatusType,
    DERControlType,
    DERType,
    DOESupportedMode,
    InverterStatusType,
    LocalControlModeStatusType,
    NormalCategoryType,
    OperationalModeStatusType,
    StorageModeStatusType,
    VPPControlType,
)
from envoy_schema.server.schema.sep2.types import (
    AccumulationBehaviourType,
    CommodityType,
    DataQualifierType,
    DeviceCategory,
    FlowDirectionType,
    KindType,
    PhaseCode,
    RoleFlagsType,
    UomType,
)

from cactus_runner.app.timeline import Timeline
from cactus_runner.plugin import dtos


class ClientCertificateType(StrEnum):
    AGGREGATOR = "Aggregator"
    DEVICE = "Device"


@dataclass
class InitialisedCertificates:
    """Certificates shared with the runner during initialisation. These certs should be the ONLY certificates that can
    interact with the runner/underlying envoy instance"""

    client_certificate_type: ClientCertificateType | None = None
    client_certificate: str | None = None
    client_lfdi: str | None = None
    client_aggregator_id: str | None = None  # Stored for reuse when advancing to the next playlist test


@dataclass
class Listener:
    step: str
    event: Event
    actions: list[Any]
    enabled_time: datetime | None = None  # Set to the TZ aware datetime when this Listener was enabled. None = disabled


@dataclass
class StepInfo:
    started_at: datetime | None = None
    completed_at: datetime | None = None

    def get_step_status(self) -> StepStatus:
        if self.completed_at:
            return StepStatus.RESOLVED
        elif self.started_at:
            return StepStatus.ACTIVE
        else:
            return StepStatus.PENDING


@dataclass
class ResourceAnnotations:
    """`Alias: ID` pairs."""

    der_program_ids_by_alias: dict[str, str] = field(default_factory=dict)
    der_control_ids_by_alias: dict[str, str] = field(default_factory=dict)
    tariff_profile_ids_by_alias: dict[str, str] = field(default_factory=dict)
    rate_component_ids_by_alias: dict[str, str] = field(default_factory=dict)
    time_tariff_interval_ids_by_alias: dict[str, str] = field(default_factory=dict)


@dataclass
class RandomValues:
    """Random values as used within a test"""

    # All values will be distinct - there will be NO collisions in values
    random_uri_by_key: dict[str, str] = field(default_factory=dict)


@dataclass
class ProxyRouteOverride:
    """Overrides a specific client proxy to the underlying utility server"""

    route: str  # The route to be matched - sans any MOUNT_PREFIX
    proxy_to: str  # The route on the utility server that the matched request should be redirected to


@dataclass
class ForcedResponseStatusOverride:
    """Forces matching proxied requests to receive a synthetic status response instead of being forwarded"""

    route: str  # The route to be matched - sans any MOUNT_PREFIX (same as ProxyRouteOverride)
    status: int
    retry_after_seconds: int | None = None  # If set - sent to the client as the Retry-After response header
    expires_at: datetime | None = None  # TZ aware. None = never expires (until cleared by another override)


@dataclass
class WellKnownEntry:
    """Represents an entry in the csip-aus .well-known file"""

    version: str  # The "version" label associated with the entry - normally references the CSIP-Aus version label

    dcap_paths: list[
        str
    ]  # The list of DeviceCapability path URIs (eg /dcap). Exclusive of mount points/server prefixes


@dataclass
class ActiveTestProcedure:
    name: str
    definition: TestProcedure
    yaml_definition: str  # The raw YAML that definition was parsed from
    csip_aus_version: CSIPAusVersion  # What CSIP aus version did is this run communicating with?
    initialised_at: datetime  # When did the test initialise - timezone aware
    started_at: datetime | None  # When did the test start (None if it hasn't started yet) - timezone aware
    listeners: list[Listener]
    step_status: dict[str, StepInfo]
    client_certificate_type: ClientCertificateType  # Human readable text to identify source of cert.
    client_aggregator_id: str  # What aggregator ID will be the client operating as? (0 for device certs)
    client_lfdi: str  # The LFDI of the client certificate expected for the test (Either aggregator or device client)
    client_sfdi: int  # The SFDI of the client certificate expected for the test (Either aggregator or device client)
    run_id: str | None  # Metadata about what "id" has been assigned to this test (from external) - if any
    pen: int  # Private Enterprise Number (PEN). A value of 0 means no valid PEN avaiable.
    subscription_domain: str | None = None
    is_static_url: bool | None = None
    run_group_id: str | None = None
    run_group_name: str | None = None
    user_id: str | None = None
    user_name: str | None = None
    communications_disabled: bool = False
    finished_zip_path: Path | None = (
        None  # Path to finalised ZIP file on disk. If not None this test is "done" and shouldn't update events/state
    )
    finished_at: datetime | None = None  # When did the test finish (None if it hasn't finished yet)
    resource_annotations: ResourceAnnotations = field(default_factory=ResourceAnnotations)
    random_values: RandomValues = field(default_factory=RandomValues)
    proxy_route_overrides: list[ProxyRouteOverride] = field(default_factory=list)
    forced_response_status_overrides: list[ForcedResponseStatusOverride] = field(default_factory=list)
    warnings: dict[str, WarningEntry] = field(default_factory=dict)
    manual_action_history: list[ManualActionLog] = field(default_factory=list)  # Out-of-band actions (eg: from UI)
    well_known_entries: list[WellKnownEntry] = field(default_factory=list)

    def is_finished(self) -> bool:
        """True if the active test procedure has been marked as finished. That is, there is no more test data to
        accumulate and any client events should be ignored"""
        return self.finished_zip_path is not None

    def is_started(self) -> bool:
        """True if the test procedure has been started (listeners can't be used - there may be none)"""
        return self.started_at is not None


@dataclass
class RunnerState:
    """Represents the current state of the Runner.

    This tracks the state of an active test procedure if there is one.

    aiohttp uses the app instance as a means for sharing global data using AppKeys. We use
    this mechanism to share the active test procedure between different requests.

    However aiohttp (rightly) complains when replacing objects pointed to by AppKeys with different
    instances after the app has been started; in other words the app gets frozen.
    The reason for this, is that blindly mutating global state in async handlers could
    get someone into a mess.

    We are a special case in this regard,
    - Each runner will have only one client.
    - Even those the app supports asynchronous handling of requests, it is a reasonable
      expectation that the client will mostly interact synchronously i.e.
      they will wait for a response from the runner before issuing subsequent requests.
    - Finally care has been taken to handle requests in their entirety before returning control back
      to the async loop. We do this by not calling await on subtasks but calling them instead
      synchronously. Examples include,
        1. In 'start_test_procedure' the database operations ('register_aggregator' and 'apply_db_precondition') are
           handled via synchronous function calls.
        2. In 'handle_all_request_types' we update the active test procedure with the synchronous functions
           'apply_action' and 'handle_event'.

    By wrapping the ActiveTestProcedure object within a RunnerState object we are
    free to mutate the `active_test_procedure` when needed and even set it to None
    when no test procedure is active without aiohttp "seeing" the mutation and complaining.
    """

    active_test_procedure: ActiveTestProcedure | None = None
    request_history: list[RequestEntry] = field(default_factory=list)
    client_interactions: list[ClientInteraction] = field(
        default_factory=lambda: [
            ClientInteraction(interaction_type=ClientInteractionType.RUNNER_START, timestamp=datetime.now(UTC))
        ]
    )

    # Only set if this test has been explicitly failed by an action
    # a non empty value here implies that the test is FAILED despite what anything else says
    # eg: The client resolves a endpoint that the test procedure is explicitly marking as a failure
    fail_message: str | None = None

    @property
    def last_client_interaction(self) -> ClientInteraction:
        return self.client_interactions[-1]

    def interaction_timestamp(self, interaction_type: ClientInteractionType) -> datetime | None:
        """Returns the timestamp of the first client interaction of type 'interaction_type'"""
        for client_interaction in self.client_interactions:
            if client_interaction.interaction_type == interaction_type:
                return client_interaction.timestamp
        return None


@dataclass
class CheckResult:
    """Represents the results of a running a single check"""

    passed: (
        bool | None
    )  # True if the check is considered passed or successful. False if it failed and None for the check was skipped
    description: str | None  # Human readable description of what the check "considered" or wants to elaborate about


@dataclass(frozen=True)
class ReadingType(JSONWizard):
    site_reading_type_id: int
    aggregator_id: int
    site_id: int
    mrid: str
    group_id: int
    group_mrid: str

    uom: UomType
    data_qualifier: DataQualifierType
    flow_direction: FlowDirectionType
    accumulation_behaviour: AccumulationBehaviourType
    kind: KindType
    phase: PhaseCode
    power_of_ten_multiplier: int
    default_interval_seconds: int
    role_flags: RoleFlagsType

    description: str | None
    group_version: int | None
    group_status: int | None
    commodity: CommodityType | None

    created_time: datetime
    changed_time: datetime

    # site: Site | None

    @classmethod
    def from_site_reading_type(cls, srt: SiteReadingType) -> Self:
        """Converts a sqlalchemy SiteReadingType (from envoy) to a serialisable ReadingType"""
        return cls(
            site_reading_type_id=srt.site_reading_type_id,
            aggregator_id=srt.aggregator_id,
            site_id=srt.site_id,
            mrid=srt.mrid,
            group_id=srt.group_id,
            group_mrid=srt.group_mrid,
            uom=srt.uom,
            data_qualifier=srt.data_qualifier,
            flow_direction=srt.flow_direction,
            accumulation_behaviour=srt.accumulation_behaviour,
            kind=srt.kind,
            phase=srt.phase,
            power_of_ten_multiplier=srt.power_of_ten_multiplier,
            default_interval_seconds=srt.default_interval_seconds,
            role_flags=srt.role_flags,
            description=srt.description,
            group_version=srt.group_version,
            group_status=srt.group_status,
            commodity=srt.commodity,
            created_time=srt.created_time,
            changed_time=srt.changed_time,
        )

    @classmethod
    def from_final_report_dto(cls, srt: dtos.SiteReadingTypeFinalReport) -> Self:
        """Converts a SiteReadingTypeFinalReport DTO to a serialisable ReadingType"""
        return cls(
            site_reading_type_id=srt.site_reading_type_id,
            aggregator_id=srt.aggregator_id,
            site_id=srt.site_id,
            mrid=srt.mrid,
            group_id=srt.group_id,
            group_mrid=srt.group_mrid,
            uom=srt.uom,
            data_qualifier=srt.data_qualifier,
            flow_direction=srt.flow_direction,
            accumulation_behaviour=srt.accumulation_behaviour,
            kind=srt.kind,
            phase=srt.phase,
            power_of_ten_multiplier=srt.power_of_ten_multiplier,
            default_interval_seconds=srt.default_interval_seconds,
            role_flags=srt.role_flags,
            description=srt.description,
            group_version=srt.group_version,
            group_status=srt.group_status,
            commodity=srt.commodity,
            created_time=srt.created_time,
            changed_time=srt.changed_time,
        )


@dataclass
class PackedReadings(JSONWizard):
    reading_type: ReadingType
    readings_as_json: str | None
    reading_counts: int


@dataclass(frozen=True)
class SiteDERRating(JSONWizard):
    site_der_rating_id: str
    site_id: str
    created_time: datetime
    changed_time: datetime

    modes_supported: DERControlType | None
    abnormal_category: AbnormalCategoryType | None
    max_a_value: int | None
    max_a_multiplier: int | None
    max_ah_value: int | None
    max_ah_multiplier: int | None
    max_charge_rate_va_value: int | None
    max_charge_rate_va_multiplier: int | None
    max_charge_rate_w_value: int | None
    max_charge_rate_w_multiplier: int | None
    max_discharge_rate_va_value: int | None
    max_discharge_rate_va_multiplier: int | None
    max_discharge_rate_w_value: int | None
    max_discharge_rate_w_multiplier: int | None
    max_v_value: int | None
    max_v_multiplier: int | None
    max_va_value: int | None
    max_va_multiplier: int | None
    max_var_value: int | None
    max_var_multiplier: int | None
    max_var_neg_value: int | None
    max_var_neg_multiplier: int | None
    max_w_value: int
    max_w_multiplier: int
    max_wh_value: int | None
    max_wh_multiplier: int | None
    min_pf_over_excited_displacement: int | None
    min_pf_over_excited_multiplier: int | None
    min_pf_under_excited_displacement: int | None
    min_pf_under_excited_multiplier: int | None
    min_v_value: int | None
    min_v_multiplier: int | None
    normal_category: NormalCategoryType | None
    over_excited_pf_displacement: int | None
    over_excited_pf_multiplier: int | None
    over_excited_w_value: int | None
    over_excited_w_multiplier: int | None
    reactive_susceptance_value: int | None
    reactive_susceptance_multiplier: int | None
    under_excited_pf_displacement: int | None
    under_excited_pf_multiplier: int | None
    under_excited_w_value: int | None
    under_excited_w_multiplier: int | None
    v_nom_value: int | None
    v_nom_multiplier: int | None
    der_type: DERType
    doe_modes_supported: DOESupportedMode | None
    vpp_modes_supported: VPPControlType | None = None

    @classmethod
    def from_site_der_rating(cls, rating: EnvoySiteDERRating | None) -> Self | None:
        if rating is None:
            return None
        return cls(
            site_der_rating_id=f"{rating.site_der_rating_id}",
            site_id=f"{rating.site_id}",
            created_time=rating.created_time,
            changed_time=rating.changed_time,
            modes_supported=rating.modes_supported,
            abnormal_category=rating.abnormal_category,
            max_a_value=rating.max_a_value,
            max_a_multiplier=rating.max_a_multiplier,
            max_ah_value=rating.max_ah_value,
            max_ah_multiplier=rating.max_ah_multiplier,
            max_charge_rate_va_value=rating.max_charge_rate_va_value,
            max_charge_rate_va_multiplier=rating.max_charge_rate_va_multiplier,
            max_charge_rate_w_value=rating.max_charge_rate_w_value,
            max_charge_rate_w_multiplier=rating.max_charge_rate_w_multiplier,
            max_discharge_rate_va_value=rating.max_discharge_rate_va_value,
            max_discharge_rate_va_multiplier=rating.max_discharge_rate_va_multiplier,
            max_discharge_rate_w_value=rating.max_discharge_rate_w_value,
            max_discharge_rate_w_multiplier=rating.max_discharge_rate_w_multiplier,
            max_v_value=rating.max_v_value,
            max_v_multiplier=rating.max_v_multiplier,
            max_va_value=rating.max_va_value,
            max_va_multiplier=rating.max_va_multiplier,
            max_var_value=rating.max_var_value,
            max_var_multiplier=rating.max_var_multiplier,
            max_var_neg_value=rating.max_var_neg_value,
            max_var_neg_multiplier=rating.max_var_neg_multiplier,
            max_w_value=rating.max_w_value,
            max_w_multiplier=rating.max_w_multiplier,
            max_wh_value=rating.max_wh_value,
            max_wh_multiplier=rating.max_wh_multiplier,
            min_pf_over_excited_displacement=rating.min_pf_over_excited_displacement,
            min_pf_over_excited_multiplier=rating.min_pf_over_excited_multiplier,
            min_pf_under_excited_displacement=rating.min_pf_under_excited_displacement,
            min_pf_under_excited_multiplier=rating.min_pf_under_excited_multiplier,
            min_v_value=rating.min_v_value,
            min_v_multiplier=rating.min_v_multiplier,
            normal_category=rating.normal_category,
            over_excited_pf_displacement=rating.over_excited_pf_displacement,
            over_excited_pf_multiplier=rating.over_excited_pf_multiplier,
            over_excited_w_value=rating.over_excited_w_value,
            over_excited_w_multiplier=rating.over_excited_w_multiplier,
            reactive_susceptance_value=rating.reactive_susceptance_value,
            reactive_susceptance_multiplier=rating.reactive_susceptance_multiplier,
            under_excited_pf_displacement=rating.under_excited_pf_displacement,
            under_excited_pf_multiplier=rating.under_excited_pf_multiplier,
            under_excited_w_value=rating.under_excited_w_value,
            under_excited_w_multiplier=rating.under_excited_w_multiplier,
            v_nom_value=rating.v_nom_value,
            v_nom_multiplier=rating.v_nom_multiplier,
            der_type=rating.der_type,
            doe_modes_supported=rating.doe_modes_supported,
            vpp_modes_supported=rating.vpp_modes_supported,
        )


@dataclass(frozen=True)
class SiteDERSetting(JSONWizard):
    site_der_setting_id: int
    site_id: int
    created_time: datetime
    changed_time: datetime
    modes_enabled: DERControlType | None
    es_delay: int | None
    es_high_freq: int | None
    es_high_volt: int | None
    es_low_freq: int | None
    es_low_volt: int | None
    es_ramp_tms: int | None
    es_random_delay: int | None
    grad_w: int
    max_a_value: int | None
    max_a_multiplier: int | None
    max_ah_value: int | None
    max_ah_multiplier: int | None
    max_charge_rate_va_value: int | None
    max_charge_rate_va_multiplier: int | None
    max_charge_rate_w_value: int | None
    max_charge_rate_w_multiplier: int | None
    max_discharge_rate_va_value: int | None
    max_discharge_rate_va_multiplier: int | None
    max_discharge_rate_w_value: int | None
    max_discharge_rate_w_multiplier: int | None
    max_v_value: int | None
    max_v_multiplier: int | None
    max_va_value: int | None
    max_va_multiplier: int | None
    max_var_value: int | None
    max_var_multiplier: int | None
    max_var_neg_value: int | None
    max_var_neg_multiplier: int | None
    max_w_value: int
    max_w_multiplier: int
    max_wh_value: int | None
    max_wh_multiplier: int | None
    min_pf_over_excited_displacement: int | None
    min_pf_over_excited_multiplier: int | None
    min_pf_under_excited_displacement: int | None
    min_pf_under_excited_multiplier: int | None
    min_v_value: int | None
    min_v_multiplier: int | None
    soft_grad_w: int | None
    v_nom_value: int | None
    v_nom_multiplier: int | None
    v_ref_value: int | None
    v_ref_multiplier: int | None
    v_ref_ofs_value: int | None
    v_ref_ofs_multiplier: int | None
    doe_modes_enabled: DOESupportedMode | None
    vpp_modes_enabled: VPPControlType | None = None
    min_wh_value: int | None = None
    min_wh_multiplier: int | None = None

    @classmethod
    def from_site_der_setting(cls, setting: EnvoySiteDERSetting | None) -> Self | None:
        if setting is None:
            return None

        return cls(
            site_der_setting_id=setting.site_der_setting_id,
            site_id=setting.site_id,
            created_time=setting.created_time,
            changed_time=setting.changed_time,
            modes_enabled=setting.modes_enabled,
            es_delay=setting.es_delay,
            es_high_freq=setting.es_high_freq,
            es_high_volt=setting.es_high_volt,
            es_low_freq=setting.es_low_freq,
            es_low_volt=setting.es_low_volt,
            es_ramp_tms=setting.es_ramp_tms,
            es_random_delay=setting.es_random_delay,
            grad_w=setting.grad_w,
            max_a_value=setting.max_a_value,
            max_a_multiplier=setting.max_a_multiplier,
            max_ah_value=setting.max_ah_value,
            max_ah_multiplier=setting.max_ah_multiplier,
            max_charge_rate_va_value=setting.max_charge_rate_va_value,
            max_charge_rate_va_multiplier=setting.max_charge_rate_va_multiplier,
            max_charge_rate_w_value=setting.max_charge_rate_w_value,
            max_charge_rate_w_multiplier=setting.max_charge_rate_w_multiplier,
            max_discharge_rate_va_value=setting.max_discharge_rate_va_value,
            max_discharge_rate_va_multiplier=setting.max_discharge_rate_va_multiplier,
            max_discharge_rate_w_value=setting.max_discharge_rate_w_value,
            max_discharge_rate_w_multiplier=setting.max_discharge_rate_w_multiplier,
            max_v_value=setting.max_v_value,
            max_v_multiplier=setting.max_v_multiplier,
            max_va_value=setting.max_va_value,
            max_va_multiplier=setting.max_va_multiplier,
            max_var_value=setting.max_var_value,
            max_var_multiplier=setting.max_var_multiplier,
            max_var_neg_value=setting.max_var_neg_value,
            max_var_neg_multiplier=setting.max_var_neg_multiplier,
            max_w_value=setting.max_w_value,
            max_w_multiplier=setting.max_w_multiplier,
            max_wh_value=setting.max_wh_value,
            max_wh_multiplier=setting.max_wh_multiplier,
            min_pf_over_excited_displacement=setting.min_pf_over_excited_displacement,
            min_pf_over_excited_multiplier=setting.min_pf_over_excited_multiplier,
            min_pf_under_excited_displacement=setting.min_pf_under_excited_displacement,
            min_pf_under_excited_multiplier=setting.min_pf_under_excited_multiplier,
            min_v_value=setting.min_v_value,
            min_v_multiplier=setting.min_v_multiplier,
            soft_grad_w=setting.soft_grad_w,
            v_nom_value=setting.v_nom_value,
            v_nom_multiplier=setting.v_nom_multiplier,
            v_ref_value=setting.v_ref_value,
            v_ref_multiplier=setting.v_ref_multiplier,
            v_ref_ofs_value=setting.v_ref_ofs_value,
            v_ref_ofs_multiplier=setting.v_ref_ofs_multiplier,
            doe_modes_enabled=setting.doe_modes_enabled,
            vpp_modes_enabled=setting.vpp_modes_enabled,
            min_wh_value=setting.min_wh_value,
            min_wh_multiplier=setting.min_wh_multiplier,
        )


@dataclass(frozen=True)
class SiteDERAvailability(JSONWizard):
    site_der_availability_id: int
    site_id: int
    created_time: datetime
    changed_time: datetime
    availability_duration_sec: int | None
    max_charge_duration_sec: int | None
    reserved_charge_percent: Decimal | None
    reserved_deliver_percent: Decimal | None
    estimated_var_avail_value: int | None
    estimated_var_avail_multiplier: int | None
    estimated_w_avail_value: int | None
    estimated_w_avail_multiplier: int | None

    @classmethod
    def from_site_der_availability(cls, availability: EnvoySiteDERAvailability | None) -> Self | None:
        if availability is None:
            return None
        return cls(
            site_der_availability_id=availability.site_der_availability_id,
            site_id=availability.site_id,
            created_time=availability.created_time,
            changed_time=availability.changed_time,
            availability_duration_sec=availability.availability_duration_sec,
            max_charge_duration_sec=availability.max_charge_duration_sec,
            reserved_charge_percent=availability.reserved_charge_percent,
            reserved_deliver_percent=availability.reserved_deliver_percent,
            estimated_var_avail_value=availability.estimated_var_avail_value,
            estimated_var_avail_multiplier=availability.estimated_var_avail_multiplier,
            estimated_w_avail_value=availability.estimated_w_avail_value,
            estimated_w_avail_multiplier=availability.estimated_w_avail_multiplier,
        )


@dataclass(frozen=True)
class SiteDERStatus(JSONWizard):
    site_der_status_id: int
    site_id: int
    created_time: datetime
    changed_time: datetime
    alarm_status: AlarmStatusType | None
    generator_connect_status: ConnectStatusType | None
    generator_connect_status_time: datetime | None
    inverter_status: InverterStatusType | None
    inverter_status_time: datetime | None
    local_control_mode_status: LocalControlModeStatusType | None
    local_control_mode_status_time: datetime | None
    manufacturer_status: str | None
    manufacturer_status_time: datetime | None
    operational_mode_status: OperationalModeStatusType | None
    operational_mode_status_time: datetime | None
    state_of_charge_status: int | None
    state_of_charge_status_time: datetime | None
    storage_mode_status: StorageModeStatusType | None
    storage_mode_status_time: datetime | None
    storage_connect_status: ConnectStatusType | None
    storage_connect_status_time: datetime | None

    @classmethod
    def from_site_der_status(cls, status: EnvoySiteDERStatus | None) -> Self | None:
        if status is None:
            return None
        return None


@dataclass(frozen=True)
class SiteDER(JSONWizard):
    """The virtual DER for a site. Envoy has now dropped the site_der table
    and we should probably update this, but for now keeps reporting, orchestrator and ui interfaces the same"""

    site_id: int
    created_time: datetime
    changed_time: datetime
    site_der_rating: SiteDERRating | None
    site_der_setting: SiteDERSetting | None
    site_der_availability: SiteDERAvailability | None
    site_der_status: SiteDERStatus | None

    @classmethod
    def from_site(cls, site: EnvoySite) -> Self:
        rating = SiteDERRating.from_site_der_rating(site.site_der_rating)
        setting = SiteDERSetting.from_site_der_setting(site.site_der_setting)
        availability = SiteDERAvailability.from_site_der_availability(site.site_der_availability)
        status = SiteDERStatus.from_site_der_status(site.site_der_status)

        # The DER has no row of its own anymore - its "changed time" is the most recent change across its sub-resources
        changed_times = [d.changed_time for d in (rating, setting, availability, status) if d is not None]
        return cls(
            site_id=site.site_id,
            created_time=site.created_time,
            changed_time=max(changed_times) if changed_times else site.changed_time,
            site_der_rating=rating,
            site_der_setting=setting,
            site_der_availability=availability,
            site_der_status=status,
        )


@dataclass(frozen=True)
class Site(JSONWizard):
    site_id: int
    nmi: str | None
    aggregator_id: int
    timezone_id: str
    created_time: datetime
    changed_time: datetime
    lfdi: str
    sfdi: int
    device_category: DeviceCategory
    registration_pin: int
    post_rate_seconds: int | None
    site_ders: list[SiteDER]

    @classmethod
    def from_site(cls, site: EnvoySite) -> Self:
        # The DER sub-resources now hang directly off the site
        der_sub_resources = (
            site.site_der_rating,
            site.site_der_setting,
            site.site_der_availability,
            site.site_der_status,
        )
        site_ders = [SiteDER.from_site(site)] if any(sub is not None for sub in der_sub_resources) else []

        return cls(
            site_id=site.site_id,
            nmi=site.nmi,
            aggregator_id=site.aggregator_id,
            timezone_id=site.timezone_id,
            created_time=site.created_time,
            changed_time=site.changed_time,
            lfdi=site.lfdi,
            sfdi=site.sfdi,
            device_category=site.device_category,
            registration_pin=site.registration_pin,
            post_rate_seconds=site.post_rate_seconds,
            site_ders=site_ders,
        )


@dataclass
class ReportingData:
    @staticmethod
    def v(version: int) -> "type[ReportingData_Base]":
        if version == 1:
            return ReportingData_v1  # type: ignore[return-value]
        raise ValueError(f"Unknown version of ReportingData ({version}).")

    @staticmethod
    def from_json(version: int, string: str, **kwargs: Any) -> Any:  # noqa: ANN401
        return ReportingData.v(version).from_json(string, **kwargs)


@dataclass(kw_only=True)
class ReportingData_Base(JSONWizard):  # noqa: N801
    version: int = field(init=False)

    def _classname_to_version(self) -> int:
        CLASS_NAME_PREFIX = "ReportingData_v"  # noqa: N806
        return int(self.__class__.__name__.split(CLASS_NAME_PREFIX)[1])

    def __post_init__(self) -> None:
        # Automatically determine the version from the classname, ReportingData_vXXX
        self.version = self._classname_to_version()


@dataclass(kw_only=True)
class ReportingData_v1(ReportingData_Base):  # noqa: N801
    """Holds all the data required to generate cactus run report.

    This class is serializable with a `to_json()` call. e.g.

    ```py
    json_str = reportingdata_instance.to_json()
    ```

    To deserialize, use the general method `ReportingData.from_json` e.g.

    ```py
    from cactus_runner.models import ReportingData
    version = 1
    reportingdata_v1_instance = ReportingData.from_json(version, json_str)
    ```

    Versioning - a version attribute (int) is automatically added to all subclasses
    of ReportingDataBase. The version is extracted directly from the classname.
    For example, ReportingData_v1 has version=1 and ReportingData_v27 has version=27

    ```py
    >>> reportingdata_v1_instance.version
    1
    ```
    """

    # The extensive use of type: ignore is required due to a suspected
    # bug in mypy where it incorrectly thinks the version attribute in
    # the parent class ReportingData_Base is being assigned a default value
    # when it is just being set to init=False. This conflicts with the
    # attributes below which don't set any defaults
    created_at: datetime
    runner_state: RunnerState
    check_results: dict[str, CheckResult]
    readings: list[PackedReadings]
    sites: list[Site]
    timeline: Timeline | None
    warnings: list[WarningEntry] = field(default_factory=list)
