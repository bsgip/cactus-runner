import logging
import os

import apluggy

from cactus_runner.app import env
from cactus_runner.app.database import begin_session, initialise_database_connection
from cactus_runner.app.health import is_admin_api_healthy, is_db_healthy
from cactus_runner.app.precondition import register_aggregator, reset_db, reset_playlist_db
from cactus_runner.plugin.backends.common import RunnerBackend
from cactus_runner.plugin.backends.envoy import EnvoyAdminClient, EnvoyBackend
from cactus_runner.plugin.backends.envoy.admin_client import EnvoyAdminClientAuthParams
from cactus_runner.plugin.backends.models import RunnerBackendTestContext

logger = logging.getLogger(__name__)

project_name = "cactus_runner.backend"
hookspec = apluggy.HookspecMarker(project_name)
hookimpl = apluggy.HookimplMarker(project_name)


def create_plugin_manager() -> apluggy.PluginManager:
    """Creates the backend plugin manager.

    Any installed plugins advertising a "cactus_runner.backend" entry point are loaded. If none are found, the built-in
    DefaultEnvoyPlugin is registered instead (so its envoy specific configuration is only required when it's used)."""
    pm = apluggy.PluginManager(project_name)
    pm.add_hookspecs(BackendSpec)

    pm.load_setuptools_entrypoints(project_name)
    if not pm.get_plugins():
        # Built-in default backend
        pm.register(DefaultEnvoyPlugin())

    return pm


class BackendSpec:
    @hookspec
    async def create_backend(self, context: RunnerBackendTestContext) -> RunnerBackend:  # type: ignore
        """Called via handlers to create a backend scoped to the currently active test procedure.

        This is ONLY ever called while a test procedure is active, so context will always be supplied. Operations
        that occur outside of an active test (eg. resets, health checks) are separate hooks on this spec.

        Args:
            context: Full execution context for this test run (eg. test definition, client lfdi etc.)
        """
        ...

    @hookspec
    async def reset_state(self) -> None:
        """Perform a drastic reset of all backend state. Called during test initialisation BEFORE any test
        procedure is active (and before the aggregator is registered or preconditions are applied).

        An example of this would be to remove all DB entries made for an aggregator and attached resources.
        In the example of default envoy, it is a DB reset.
        """
        ...

    @hookspec
    async def reset_playlist_state(self) -> None:
        """Perform a lighter reset of state between tests in a playlist. Called after the previous test procedure
        has been finalised and BEFORE the next test procedure is active.

        Expectation is that this reset is not as drastic as reset_state. Reusable resources between subsequent tests
        (eg. the registered aggregator / certificates) should be retained.
        """
        ...

    @hookspec
    async def register_aggregator(self, lfdi: str | None, subscription_domain: str | None) -> str:  # type: ignore
        """Registers an aggregator within the backend. Called during test initialisation (after reset_state) and
        BEFORE any test procedure is active - the returned aggregator ID forms part of the subsequent
        RunnerBackendTestContext (client_aggregator_id).

        Args:
            lfdi: Corresponding to the certificate that the aggregator client will be using (None for device certs).
            subscription_domain: Used to provide clear ownership of a domain by a designated
                aggregator client for later verification against subscription notificationURIs.

        Returns:
            The aggregator ID that should be used for registering devices.
        """
        ...

    @hookspec
    async def is_healthy(self) -> bool:  # type: ignore
        """Called whenever a health check is performed (independent of any active test procedure).

        It is advisable to return False whenever a backing service is found to be unresponsive.
        """
        ...

    @hookspec
    async def startup(self) -> None:
        """Run any startup checks necessary before the application should start.

        e.g. DB connection exists. Raise errors on issue to stop application from starting
        """
        ...

    @hookspec
    async def shutdown(self) -> None:
        """Called as part of the final cleanup handler."""
        ...


def _require_env(name: str, value: str | None) -> str:
    if not value:
        raise Exception(f"{name} environment variable is not specified (required by DefaultEnvoyPlugin)")
    return value


