import unittest.mock as mock

import pytest

from cactus_runner.app.database import begin_session, remove_database_connection
from cactus_runner.app.health import is_admin_api_healthy, is_db_healthy
from cactus_runner.plugin.backends.envoy import EnvoyAdminClient
from cactus_runner.plugin.backends.hookspec import DefaultEnvoyPlugin


@pytest.mark.anyio
async def test_is_db_healthy_no_db():
    remove_database_connection()
    mock_client = mock.Mock(spec=EnvoyAdminClient)
    mock_client.get_aggregators.return_value = True
    plugin = DefaultEnvoyPlugin(admin_client=mock_client)
    result = await plugin.is_healthy()
    assert result is False


@pytest.mark.anyio
async def test_default_plugin_is_healthy_with_full_stack(envoy_admin_client, pg_base_config):
    plugin = DefaultEnvoyPlugin(admin_client=envoy_admin_client)
    assert await plugin.is_healthy() is True


@pytest.mark.anyio
async def test_default_plugin_is_healthy_before_startup():
    """Without startup() there is no admin client - this should report unhealthy rather than raise"""
    assert await DefaultEnvoyPlugin().is_healthy() is False


@pytest.mark.anyio
async def test_is_db_healthy_with_empty_db(pg_empty_config):
    async with begin_session() as session:
        result = await is_db_healthy(session)
    assert result is True


@pytest.mark.anyio
async def test_is_db_healthy_with_full_db(pg_base_config):
    async with begin_session() as session:
        result = await is_db_healthy(session)
    assert result is True


@pytest.mark.anyio
async def test_is_admin_api_healthy_no_data(envoy_admin_client):
    """Test with the full stack"""
    result = await is_admin_api_healthy(envoy_admin_client)
    assert result is True


@pytest.mark.anyio
async def test_is_admin_api_healthy_with_data(envoy_admin_client, pg_base_config):
    """Test with the full stack and data in the DB"""
    result = await is_admin_api_healthy(envoy_admin_client)
    assert result is True


@pytest.mark.anyio
async def test_is_admin_api_healthy_on_fail():
    """Test that exceptions return False"""

    envoy_admin_client = mock.Mock(spec=EnvoyAdminClient)
    envoy_admin_client.get_aggregators.side_effect = Exception("mock exception")

    result = await is_admin_api_healthy(envoy_admin_client)
    assert result is False
