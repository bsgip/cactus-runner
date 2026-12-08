import logging
import statistics
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta

from cactus_schema.runner import WarningEntry
from envoy.server.model.archive.site import ArchiveSiteDERSetting
from envoy.server.model.archive.site_reading import ArchiveSiteReading, ArchiveSiteReadingType
from envoy.server.model.site import SiteDERRating, SiteDERSetting
from envoy.server.model.site_reading import SiteReading, SiteReadingType
from envoy_schema.server.schema.sep2.types import DataQualifierType, PhaseCode, RoleFlagsType, UomType
from sqlalchemy import and_, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from cactus_runner.app.envoy_common import get_site_readings
from cactus_runner.models import ActiveTestProcedure

logger = logging.getLogger(__name__)


PostTestAnalyser = Callable[[AsyncSession], Awaitable[WarningEntry | None]]

# Site readings include uncontrolled generation/load that isn't bound by setMaxW - this buffer allows for that
ACTIVE_POWER_MAX_W_BUFFER = 1.25

# Site readings include uncontrolled load (e.g. motors) that isn't bound by setMaxVar - this buffer allows for that
REACTIVE_POWER_MAX_VAR_BUFFER = 1.25

# Operational frequency tolerance band for the Australian mainland (AEMC Frequency Operating Standard). Readings outside
# this band are rare in practice and more likely indicate a client reporting error (e.g. wrong multiplier/units)
FREQUENCY_MIN_HZ = 49.0
FREQUENCY_MAX_HZ = 51.0

# Deliberately loose - a few dropped intervals are ok, only warn when a reading type is missing a lot of them
MISSING_INTERVALS_MIN_FRACTION = 0.25  # More than this fraction of the span must be missing...
MISSING_INTERVALS_MIN_COUNT = 5  # ...AND at least this many intervals (so one gap in a short test doesn't warn)

# Allow for a test finishing while the client is part way through posting the latest reading for each phase
VOLTAGE_PHASE_COUNT_TOLERANCE = 1


def append_warnings(warnings: Iterable[WarningEntry], active_test_procedure: ActiveTestProcedure) -> None:
    for warning in warnings:
        if active_test_procedure.warnings.get(warning.type) is None:
            active_test_procedure.warnings[warning.type] = warning


# DERSettings fields checked for variation, mapped to their sep2 name for use in the warning message
_DER_SETTINGS_VARIED_FIELDS = {
    "setMaxW": (SiteDERSetting.max_w_value, ArchiveSiteDERSetting.max_w_value),
    "setMaxChargeRateW": (SiteDERSetting.max_charge_rate_w_value, ArchiveSiteDERSetting.max_charge_rate_w_value),
    "setMaxDischargeRateW": (
        SiteDERSetting.max_discharge_rate_w_value,
        ArchiveSiteDERSetting.max_discharge_rate_w_value,
    ),
}