class DefaultEnvoyPlugin:
    """The default plugin implementation for the project.

    All envoy specific configuration (DATABASE_URL, ENVOY_ADMIN_*) is only read/validated during startup() so that
    simply importing/constructing this plugin doesn't require it."""

    def __init__(self, admin_client: EnvoyAdminClient | None = None) -> None:
        self._admin_client = admin_client

    def _require_admin_client(self, caller: str) -> EnvoyAdminClient:
        if self._admin_client is None:
            raise RuntimeError(f"DefaultEnvoyPlugin.startup() must be called before {caller}()")
        return self._admin_client

    @hookimpl(trylast=True)
    async def create_backend(self, context: RunnerBackendTestContext) -> RunnerBackend:
        """Simply returns a created EnvoyBackend instance."""
        admin_client = self._require_admin_client("create_backend")
        return EnvoyBackend(session_factory=begin_session, admin_client=admin_client, test_context=context)

    @hookimpl(trylast=True)
    async def reset_state(self) -> None:
        """Performs a full db reset."""
        logger.debug("Resetting envoy database")
        await reset_db()

    @hookimpl(trylast=True)
    async def reset_playlist_state(self) -> None:
        """Wrapper for reset_playlist_db."""
        await reset_playlist_db(self._require_admin_client("reset_playlist_state"))

    @hookimpl(trylast=True)
    async def register_aggregator(self, lfdi: str | None, subscription_domain: str | None) -> str:
        """Registers the aggregator directly in the envoy DB."""
        return await register_aggregator(lfdi, subscription_domain)

    @hookimpl(trylast=True)
    async def is_healthy(self) -> bool:
        """Wrapping the db and client health checks."""
        try:
            admin_client = self._require_admin_client("is_healthy")
            async with begin_session() as session:
                db_healthy = await is_db_healthy(session)

            client_healthy = await is_admin_api_healthy(admin_client)
            return db_healthy and client_healthy
        except Exception as exc:
            logger.error("Backend healthcheck failed.", exc_info=exc)
            return False

    @hookimpl(trylast=True)
    async def startup(self) -> None:
        # Validate all config before allocating any resources
        postgres_dsn = _require_env("DATABASE_URL", os.getenv("DATABASE_URL"))
        if self._admin_client is None:
            username = _require_env("ENVOY_ADMIN_BASICAUTH_USERNAME", env.ENVOY_ADMIN_BASICAUTH_USERNAME)
            password = _require_env("ENVOY_ADMIN_BASICAUTH_PASSWORD", env.ENVOY_ADMIN_BASICAUTH_PASSWORD)

        # Ensure the DB connection is up and running before starting the app.
        initialise_database_connection(postgres_dsn)

        if self._admin_client is None:
            self._admin_client = EnvoyAdminClient(
                base_url=env.ENVOY_ADMIN_URL,
                auth_params=EnvoyAdminClientAuthParams(username=username, password=password),
            )

    @hookimpl(trylast=True)
    async def shutdown(self) -> None:
        """Closes the admin client session."""
        if self._admin_client is not None:
            await self._admin_client.close_session()


class BackendProvider:
    def __init__(self, plugin_manager: apluggy.PluginManager) -> None:
        self._plugin_manager = plugin_manager

    async def create_backend(self, context: RunnerBackendTestContext) -> RunnerBackend:
        """Creates a backend scoped to the supplied (active) test procedure context."""
        backends: list[RunnerBackend] | None = await self._plugin_manager.ahook.create_backend(context=context)

        if not backends:
            raise RuntimeError("No backend plugin available")

        return backends[0]

    async def reset_state(self) -> None:
        """Performs a full reset of all registered plugins' backend state (no active test procedure)."""
        await self._plugin_manager.ahook.reset_state()

    async def reset_playlist_state(self) -> None:
        """Performs a playlist (between tests) reset on all registered plugins (no active test procedure)."""
        await self._plugin_manager.ahook.reset_playlist_state()

    async def register_aggregator(self, lfdi: str | None, subscription_domain: str | None) -> str:
        """Registers the aggregator via the plugin(s), returning the aggregator ID from the first (selected) plugin
        (consistent with create_backend selection)."""
        aggregator_ids: list[str] | None = await self._plugin_manager.ahook.register_aggregator(
            lfdi=lfdi, subscription_domain=subscription_domain
        )
        if not aggregator_ids:
            raise RuntimeError("No backend plugin available")
        return aggregator_ids[0]

    async def is_healthy(self) -> bool:
        """Returns True only if every registered plugin reports as healthy."""
        results: list[bool] = await self._plugin_manager.ahook.is_healthy()
        return all(results)

    async def startup(self) -> None:
        """Called at beginning of application creation.

        Exception should be raised if deemed not ok to proceed.
        """
        await self._plugin_manager.ahook.startup()

    async def shutdown(self) -> None:
        """Called at final shutdown of the backend provider."""
        await self._plugin_manager.ahook.shutdown()
