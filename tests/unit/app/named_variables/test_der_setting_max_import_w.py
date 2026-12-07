import pytest
from assertical.fake.generator import generate_class_instance
from cactus_test_definitions.errors import UnresolvableVariableError
from envoy.server.model.site import Site, SiteDERRating, SiteDERSetting

from cactus_runner.app.database import begin_session
from cactus_runner.plugin.backends.envoy.resolver import EnvoyResolver


def _add_der_setting(session, der_rating_kwargs: dict | None, **der_setting_kwargs) -> None:
    session.add(
        generate_class_instance(
            Site,
            nmi_checksum=None,
            site_id=None,
            aggregator_id=1,
            site_der_setting=generate_class_instance(
                SiteDERSetting,
                site_der_setting_id=None,
                site_id=None,
                **der_setting_kwargs,
            ),
            site_der_rating=(
                generate_class_instance(
                    SiteDERRating,
                    site_der_rating_id=None,
                    site_id=None,
                    **der_rating_kwargs,
                )
                if der_rating_kwargs is not None
                else None
            ),
        )
    )


@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_import_w_empty(pg_empty_config):
    """If there is nothing in the DB - fail in a predictable way"""
    async with begin_session() as session:
        with pytest.raises(UnresolvableVariableError, match="DERSetting"):
            resolver = EnvoyResolver(lambda: session)
            await resolver.resolve_named_variable_der_setting_max_import_w()


@pytest.mark.parametrize(
    "der_setting_kwargs, der_rating_kwargs, expected",
    [
        # setMaxChargeRateW is preferred over everything
        (
            {"max_charge_rate_w_value": 12345, "max_charge_rate_w_multiplier": -2, "max_w_value": 999},
            {"max_charge_rate_w_value": 555, "max_charge_rate_w_multiplier": 0},
            123.45,
        ),
        # setMaxChargeRateW absent - use rtgMaxChargeRateW
        (
            {"max_charge_rate_w_value": None, "max_charge_rate_w_multiplier": None, "max_w_value": 999},
            {"max_charge_rate_w_value": 555, "max_charge_rate_w_multiplier": 1},
            5550,
        ),
        # setMaxChargeRateW zero - treated as absent
        (
            {"max_charge_rate_w_value": 0, "max_charge_rate_w_multiplier": 3, "max_w_value": 999},
            {"max_charge_rate_w_value": 555, "max_charge_rate_w_multiplier": 1},
            5550,
        ),
        # Both charge rates absent/zero - fall back to setMaxW
        (
            {"max_charge_rate_w_value": None, "max_w_value": 678, "max_w_multiplier": 1},
            {"max_charge_rate_w_value": 0, "max_charge_rate_w_multiplier": 1},
            6780,
        ),
        (
            {"max_charge_rate_w_value": None, "max_w_value": 678, "max_w_multiplier": 1},
            {"max_charge_rate_w_value": None, "max_charge_rate_w_multiplier": None},
            6780,
        ),
        # No DERCapability at all - fall back to setMaxW
        (
            {"max_charge_rate_w_value": 0, "max_w_value": 678, "max_w_multiplier": 1},
            None,
            6780,
        ),
    ],
)
@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_import_w(
    pg_base_config, der_setting_kwargs, der_rating_kwargs, expected
):
    async with begin_session() as session:
        _add_der_setting(session, der_rating_kwargs, **der_setting_kwargs)
        await session.commit()

    async with begin_session() as session:
        resolver = EnvoyResolver(lambda: session)
        result = await resolver.resolve_named_variable_der_setting_max_import_w()
        assert isinstance(result, float)
        assert result == expected


@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_import_w_all_zero(pg_base_config):
    """When every candidate value is zero - fail to resolve"""
    async with begin_session() as session:
        _add_der_setting(
            session,
            {"max_charge_rate_w_value": 0},
            max_charge_rate_w_value=0,
            max_w_value=0,
        )
        await session.commit()

    async with begin_session() as session:
        resolver = EnvoyResolver(lambda: session)
        with pytest.raises(UnresolvableVariableError, match="setMaxW"):
            await resolver.resolve_named_variable_der_setting_max_import_w()
