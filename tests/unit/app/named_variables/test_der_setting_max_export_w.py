import pytest
from assertical.fake.generator import generate_class_instance
from cactus_test_definitions.errors import UnresolvableVariableError
from envoy.server.model.site import Site, SiteDERSetting

from cactus_runner.app.database import begin_session
from cactus_runner.plugin.backends.envoy.resolver import EnvoyResolver


def _add_der_setting(session, **der_setting_kwargs) -> None:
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
        )
    )


@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_export_w_empty(pg_empty_config):
    """If there is nothing in the DB - fail in a predictable way"""
    async with begin_session() as session:
        with pytest.raises(UnresolvableVariableError, match="DERSetting"):
            resolver = EnvoyResolver(lambda: session)
            await resolver.resolve_named_variable_der_setting_max_export_w()


@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_export_w_uses_max_w(pg_base_config):
    """Always resolves to setMaxW - setMaxDischargeRateW is ignored"""
    async with begin_session() as session:
        _add_der_setting(
            session,
            max_discharge_rate_w_value=12345,
            max_discharge_rate_w_multiplier=-2,
            max_w_value=678,
            max_w_multiplier=1,
        )
        await session.commit()

    async with begin_session() as session:
        resolver = EnvoyResolver(lambda: session)
        result = await resolver.resolve_named_variable_der_setting_max_export_w()
        assert isinstance(result, float)
        assert result == 6780


@pytest.mark.asyncio
async def test_resolve_named_variable_der_setting_max_export_w_zero_max_w(pg_base_config):
    """A zero setMaxW is treated as missing"""
    async with begin_session() as session:
        _add_der_setting(session, max_discharge_rate_w_value=12345, max_w_value=0)
        await session.commit()

    async with begin_session() as session:
        resolver = EnvoyResolver(lambda: session)
        with pytest.raises(UnresolvableVariableError, match="setMaxW"):
            await resolver.resolve_named_variable_der_setting_max_export_w()
