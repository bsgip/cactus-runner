# Developer Guide: Implementing a Custom Plugin Backend in Cactus Runner

This guide provides developers with the technical specification and architectural recommendations needed to implement a custom backend plugin for **Cactus Runner**.

---

## 1. Overview & Architecture

Cactus Runner decouples test orchestration (test steps, actions, checks, evaluation, and reporting) from the underlying server technology (e.g., [Envoy](https://github.com/bsgip/envoy) server with direct DB access, mock testbeds, REST/gRPC gateways). 

A backend plugin must provide an implementation of the [RunnerBackend](src/cactus_runner/plugin/backends/common.py) protocol along with an [ExpressionResolver](src/cactus_runner/plugin/backends/resolver.py) for evaluating dynamic named variables.

```
┌────────────────────────────────────────────────────────┐
│                   Cactus Runner App                    │
│   (Actions, Checks, Status, Timeline, Finalization)    │
└──────────────────────────┬─────────────────────────────┘
                           │ Consumes RunnerBackend & DTOs
                           ▼
┌────────────────────────────────────────────────────────┐
│                    BackendProvider                     │
│               (apluggy Plugin Manager)                 │
└──────────────────────────┬─────────────────────────────┘
                           │ Calls @hookimpl
                           ▼
┌────────────────────────────────────────────────────────┐
│                  Custom RunnerBackend                  │
│  ┌───────────────────────┐   ┌──────────────────────┐  │
│  │   ExpressionResolver  │   │   Storage / Client   │  │
│  └───────────────────────┘   └──────────────────────┘  │
│  ┌──────────────────────────────────────────────────┐  │
│  │   Mappers (Native Entities <-> Frozen DTOs)      │  │
│  └──────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────┘
```

---

## 2. Backend Provider & `hookimpl` Lifecycle

Plugin discovery and lifecycle management are governed by [`apluggy`](pyproject.toml). The hook specifications are declared in [hookspec.py](src/cactus_runner/plugin/backends/hookspec.py).

### Hook Specification (`BackendSpec`)

The current "project name" for the hookspec is `cactus_runner.backend` where a corresponding hookimpl could be defined using:

```python
import apluggy

project_name = "cactus_runner.backend"
hookimpl = apluggy.HookimplMarker(project_name)
```

To implement a plugin, define a class with `@hookimpl` methods matching [BackendSpec](src/cactus_runner/plugin/backends/hookspec.py):

```python
from cactus_runner.plugin.backends.models import RunnerBackendTestContext
from cactus_runner.plugin.backends.common import RunnerBackend


class MyCustomPlugin:
    @hookimpl
    async def startup(self) -> None:
        """Performs initial startup health checks or connection initialisations before the app starts.
        Raise an exception to halt startup if dependencies are unavailable.
        """
        await verify_external_service_connection()

    @hookimpl
    async def shutdown(self) -> None:
        """Executes cleanup logic during runner shutdown (e.g. closing client sessions, connection pools)."""
        await cleanup_resources()

    @hookimpl
    async def is_healthy(self) -> bool:
        """Health check (independent of any test). Return False if backing services are unresponsive."""
        return await external_service_is_responsive()

    @hookimpl
    async def reset_state(self) -> None:
        """Full wipe / reset of backend state at test initialisation (before any test is active)."""
        await wipe_everything()

    @hookimpl
    async def reset_playlist_state(self) -> None:
        """Lightweight reset between playlist tests (before the next test is active). Retain the aggregator."""
        await wipe_test_specific_data()

    @hookimpl
    async def register_aggregator(self, lfdi: str | None, subscription_domain: str | None) -> str:
        """Registers the aggregator (lfdi is None for device certificates). Returns the aggregator ID, which
        becomes RunnerBackendTestContext.client_aggregator_id."""
        return await create_aggregator(lfdi, subscription_domain)

    @hookimpl
    async def create_backend(self, context: RunnerBackendTestContext) -> RunnerBackend:
        """Instantiates and returns the custom RunnerBackend for the active test run (context is never None)."""
        return MyCustomBackend(test_context=context)
```

### Hook Lifecycle

Hooks fall into two groups, which determines whether a `RunnerBackendTestContext` is available:

| Hook | When it is called | Test context? |
| :--- | :--- | :--- |
| `startup()` | Once, at application start. | No |
| `is_healthy()` | Whenever the runner health endpoint is polled. | No |
| `reset_state()` | Test initialisation, before the aggregator is registered or preconditions applied. | No |
| `register_aggregator(lfdi, subscription_domain)` | Test initialisation, straight after `reset_state()`. | No (its result feeds the context) |
| `reset_playlist_state()` | Advancing to the next playlist test, after the previous test is finalised. | No |
| `create_backend(context)` | Whenever a handler needs to interact with the backend for the **active** test procedure. | **Always** |
| `shutdown()` | Once, at application cleanup. | No |

`create_backend` may be called many times over a single test (once per request / periodic tick), so backends should be cheap to construct; share long-lived resources (connection pools, clients) from the plugin instance. A `RunnerBackend` is therefore always scoped to a test and can rely on its context.

If several plugins are registered, the first plugin's results are used for `create_backend` and `register_aggregator`. `reset_state`, `reset_playlist_state`, `startup` and `shutdown` are called on every plugin, and `is_healthy` is only `True` if every plugin reports healthy.

### Registering a Plugin

Plugins are discovered via the `cactus_runner.backend` [entry point](https://packaging.python.org/en/latest/specifications/entry-points/) group. Advertise your plugin class instance in your package's `pyproject.toml`:

```toml
[project.entry-points."cactus_runner.backend"]
my_backend = "my_backend_plugin:plugin"  # where plugin = MyCustomPlugin()
```

If any entry point plugin is installed, the built-in `DefaultEnvoyPlugin` is **not** registered. This means the envoy specific environment variables (`DATABASE_URL`, `ENVOY_ADMIN_BASICAUTH_USERNAME`, `ENVOY_ADMIN_BASICAUTH_PASSWORD`, `ENVOY_ADMIN_URL`) are not required. If no plugin is installed, `DefaultEnvoyPlugin` is used and those variables are validated during its `startup` hook.

### Context Information ([RunnerBackendTestContext](src/cactus_runner/plugin/backends/models.py))

When `create_backend(context)` is called, the [RunnerBackendTestContext](src/cactus_runner/plugin/backends/models.py) contains immutable metadata about the running test procedure:
* `name`: Name of the test procedure.
* `definition`: The `TestProcedure` object.
* `csip_aus_version`: CSIP-AUS protocol version being tested.
* `client_aggregator_id`, `client_lfdi`, `client_sfdi`: Aggregator / Client Certificate identity.
* `subscription_domain`: Domain configured for subscription ownership verification.
* `initialised_at`, `started_at`: Test lifecycle timestamps.

---

## 3. Data Transfer Objects (DTOs) & Mapping Strategy

The plugin layer uses immutable Data Transfer Objects located in [src/cactus_runner/plugin/dtos/](src/cactus_runner/plugin/dtos/) as the boundary contract. Backends translate internal database records, network schemas, or mock models into these DTOs.
DTOs are heavily based on the internal models of [Envoy](https://github.com/bsgip/envoy), so plugin developers are expected to have working knowledge of the default server.

### 3.1. DTO Design Principles
1. **Immutability (`frozen=True`)**: All DTOs are defined with `model_config = ConfigDict(frozen=True)` to prevent unintended mutations during check evaluations and test runs.
2. **String-Encoded Identifiers**: All foreign keys and entity IDs (`site_id`, `site_control_group_id`, `site_reading_type_id`, `subscription_id`, etc.) are string-encoded to remain backend-agnostic (e.g., accommodating UUIDs, integer IDs, or composite keys).
3. **Read vs. Write Separation**:
   * **Read DTOs** (e.g., [Site](src/cactus_runner/plugin/dtos/sites.py), [SiteControl](src/cactus_runner/plugin/dtos/controls.py), [SiteControlGroup](src/cactus_runner/plugin/dtos/controls.py)): Contain full state, backend-assigned IDs, timestamps, and archive/delete markers.
   * **Write DTOs** (e.g., [SiteWrite](src/cactus_runner/plugin/dtos/sites.py), [SiteControlWrite](src/cactus_runner/plugin/dtos/controls.py), [SiteControlGroupWrite](src/cactus_runner/plugin/dtos/controls.py)): Contain only the parameters necessary to create or update resources.

### 3.2. DTO Category Overview

| DTO Module | Key Models | Purpose |
| :--- | :--- | :--- |
| [sites.py](src/cactus_runner/plugin/dtos/sites.py) | `Site`, `SiteWrite`, `SiteFinalReport` | EndDevice / Site registration, LFDI, SFDI, and device categories. |
| [der.py](src/cactus_runner/plugin/dtos/der.py) | `SiteDERSetting`, `SiteDERRating`, `SiteDERStatus`, `SiteDERAvailability` | Inverter ratings, DER settings (limits, ramp rates, modes), and status values. |
| [controls.py](src/cactus_runner/plugin/dtos/controls.py) | `SiteControlGroup`, `SiteControlGroupWrite`, `SiteControl`, `SiteControlWrite`, `SiteControlGroupDefault` | DERProgram / FSA groups, scheduled Dynamic Operating Envelopes (DOEs), and Default Controls. |
| [readings.py](src/cactus_runner/plugin/dtos/readings.py) | `SiteReadingType`, `SiteReading`, `SiteReadingTypeFinalReport` | Mirror meter reading types (UOM, roll/phase flags, multipliers) and interval sample readings. |
| [responses.py](src/cactus_runner/plugin/dtos/responses.py) | `SiteControlResponse` | Client DERControl responses and acknowledgment statuses. |
| [subscriptions.py](src/cactus_runner/plugin/dtos/subscriptions.py) | `Subscription`, `SubscriptionHref`, `TransmitNotificationLog` | Pub/Sub subscription definitions, parsed resource links, and outbound push notification logs. |
| [configs.py](src/cactus_runner/plugin/dtos/configs.py) | `RuntimeConfig`, `RuntimeConfigWrite` | Server runtime parameters and feature flags. |

### 3.3. Implementing Mappers (Recommended, Envoy Default: [mappers.py](src/cactus_runner/plugin/backends/envoy/mappers.py))

It is recommended to keep all conversion logic isolated in a standalone `mappers` module.

#### Inbound Mapping Example (Native Model ➔ DTO):
```python
from cactus_runner.plugin import dtos


def map_native_site_to_dto(native_site: Any) -> dtos.Site:
    return dtos.Site(
        site_id=str(native_site.id),
        nmi=native_site.nmi,
        lfdi=native_site.lfdi,
        sfdi=int(native_site.sfdi),
        device_category=native_site.device_category,
    )
```

#### Outbound Mapping Example (Write DTO ➔ Native Request/Payload):
```python
from cactus_runner.plugin import dtos


def map_site_control_write_to_request(control: dtos.SiteControlWrite) -> dict[str, Any]:
    return {
        "start": int(control.start_time.timestamp()),
        "duration": control.duration_seconds,
        "import_limit_active_watts": control.import_limit_active_watts,
        "export_limit_active_watts": control.export_limit_active_watts,
    }
```

---

## 4. Core Requirements: Action, Check, and Status

To support test execution, your backend implementation must satisfy the requirements of [action.py](src/cactus_runner/app/action.py), [check.py](src/cactus_runner/app/check.py), and [status.py](src/cactus_runner/app/status.py).

### 4.1. Action Core Requirements
Actions represent mutations and configuration changes triggered before or during a test step. (State resets and aggregator registration happen outside a test procedure, so they are plugin hooks rather than `RunnerBackend` methods; see [Hook Lifecycle](#hook-lifecycle).)

| Method | Description |
| :--- | :--- |
| `register_site(site: SiteWrite)` | Persists an EndDevice / Site (idempotent if LFDI exists). |
| `update_site_post_rate(site_id, post_rate_seconds)` | Modifies the site's `postRate` interval in seconds. |
| `create_site_control_group(group: SiteControlGroupWrite)` | Creates a new DERProgram / FSA group. Returns group ID. |
| `update_site_control_group(group_id, group)` | Updates an existing DERProgram. |
| `remove_function_set_assignment(fsa_id)` | Detaches an FSA association from all DERPrograms referencing it. |
| `get_exclusive_site_group(site_id)` | Retrieves or creates a site group exclusive to the specified site. |
| `create_site_control(site_control_group_id, control: SiteControlWrite)` | Schedules a DERControl (DOE limits, start/duration). |
| `cancel_active_site_controls()` | Cancels all active and scheduled DERControls across all groups. |
| `set_site_control_default(site_control_group_id, default: SiteControlGroupDefaultWrite)` | Applies or clears DefaultDERControl limits for a DERProgram. |
| `update_runtime_config(config: RuntimeConfigWrite)` | Applies runtime configuration updates (e.g., server features, timing). |
| `delete_all_site_control_groups()` | Removes all DERPrograms, DERControls, and DefaultDERControls. |
| `delete_site(site_id)` | Deletes a site and exclusive child resources. |

---

### 4.2. Check Core Requirements
Checks inspect backend state and compare it against test definitions:

| Area | Methods | Description |
| :--- | :--- | :--- |
| **Sites** | `get_active_site()`<br>`get_all_sites()` | Returns the most recently modified active site ([Site](src/cactus_runner/plugin/dtos/sites.py)) or all registered sites. |
| **DER** | `get_der_settings(site_id)`<br>`get_der_capability(site_id)`<br>`get_der_status(site_id)` | Fetches DER settings (e.g. `setMaxW`), capability ratings (e.g. `rtgMaxW`), and DER operational status. |
| **Readings** | `get_site_reading_types(site_ids)`<br>`get_site_readings(site_reading_type_ids, start_time, end_time)` | Returns metadata types for meter readings and reading samples within an optional start/end window. |
| **DER Controls** | `get_site_control_groups(fsa_ids)`<br>`get_site_controls()`<br>`get_site_control_group_defaults()`<br>`get_site_control_responses()` | Returns DERProgram groups, historical and active controls, default controls, and client acknowledgment responses ([SiteControlResponse](src/cactus_runner/plugin/dtos/responses.py)). |
| **Subscriptions** | `get_subscription(id)`<br>`get_subscriptions(aggregator_client_id)`<br>`get_notification_logs()` | Fetches registered pub/sub subscriptions and logs of push notifications transmitted to clients. |
| **Configuration** | `get_runtime_config()` | Returns current backend runtime settings. |
| **Parsing** | `parse_subscription_href(href)` | Parses a subscription resource URI into a typed [SubscriptionHref](src/cactus_runner/plugin/dtos/subscriptions.py) (resolving resource type, site ID, resource ID). |

---

### 4.3. Status Core Requirements
Status methods are polled continuously by the UI and test orchestrator. (Health checks are the `is_healthy` plugin hook; see [Hook Lifecycle](#hook-lifecycle).)

* `get_end_device_metadata() -> EndDeviceMetadata | None`: Returns active EndDevice metadata (LFDI, SFDI, device ID, registration pin) used by [status.py](src/cactus_runner/app/status.py) to build `RunnerStatus`.
* `get_expression_resolver() -> ExpressionResolver`: Provides the resolver used for calculating active limit lines (e.g. `upper_max_w`, `lower_max_w`) in real-time UI timeline updates.

---

## 5. Expression & URI Resolvers (`ExpressionResolver` Protocol)

Test definitions frequently reference dynamic values and endpoint URIs that must be resolved against the currently active backend implementation.

Every backend must expose an `ExpressionResolver` implementation via:

```python
backend.get_expression_resolver()
```

The resolver has two responsibilities:

1. Resolving named variable expressions (e.g. `$setMaxW`, `$rtgMaxW`).
2. Resolving Envoy-style CACTUS endpoint URIs into backend-specific equivalents.

This separation allows test definitions to remain backend-agnostic whilst still supporting alternate implementations that do not use Envoy's URI structure or persistence model.

### 5.1. Named Variable Resolution

Test definitions may reference values using named variables.

Examples:

```yaml
expected: $setMaxW
```

```yaml
expected: $rtgMaxW
```

```yaml
expected: $setMaxChargeRateW
```

The resolver is responsible for obtaining the current value from the backend and returning it in a primitive form suitable for evaluation.

All resolver methods return a `float` and should raise `UnresolvableVariableError` if the value cannot be resolved.

Example:

```python
from cactus_test_definitions.errors import UnresolvableVariableError
from cactus_runner.plugin.backends.resolver import ExpressionResolver


class MyExpressionResolver(ExpressionResolver):
    def __init__(self, client: MyBackendClient) -> None:
        self._client = client

    async def resolve_named_variable_der_setting_max_w(self) -> float:
        site = await self._client.get_active_site()

        if site is None:
            raise UnresolvableVariableError("No active site found")

        der_setting = await self._client.get_der_settings(site.site_id)

        if der_setting is None or der_setting.max_w_value is None:
            raise UnresolvableVariableError("Unable to resolve setMaxW")

        return float(der_setting.max_w_value)
```

### 5.2. URI Resolution

Test definitions currently use Envoy-style SEP2 endpoint URIs.

Examples:

```yaml
endpoint: /edev/1/der/1/ders
```

```yaml
endpoint: /edev/1/fsa/1/derp
```

```yaml
endpoint: /mup/*
```

Alternate backend implementations may expose equivalent resources using different URI structures, identifiers, or resource hierarchies.

To support this, the resolver must implement:

```python
async def resolve_uri(self, uri: ParsedUri) -> str: ...
```

The runner automatically parses endpoint definitions before passing them to the resolver. Plugin implementations should never need to manually parse SEP2 URIs.

The returned string from `resolve_uri` must match the path that the incoming client request (with defined environment prefixes and mount points stripped) will be expected to be for an equivalent resource from the underlying server.

#### 5.2.1. ParsedUri

The runner provides a structured representation of the endpoint:

```python
from cactus_runner.plugin.backends.uri import ParsedUri
```

Example:

```python
parsed_uri = parse_uri("/edev/1/der/1/ders")
```

Produces:

```python
ParsedUri(
    original_uri="/edev/1/der/1/ders",
    matched_uri_name="DERStatusUri",
    matched_uri_template="/edev/{site_id}/der/{der_id}/ders",
    end_device=ResourceIndex(value=1),
    der=ResourceIndex(value=1),
)
```

The resolver therefore receives:

- The original URI.
- Parsed resource indices.
- Wildcard metadata.
- The matching `envoy-schema` URI definition.

without requiring any backend-specific string parsing logic.

#### 5.2.2. Implementing URI Resolution

The built-in Envoy backend requires no URI translation and simply returns the original URI:

```python
from cactus_runner.plugin.backends.uri import ParsedUri


class EnvoyResolver(ExpressionResolver):
    async def resolve_uri(self, uri: ParsedUri) -> str:
        return uri.original_uri
```

Alternate backends can map Envoy resources to equivalent backend-specific resources:

```python
from cactus_test_definitions.errors import UnresolvableVariableError


class MyResolver(ExpressionResolver):
    async def resolve_uri(self, uri: ParsedUri) -> str:

        match uri.matched_uri_name:
            case "DERStatusUri":
                return "/api/device/status"

            case "DERSettingsUri":
                return "/api/device/settings"

            case "MirrorUsagePointUri":
                return "/api/metering"

            case _:
                raise UnresolvableVariableError(f"Unsupported URI type: {uri.matched_uri_name}")
```

Implementations are free to query databases, external APIs, cached resources, or in-memory state when determining the appropriate URI mapping.

#### 5.2.3. Working With Indexed Resources

`ParsedUri` exposes commonly-used indexed resources directly.

Examples:

```python
if uri.end_device:
    site_index = uri.end_device.value
```

```python
if uri.der:
    der_index = uri.der.value
```

```python
if uri.fsa:
    fsa_index = uri.fsa.value
```

Using these parsed fields is preferred over manually inspecting URI strings or path components.

#### 5.2.4. Wildcards

Listener endpoints may contain wildcard path components.

Example:

```yaml
endpoint: /mup/*
```

This is exposed through `ResourceIndex`:

```python
ParsedUri(
    mirror_usage_point=ResourceIndex(
        value=None,
        is_wildcard=True,
    )
)
```

Backend implementations should preserve wildcard semantics when translating URIs.

Example:

```python
if uri.mirror_usage_point is not None and uri.mirror_usage_point.is_wildcard:
    ...
```

#### 5.2.5. Error Handling

Resolvers should fail clearly when required resources cannot be resolved.

Example:

```python
raise UnresolvableVariableError("Backend does not support DERStatusUri")
```

Plugin implementations are only expected to support the URI types required by the test procedures they are intended to execute.

Clear error messages significantly improve diagnosability during backend integration and test onboarding.

#### 5.2.6. Recommended Implementation Strategy

For most backends, URI resolution should primarily switch on:

```python
uri.matched_uri_name
```

which corresponds directly to URI definitions published by `envoy-schema`.

Example:

```python
match uri.matched_uri_name:
    case "DERStatusUri":
        ...

    case "DERSettingsUri":
        ...

    case "DERCapabilityUri":
        ...

    case "DERProgramFSAListUri":
        ...

    case _:
        raise UnresolvableVariableError(f"Unsupported URI type: {uri.matched_uri_name}")
```

This approach is generally more maintainable than matching raw URI strings and allows implementations to benefit from the URI parsing already performed by the runner.


---

## 6. Optional Requirements: Final Reporting, Timelines, & Warnings

When a test completes, [finalize.py](src/cactus_runner/app/finalize.py) compiles an artifact bundle containing status summaries, timeline graphs, readings tables, and warning diagnostics.

### 6.1. Serializable Reporting Data
`generate_final_serializable_report_data()` produces serializable DataFrames and schemas:

```python
from cactus_runner.plugin.backends.models import FinalSerializableReportingData


async def generate_final_serializable_report_data(self) -> FinalSerializableReportingData:
    """Returns formatted reporting data including readings as pandas DataFrames."""
    return FinalSerializableReportingData(
        serializable_readings=...,  # dict[SiteReadingTypeFinalReport, pd.DataFrame]
        serializable_reading_counts=...,  # dict[SiteReadingTypeFinalReport, int]
        serializable_sites=...,  # list[SiteFinalReport]
    )
```
*If not generating custom reporting tables, return empty collections.*

### 6.2. Post-Test Warnings
`generate_warnings()` performs post-test verification (e.g. checking whether DER settings fluctuated unexpectedly during execution):

```python
from cactus_schema.runner import WarningEntry


async def generate_warnings(self) -> list[WarningEntry]:
    """Inspects historical/archived data to generate post-test warnings."""
    # Return [] if no custom warning analysers are needed
    return []
```

### 6.3. Timeline Generation
The timeline visualizer in [timeline.py](src/cactus_runner/app/timeline.py) is automatically constructed using standard backend methods:
* `get_site_reading_types()` & `get_site_readings()`
* `get_site_controls()`
* `get_site_control_group_defaults()`

---

## 7. Recommended Project Layout & Best Practices

When building a backend plugin package, structure the code similarly to the built-in Envoy backend ([src/cactus_runner/plugin/backends/envoy/](src/cactus_runner/plugin/backends/envoy/backend.py)):

```text
my_backend_plugin/
├── __init__.py          # Plugin registration (@hookimpl) & public exports
├── backend.py           # Core RunnerBackend implementation
├── resolver.py          # ExpressionResolver implementation
├── mappers.py           # Pure mapping functions: Native Models <-> DTOs
├── client.py            # Client / connection pool / session management
└── readings.py          # Readings aggregation & filtering logic
```

### Best Practices

1. **Use Session Factories & Transient Contexts**:
   Avoid holding a single database session open across the entire backend lifetime. Use session factories with `async with session_factory() as session:` to avoid connection leaks and stale queries.

2. **Return Immutable Frozen DTOs**:
   All methods must return the immutable models defined in [src/cactus_runner/plugin/dtos/](src/cactus_runner/plugin/dtos/). Do not leak ORM models or database entities into the app layer.

3. **Query optimization**:
   Inspection of the passed in `RunnerBackendTestContext` should provide significant additional contextual information to be abe to generate targeted queries for backend implementations.
   Filtering is largely baked into the surrounds of a backend call within the core requirements so if there is a doubt in "missing" suitable data via the plugin implementation then opt to return more than is 
   expected to be required.

4. **Isolate Mappers**:
   Keep transformation logic between your native data layer and DTOs; e.g. in a standalone `mappers.py` module.