async def _analyse_der_settings_varied(session: AsyncSession) -> WarningEntry | None:
    """Flags if setMaxW/setMaxChargeRateW/setMaxDischargeRateW (DERSettings) changed at least once during the
    test - any archived DER setting with a different value than the current value for the same site means it
    changed. The warning message names exactly which field(s) varied."""
    labels = list(_DER_SETTINGS_VARIED_FIELDS.keys())
    row = (
        await session.execute(
            select(
                *(
                    func.bool_or(current_column != archived_column)
                    for current_column, archived_column in _DER_SETTINGS_VARIED_FIELDS.values()
                )
            )
            .select_from(ArchiveSiteDERSetting)
            .join(
                SiteDERSetting,
                SiteDERSetting.site_id == ArchiveSiteDERSetting.site_id,  # Same DER (one per site)
            )
        )
    ).one()
    varied_fields = [label for label, is_varied in zip(labels, row, strict=True) if is_varied]

    if varied_fields:
        return WarningEntry(
            type="der-settings.set-max-w-varied",
            description="setMaxW changed during the test",
            message=(
                f"The DER's {', '.join(varied_fields)} (DERSettings) value changed at least once during the test. "
                "Altering these values is not standard practise. Site controls in tests use these values to create "
                "control limits, altering them may cause you to fail CACTUS tests."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_reading_type_varied(session: AsyncSession) -> WarningEntry | None:
    """Flags if a MirrorUsagePoint's ReadingType changed during the test."""
    pairs = (
        await session.execute(
            select(SiteReadingType, ArchiveSiteReadingType).join(
                ArchiveSiteReadingType,
                ArchiveSiteReadingType.site_reading_type_id == SiteReadingType.site_reading_type_id,
            )
        )
    ).all()

    field_names = [c.key for c in inspect(SiteReadingType).mapper.column_attrs]
    varied_fields = {
        field
        for current, archived in pairs
        for field in field_names
        if getattr(current, field) != getattr(archived, field)
    }

    if varied_fields:
        return WarningEntry(
            type="reading-type.varied",
            description="A reading type changed during the test",
            message=(
                f"The {', '.join(sorted(varied_fields))} field(s) of a MirrorUsagePoint's ReadingType changed at "
                "least once during the test. This updates the reading type for all associated readings, including "
                "historical ones already submitted. Please ensure you do not update reading types unless your "
                "previous readings were submitted incorrectly."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_active_power_exceeds_max_w(session: AsyncSession) -> WarningEntry | None:
    """Flags if any active power (Watts) readings received during the test exceed the DER's setMaxW limit (with a
    buffer for uncontrolled generation/load at the site)."""
    der_settings_response = await session.execute(select(SiteDERSetting))
    max_w_by_site_id = {
        site_der_setting.site_id: site_der_setting.max_w_value * 10**site_der_setting.max_w_multiplier
        for site_der_setting in der_settings_response.scalars().all()
    }

    response = await session.execute(select(SiteReadingType).where(SiteReadingType.uom == UomType.REAL_POWER_WATT))
    site_reading_types = response.scalars().all()

    out_of_range_count = 0
    for srt in site_reading_types:
        max_w = max_w_by_site_id.get(srt.site_id)
        if max_w is None:
            continue

        limit_w = ACTIVE_POWER_MAX_W_BUFFER * max_w
        readings = await get_site_readings(session, srt)
        for reading in readings:
            active_power = reading.value * 10**srt.power_of_ten_multiplier
            if active_power < -limit_w or active_power > limit_w:
                out_of_range_count += 1

    if out_of_range_count > 0:
        return WarningEntry(
            type="readings.active-power-exceeds-set-max-w",
            description="Active power readings received exceed setMaxW",
            message=(
                f"{out_of_range_count} active power readings received exceed {ACTIVE_POWER_MAX_W_BUFFER}x the DER's "
                "setMaxW limit (in the positive/export or negative/import direction). Uncontrolled "
                "generation or load at the site may cause site readings to exceed setMaxW, which is acceptable - "
                "otherwise, active power should never exceed setMaxW."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_voltage_out_of_range(session: AsyncSession) -> WarningEntry | None:
    """Flags if any voltage readings received during the test fall outside the compliant range of
    207V to 253V (230V nominal +/- 10%). Applies per SiteReadingType, so multi-phase sites have each
    phase's readings checked independently against this same band."""
    response = await session.execute(select(SiteReadingType).where(SiteReadingType.uom == UomType.VOLTAGE))
    site_reading_types = response.scalars().all()

    out_of_range_count = 0
    for srt in site_reading_types:
        readings = await get_site_readings(session, srt)
        for reading in readings:
            voltage = reading.value * 10**srt.power_of_ten_multiplier
            if voltage < 207 or voltage > 253:
                out_of_range_count += 1

    if out_of_range_count > 0:
        return WarningEntry(
            type="readings.voltage-out-of-range",
            description="Voltage readings received fall outside the compliant range",
            message=(
                f"{out_of_range_count} voltage readings received fall outside the compliant 207V to 253V range. "
                "Please ensure that your client is accurately reporting voltage and that there is a good reason "
                "for this."
            ),
            timestamp=datetime.now(UTC),
        )


def _pow10(value: int | None, multiplier: int | None) -> float | None:
    """Scales a sep2 value/multiplier pair. None if the value isn't set (a missing multiplier is treated as 0)"""
    if value is None:
        return None
    return value * 10 ** (multiplier or 0)


def _first_set_value(field: str, *sources: SiteDERSetting | SiteDERRating | None) -> float | None:
    """Returns the scaled {field}_value/{field}_multiplier from the first source that has it set, otherwise None"""
    for source in sources:
        if source is not None:
            value = _pow10(getattr(source, f"{field}_value"), getattr(source, f"{field}_multiplier"))
            if value is not None:
                return value
    return None


async def _analyse_reactive_power_exceeds_max_var(session: AsyncSession) -> WarningEntry | None:
    """Flags if any reactive power (var) readings received during the test exceed the DER's reactive power limits
    (with a buffer for uncontrolled load at the site).

    Limits come from DERSettings (setMaxVar / setMaxVarNeg) and fall back to DERCapability (rtgMaxVar / rtgMaxVarNeg)
    where a setting isn't set. The positive (injection) limit is setMaxVar and the negative (absorption) limit is
    setMaxVarNeg, which defaults to the positive limit (as per sep2) if unset. setMaxVarNeg is treated as a magnitude
    so either sign convention is accepted. Sites with no reactive power limits set at all are skipped."""
    settings_by_site_id = {s.site_id: s for s in (await session.execute(select(SiteDERSetting))).scalars().all()}
    ratings_by_site_id = {r.site_id: r for r in (await session.execute(select(SiteDERRating))).scalars().all()}

    limits_by_site_id: dict[int, tuple[float | None, float | None]] = {}
    for site_id in settings_by_site_id.keys() | ratings_by_site_id.keys():
        setting = settings_by_site_id.get(site_id)
        rating = ratings_by_site_id.get(site_id)
        max_var = _first_set_value("max_var", setting, rating)
        max_var_neg = _first_set_value("max_var_neg", setting, rating)
        if max_var_neg is None:
            max_var_neg = max_var
        if max_var is None and max_var_neg is None:
            continue
        limits_by_site_id[site_id] = (
            None if max_var is None else abs(max_var),
            None if max_var_neg is None else abs(max_var_neg),
        )

    if not limits_by_site_id:
        return None

    response = await session.execute(
        select(SiteReadingType).where(
            SiteReadingType.uom == UomType.REACTIVE_POWER_VAR,
            SiteReadingType.site_id.in_(limits_by_site_id.keys()),
        )
    )
    site_reading_types = response.scalars().all()

    out_of_range_count = 0
    for srt in site_reading_types:
        max_var, max_var_neg = limits_by_site_id[srt.site_id]
        readings = await get_site_readings(session, srt)
        for reading in readings:
            reactive_power = reading.value * 10**srt.power_of_ten_multiplier
            if max_var is not None and reactive_power > REACTIVE_POWER_MAX_VAR_BUFFER * max_var:
                out_of_range_count += 1
            elif max_var_neg is not None and reactive_power < -REACTIVE_POWER_MAX_VAR_BUFFER * max_var_neg:
                out_of_range_count += 1

    if out_of_range_count > 0:
        return WarningEntry(
            type="readings.reactive-power-exceeds-max-var",
            description="Reactive power readings received exceed the DER's reactive power limits",
            message=(
                f"{out_of_range_count} reactive power readings received exceed {REACTIVE_POWER_MAX_VAR_BUFFER}x the "
                "DER's reactive power limits - setMaxVar (positive) / setMaxVarNeg (negative) from DERSettings, or "
                "rtgMaxVar / rtgMaxVarNeg from DERCapability where those settings aren't set. Uncontrolled load at "
                "the site may cause site readings to exceed these limits, which is acceptable - otherwise, please "
                "ensure that your client is accurately reporting reactive power and its DER limits."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_frequency_out_of_range(session: AsyncSession) -> WarningEntry | None:
    """Flags if any frequency readings received during the test fall outside the Australian operational frequency
    tolerance band of FREQUENCY_MIN_HZ to FREQUENCY_MAX_HZ (50Hz nominal)."""
    response = await session.execute(select(SiteReadingType).where(SiteReadingType.uom == UomType.FREQUENCY_HZ))
    site_reading_types = response.scalars().all()

    out_of_range_count = 0
    for srt in site_reading_types:
        readings = await get_site_readings(session, srt)
        for reading in readings:
            frequency = reading.value * 10**srt.power_of_ten_multiplier
            if frequency < FREQUENCY_MIN_HZ or frequency > FREQUENCY_MAX_HZ:
                out_of_range_count += 1

    if out_of_range_count > 0:
        return WarningEntry(
            type="readings.frequency-out-of-range",
            description="Frequency readings received fall outside the nominal Australian range",
            message=(
                f"{out_of_range_count} frequency readings received fall outside the nominal Australian "
                f"{FREQUENCY_MIN_HZ:g}Hz to {FREQUENCY_MAX_HZ:g}Hz range (50Hz nominal). Please ensure that your "
                "client is accurately reporting frequency (including the power of ten multiplier) and that there is "
                "a good reason for this."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_missing_intervals(session: AsyncSession) -> WarningEntry | None:
    """Flags reading types with large gaps between their first and last reading.

    For each reading type, the span runs from the start of the earliest reading to the end of the latest one, and
    "covered" is the union of all reading intervals within it. Summing actual reading intervals (rather than dividing
    the span by one post rate) means a post rate change mid-test doesn't create false gaps. Gaps before the first or
    after the last reading are not counted. Zero duration (instantaneous) readings have no interval to cover, so are
    ignored.

    Only live readings at finalisation are considered, so readings backfilled after a disconnect fill their gap."""
    site_reading_types = (await session.execute(select(SiteReadingType))).scalars().all()

    gap_descriptions: list[str] = []
    for srt in site_reading_types:
        readings = sorted(
            (r for r in await get_site_readings(session, srt) if r.time_period_seconds > 0),
            key=lambda r: r.time_period_start,
        )
        if not readings:
            continue

        span_start = readings[0].time_period_start
        covered = timedelta(0)
        covered_until = span_start
        for reading in readings:
            reading_end = reading.time_period_start + timedelta(seconds=reading.time_period_seconds)
            if reading_end > covered_until:
                covered += reading_end - max(reading.time_period_start, covered_until)
                covered_until = reading_end

        span = covered_until - span_start
        missing = span - covered
        interval = timedelta(seconds=statistics.median(r.time_period_seconds for r in readings))
        missing_intervals = round(missing / interval)
        expected_intervals = round(span / interval)

        if missing_intervals >= MISSING_INTERVALS_MIN_COUNT and missing / span > MISSING_INTERVALS_MIN_FRACTION:
            gap_descriptions.append(
                f"- ReadingType for MirrorUsagePoint mRID {srt.mrid}: about {missing_intervals} of "
                f"{expected_intervals} {int(interval.total_seconds())}s intervals missing ({missing / span:.0%}) "
                f"between {span_start.isoformat()} and {covered_until.isoformat()}"
            )

    if gap_descriptions:
        return WarningEntry(
            type="readings.missing-intervals",
            description="Readings have large gaps",
            message=(
                f"Readings for {len(gap_descriptions)} reading type(s) have large gaps between the first and last "
                "reading received. Readings received at any point before the test ends are counted, so backfilling "
                "readings missed during a disconnect is fine - these intervals were never received at all.\n"
                + "\n".join(gap_descriptions)
                + "\nMissing readings may cause checks that rely on readings during a control's active period to fail."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_duplicate_readings(session: AsyncSession) -> WarningEntry | None:
    """Envoy keeps one reading per (reading type, start time). Re-posts replace and archive the previous version.
    Only archived versions that still have a matching live reading count (readings archived because their MUP/EndDevice
    was deleted are ignored). An interval posted 3 times counts once."""
    duplicated_intervals = (
        await session.execute(
            select(ArchiveSiteReading.site_reading_type_id, ArchiveSiteReading.time_period_start)
            .join(
                SiteReading,
                and_(
                    SiteReading.site_reading_type_id == ArchiveSiteReading.site_reading_type_id,
                    SiteReading.time_period_start == ArchiveSiteReading.time_period_start,
                ),
            )
            .distinct()
        )
    ).all()

    if duplicated_intervals:
        return WarningEntry(
            type="readings.duplicate-intervals",
            description="Readings were posted more than once for the same interval",
            message=(
                f"{len(duplicated_intervals)} reading intervals were posted more than once (same reading type and "
                "start time). Only the most recent post is kept. Each interval should normally be posted once."
            ),
            timestamp=datetime.now(UTC),
        )


async def _analyse_voltage_phase_count_mismatch(session: AsyncSession) -> WarningEntry | None:
    """Flags if the number of voltage readings differs across phase codes by more than VOLTAGE_PHASE_COUNT_TOLERANCE.

    Phases are only compared with other phases of the same site, roleFlags (i.e. site vs DER), dataQualifier and kind.
    A phase that was registered but never received any readings has a count of 0. Reading types sharing the same phase
    have their counts summed."""
    rows = (
        await session.execute(
            select(
                SiteReadingType.site_id,
                SiteReadingType.role_flags,
                SiteReadingType.data_qualifier,
                SiteReadingType.kind,
                SiteReadingType.phase,
                func.count(SiteReading.site_reading_id),
            )
            .outerjoin(SiteReading, SiteReading.site_reading_type_id == SiteReadingType.site_reading_type_id)
            .where(SiteReadingType.uom == UomType.VOLTAGE)
            .group_by(
                SiteReadingType.site_id,
                SiteReadingType.role_flags,
                SiteReadingType.data_qualifier,
                SiteReadingType.kind,
                SiteReadingType.phase,
            )
            .order_by(
                SiteReadingType.site_id,
                SiteReadingType.role_flags,
                SiteReadingType.data_qualifier,
                SiteReadingType.kind,
                SiteReadingType.phase,
            )
        )
    ).all()

    counts_by_group: dict[tuple[int, int, int, int], dict[int, int]] = defaultdict(dict)
    for site_id, role_flags, data_qualifier, kind, phase, count in rows:
        counts_by_group[(site_id, role_flags, data_qualifier, kind)][phase] = count

    mismatch_descriptions: list[str] = []
    for (_, role_flags, data_qualifier, _), phase_counts in counts_by_group.items():
        if max(phase_counts.values()) - min(phase_counts.values()) > VOLTAGE_PHASE_COUNT_TOLERANCE:
            counts = ", ".join(f"{PhaseCode(p).name} ({p}): {count}" for p, count in phase_counts.items())
            mismatch_descriptions.append(
                f"- roleFlags 0x{RoleFlagsType(role_flags):02X}, "
                f"dataQualifier {DataQualifierType(data_qualifier).name}: {counts}"
            )

    if mismatch_descriptions:
        return WarningEntry(
            type="readings.voltage-phase-count-mismatch",
            description="Number of voltage readings differs across phases",
            message=(
                "The number of voltage readings received is not the same for every phase code. Each phase should "
                "receive a reading for every interval (a difference of "
                f"{VOLTAGE_PHASE_COUNT_TOLERANCE} reading is ok).\n" + "\n".join(mismatch_descriptions)
            ),
            timestamp=datetime.now(UTC),
        )


POST_TEST_ANALYSERS: list[PostTestAnalyser] = [
    _analyse_der_settings_varied,
    _analyse_reading_type_varied,
    _analyse_active_power_exceeds_max_w,
    _analyse_reactive_power_exceeds_max_var,
    _analyse_voltage_out_of_range,
    _analyse_frequency_out_of_range,
    _analyse_voltage_phase_count_mismatch,
    _analyse_missing_intervals,
    _analyse_duplicate_readings,
]


async def run_post_test_analysers(session: AsyncSession) -> list[WarningEntry]:
    """Runs every registered post-test analyser once, for use at test finalisation. Each analyser calls warn() to
    record any warnings it finds. Exceptions are caught and logged per-analyser so one failing analyser can't
    prevent the others (or the rest of finalisation) from running."""
    warnings: list[WarningEntry] = []
    for analyser in POST_TEST_ANALYSERS:
        try:
            result = await analyser(session)
            if result is not None:
                warnings.append(result)
        except Exception as exc:
            logger.error(f"Error running post test analyser {analyser}", exc_info=exc)
    return warnings
