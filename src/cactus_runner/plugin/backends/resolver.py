import datetime as dt
import logging
from typing import Protocol, runtime_checkable

from cactus_runner.plugin.backends.uri import ParsedUri

logger = logging.getLogger(__name__)


AEST = dt.timezone(dt.timedelta(hours=10))  # Australian Eastern Standard Time (or NEM time)


def resolve_named_variable_now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


def resolve_named_variable_now_hour() -> dt.datetime:
    return dt.datetime.now(tz=AEST).replace(minute=0, second=0, microsecond=0)


def resolve_named_variable_now_day() -> dt.datetime:
    return dt.datetime.now(tz=AEST).replace(hour=0, minute=0, second=0, microsecond=0)


@runtime_checkable
class ExpressionResolver(Protocol):
    """Separate Protocol to a RunnerBackend.

    It contains all method definitions for evaluating expressions for a test definition that use a
    '$somevar' syntax in value fields.
    """

    # ---------------------------------------------------------------
    # DER Settings
    # ---------------------------------------------------------------

    async def resolve_named_variable_der_setting_max_w(self) -> float:
        """Resolve the $setMaxW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_va(self) -> float:
        """Resolve the $setMaxVA in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_var(self) -> float:
        """Resolve the $setMaxVar in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_var_neg(self) -> float:
        """Resolve the $setMaxVarNeg in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_charge_rate_w(self) -> float:
        """Resolve the $setMaxChargeRateW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_discharge_rate_w(self) -> float:
        """Resolve the $setMaxDischargeRateW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_import_w(self) -> float:
        """Resolve the $setMaxImportW in a test definition.
        Directional import limit: DERSetting.setMaxChargeRateW if set, otherwise DERCapability.rtgMaxChargeRateW if set,
        otherwise DERSetting.setMaxW. A zero value is treated as not set.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_export_w(self) -> float:
        """Resolve the $setMaxExportW in a test definition.
        Directional export limit: DERSetting.setMaxW. A zero value is treated as not set.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_min_pf_over_excited(self) -> float:
        """Resolve the $setMinPFOverExcited in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_min_pf_under_excited(self) -> float:
        """Resolve the $setMinPFUnderExcited in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_max_wh(self) -> float:
        """Resolve the $setMaxWh in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_setting_min_wh(self) -> float:
        """Resolve the $setMinWh in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    # ---------------------------------------------------------------
    # DER Capability
    # ---------------------------------------------------------------

    async def resolve_named_variable_der_rating_max_w(self) -> float:
        """Resolve the $rtgMaxW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_va(self) -> float:
        """Resolve the $rtgMaxVA in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_var(self) -> float:
        """Resolve the $rtgMaxVar in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_var_neg(self) -> float:
        """Resolve the $rtgMaxVarNeg in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_charge_rate_w(self) -> float:
        """Resolve the $rtgChargeRateW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_discharge_rate_w(self) -> float:
        """Resolve the $rtgMaxDischargeRateW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_min_pf_over_excited(self) -> float:
        """Resolve the $rtgMinPFOverExcited in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_min_pf_under_excited(self) -> float:
        """Resolve the $rtgMinPFUnderExcited in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_der_rating_max_wh(self) -> float:
        """Resolve the $rtgMaxWh in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    async def resolve_named_variable_neg_der_rating_max_charge_rate_w(self) -> float:
        """Resolve the $negRtgMaxChargeRateW in a test definition.

        Raises:
            raise UnresolvableVariableError when unable to resolve
        """
        ...

    # ---------------------------------------------------------------
    # URI Resolution
    # ---------------------------------------------------------------

    async def resolve_uri(self, uri: ParsedUri) -> str:
        """Resolve a CACTUS test-definition URI into a backend-specific URI.

        Test procedures are currently written against Envoy-style SEP2
        endpoints. Alternate backend implementations may expose equivalent
        resources using different URI structures.

        Implementations should use the structured ParsedUri representation
        rather than reparsing the original URI string.

        Examples:
            CACTUS URI:

                /edev/1/der/1/ders

            may resolve to:

                /devices/site-123/status

            or:

                /api/v1/devices/f7ae/status

        Args:
            uri: Parsed representation of the endpoint from the test
                definition.

        Returns:
            The backend-specific URI that should be used when performing
            endpoint comparisons.

        Raises:
            UnresolvableVariableError:
                If the URI cannot be mapped by this backend.
        """
        ...
