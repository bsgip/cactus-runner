from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from dataclass_wizard import JSONWizard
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
)

__all__ = [
    "DERSettingLimit",
    "SiteDERSetting",
    "SiteDERStatus",
    "SiteDERRating",
    "SiteDERStatusFinalReport",
    "SiteDERSettingFinalReport",
    "SiteDERRatingFinalReport",
    "SiteDERAvailabilityFinalReport",
    "SiteDERFinalReport",
]


class DERSettingLimit(NamedTuple):
    watts: Decimal
    source: str  # The DERSettings field the value came from, eg setMaxChargeRateW


def _to_watts(value: int | None, pow10_multiplier: int | None) -> Decimal | None:
    return None if value is None else Decimal(value).scaleb(pow10_multiplier or 0)


@dataclass(slots=True, frozen=True)
class SiteDERSetting:
    """Represents the current setting values associated with a SiteDER. The SiteDERRating represents
    the ratings/limits while the settings represent the currently enabled functionality"""

    grad_w: int
    modes_enabled: DERControlType | None
    doe_modes_enabled: DOESupportedMode | None
    max_w_value: int | None
    max_w_multiplier: int | None
    max_va_value: int | None
    max_va_multiplier: int | None
    max_var_value: int | None
    max_var_multiplier: int | None
    max_var_neg_value: int | None
    max_var_neg_multiplier: int | None
    max_charge_rate_w_value: int | None
    max_charge_rate_w_multiplier: int | None
    max_discharge_rate_w_value: int | None
    max_discharge_rate_w_multiplier: int | None
    max_wh_value: int | None
    max_wh_multiplier: int | None
    min_pf_over_excited_displacement: int | None
    min_pf_over_excited_multiplier: int | None
    min_pf_under_excited_displacement: int | None
    min_pf_under_excited_multiplier: int | None
    # Placeholders for the storage extension
    min_wh_value: int | None
    vpp_modes_enabled: int | None

    def set_max_w(self) -> Decimal | None:
        return _to_watts(self.max_w_value, self.max_w_multiplier)

    def max_import_w(self) -> DERSettingLimit | None:
        """The maxImportW named variable: setMaxChargeRateW, else setMaxW"""
        charge_rate_w = _to_watts(self.max_charge_rate_w_value, self.max_charge_rate_w_multiplier)
        if charge_rate_w is not None:
            return DERSettingLimit(charge_rate_w, "setMaxChargeRateW")
        set_max_w = self.set_max_w()
        return DERSettingLimit(set_max_w, "setMaxW") if set_max_w is not None else None

    def max_export_w(self) -> DERSettingLimit | None:
        """The maxExportW named variable: setMaxDischargeRateW, else setMaxW"""
        discharge_rate_w = _to_watts(self.max_discharge_rate_w_value, self.max_discharge_rate_w_multiplier)
        if discharge_rate_w is not None:
            return DERSettingLimit(discharge_rate_w, "setMaxDischargeRateW")
        set_max_w = self.set_max_w()
        return DERSettingLimit(set_max_w, "setMaxW") if set_max_w is not None else None


@dataclass(slots=True, frozen=True)
class SiteDERRating:
    """Represents the nameplate rating values associated with a SiteDER. These are not expected to change
    after initially being set (excepting erroneous assignments). Only a single SiteDERRating should be assigned
    to a SiteDER"""

    modes_supported: DERControlType | None
    doe_modes_supported: DOESupportedMode | None
    max_w_value: int | None
    max_w_multiplier: int | None
    max_va_value: int | None
    max_va_multiplier: int | None
    max_var_value: int | None
    max_var_multiplier: int | None
    max_var_neg_value: int | None
    max_var_neg_multiplier: int | None
    max_charge_rate_w_value: int | None
    max_charge_rate_w_multiplier: int | None
    max_discharge_rate_w_value: int | None
    max_discharge_rate_w_multiplier: int | None
    max_wh_value: int | None
    max_wh_multiplier: int | None
    min_pf_over_excited_displacement: int | None
    min_pf_over_excited_multiplier: int | None
    min_pf_under_excited_displacement: int | None
    min_pf_under_excited_multiplier: int | None
    # Placeholders for the storage extension
    vpp_modes_supported: int | None


@dataclass(slots=True, frozen=True)
class SiteDERStatus:
    """Represents the current status values associated with a SiteDER. Typically used for communicating
    the current snapshot of DER status"""

    # These values correspond to a flattened version of sep2 DERStatus
    alarm_status: AlarmStatusType | None
    generator_connect_status: ConnectStatusType | None
    operational_mode_status: OperationalModeStatusType | None


@dataclass(frozen=True, slots=True)
class SiteDERRatingFinalReport(JSONWizard):
    """A special case SiteDERRating used only for the final reporting purposes.

    It isn't necessary to be used by tests so this has been separated for plugin development
    convenience.
    """

    # TODO: All ids here are currently integer type, to enable backward compatiblity for reporting.
    # To fit in with different backends the ids should become string.
    site_der_rating_id: int
    site_id: int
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
    vpp_modes_supported: int | None = None


@dataclass(frozen=True, slots=True)
class SiteDERSettingFinalReport(JSONWizard):
    """A special case SiteDERSetting used only for the final reporting purposes.

    It isn't necessary to be used by tests so this has been separated for plugin development
    convenience.
    """

    # TODO: All ids here are currently integer type, to enable backward compatiblity for reporting.
    # To fit in with different backends the ids should become string.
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
    vpp_modes_enabled: int | None = None
    min_wh_value: int | None = None
    min_wh_multiplier: int | None = None


@dataclass(frozen=True, slots=True)
class SiteDERAvailabilityFinalReport(JSONWizard):
    """A special case SiteDERAvailability used only for the final reporting purposes.

    It isn't necessary to be used by tests so this has been separated for plugin development
    convenience.
    """

    # TODO: All ids here are currently integer type, to enable backward compatiblity for reporting.
    # To fit in with different backends the ids should become string.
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


@dataclass(frozen=True, slots=True)
class SiteDERStatusFinalReport(JSONWizard):
    """A special case SiteDERStatus used only for the final reporting purposes.

    It isn't necessary to be used by tests so this has been separated for plugin development
    convenience.
    """

    # TODO: All ids here are currently integer type, to enable backward compatiblity for reporting.
    # To fit in with different backends the ids should become string.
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


@dataclass(slots=True, frozen=True)
class SiteDERFinalReport(JSONWizard):
    """A special case SiteDER used only for the final reporting purposes.

    It isn't necessary to be used by tests so this has been separated for plugin development
    convenience.
    """

    # TODO: All ids here are currently integer type, to enable backward compatiblity for reporting.
    # To fit in with different backends the ids should become string.
    site_id: int
    created_time: datetime
    changed_time: datetime
    site_der_rating: SiteDERRatingFinalReport | None
    site_der_setting: SiteDERSettingFinalReport | None
    site_der_availability: SiteDERAvailabilityFinalReport | None
    site_der_status: SiteDERStatusFinalReport | None
