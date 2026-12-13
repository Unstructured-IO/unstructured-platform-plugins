## 0.1.3

* **Arbitrary exception text no longer reaches `status_code_text` or the pod log.** A generic
  exception (and any generic failure while streaming) set `status_code_text` to `[Class] <str(exc)>` and the
  handlers logged `str(exc)` with a traceback at ERROR. An exception message can hold the customer's
  document (a parser quoting the bytes it rejected, a pydantic `ValidationError` echoing
  `input_value`). The wire text is now `[Class] plugin invocation failed (ref <12 hex>)`, declared
  with `plugin_error.error_type = "internal"` and `error_reason = "plugin_invocation_failed"` (no
  audience, not retryable: terminal is the default and a transient condition has to declare itself), and the log line carries the same text plus the file, line and function that raised it, with no message and no traceback. The
  non-streaming `HTTPException` and `UnstructuredIngestError` branches keep their plugin-authored wire text but
  their log lines now carry only the class, status code and raising frame. A streaming `UnstructuredIngestError` keeps its own `plugin_error` (none for a base error) rather than the generic declaration. A response that fails its own model validation (a record whose contents do not fit the declared type) no longer re-raises the `ValidationError`, which echoed the record, out of the handler: it returns the same content-free failure. A streaming `HTTPException` is treated like any other generic failure. The precheck route is unchanged, logs included: it
  reads the plugin's settings, not a document, and its message is what the user sees. Consumers that
  matched on the old `[Class] <message>` text for a generic invoke failure must read
  `plugin_error` instead. A failure response no longer revalidates `usage` (an entry that does not
  fit `UsageData` is dropped from it, as an invalid record already was) and keeps
  `terminate_current` when its records are dropped. The log line carries every traceback frame and
  the class names of the `__cause__`/`__context__` chain.

  Scope: this covers a failure raised inside the guarded invoke. An exception raised while the
  request is turned into call arguments (`file_data_from_dict`, `map_inputs`) happens before that
  block and still reaches the pod log through the ASGI default handler. The wire text of an
  `UnstructuredIngestError` is the plugin's own string, passed through as written; ingest
  connectors can interpolate third-party exception text into it, so it is not guaranteed to be
  free of record content.

## 0.1.2

* **Bump locked `certifi` to 2026.10.19.** The release removes the emSign ECC Root CA - G3 root after eight eMudhra intermediate CA private keys were compromised. `requests` and `httpx` trust certifi's bundle and do not check revocation, so with the older bundle they accepted certificates chaining to that root. Only the lockfile changes; the `certifi` requirement for installs is unchanged, so upgrade `certifi` in your own environment.

## 0.1.1

* **A provider rate limit no longer reaches the wire as terminal.** `plugin_error_of` declared
  `retryable = false` for the whole legacy `UserError` family, `RateLimitError` included, so a 429
  a consumer reads off the declared field fails the record on the first throttle instead of backing
  off, and charges it to the customer. `RateLimitError` now serializes
  `error_type = "dependency"`, `audience = "user"`, `retryable = true` and an `error_reason` that
  defaults to `rate_limited`, mirroring the `utic_plugin_base` class of the same name. An explicit
  `failure_category` still overrides that default reason, as it does for the rest of the family.
  Every other member of
  the family stays terminal: terminal is the safe default, so a transient condition declares itself.
  The `plugins_controller` reads retryability off the HTTP status band today, so its behaviour is
  unchanged either way.
* **`plugin_error.error_reason` is lower_snake_case again.** It was assigned straight from
  `failure_category`, which is a separate SCREAMING_SNAKE vocabulary (`AUTH_PERMISSION_DENIED`), so
  a plugin that set one put the wrong spelling on a field specified lower_snake_case. The category
  is now normalized for this field only and still rides the top-level `failure_category` verbatim.
  Compatibility: the verbatim spelling reached the wire only in 0.1.0, so a consumer written
  against that release reads `error_reason` change spelling across this patch bump. Nothing is
  lost, since the top-level `failure_category` is unchanged, but read that field rather than
  parsing `error_reason` if you need the category verbatim.

## 0.1.0

* **This package now owns the `/invoke` transport for the reserved fields.**
  `unstructured_platform_plugins.invocation_settings` holds the `/invoke` binding dependency and
  body cap, the `/metadata` capability route, the request-scoped accessors, and `http_status_for`
  — the HTTP spelling of the
  library's normative `blame` → status rule. It sits on `utic-invocation-settings >=0.5.0`, which
  owns the *settings contract* — including the v2 document as the only accepted sealed
  `/invoke` shape, independent sealed-field resolution, and what an absent field is allowed to
  mean. That split is deliberate: the
  absence rule is a security decision and belongs next to the crypto it governs, while request
  handling and route registration belong here, where a web framework is already a dependency.
  Nothing about the sealed-settings wire format is decided in this repository.
* **The wrapper consumes the ratified `invocation_context` contract locally.**
  The field model, reserved key, supported versions, and dimension allow-list are generated from
  `https://schemas.u10d.dev/invocation-context/v1.json`. The handwritten
  `unstructured_platform_plugins.invocation_context` adapter retains transport error mapping and
  the equal-length batch invariant that JSON Schema cannot express. The ratified
  `https://schemas.u10d.dev/errors/audience/v1.json` vocabulary also replaces the redundant
  top-level `blame` response field: a legacy `UserError` now carries a complete `plugin_error`
  metadata object with `audience=user`.
* **Every wrapped app installs it at construction.** The reserved `invocation_settings` /
  `invocation_context` fields are handled outside the generated handler schema, the opaque
  settings payload is delegated to `utic-invocation-settings`, and only the final resolved mapping
  is exposed through `current_invocation_settings()` / `current_invocation_context()`.
  An absent field preserves the existing fallback behaviour; under
  `FF_INVOCATION_SETTINGS` missing or plaintext settings fail closed.
  Repeated installation is safe: the dependency installs once and the last `/metadata`
  registration wins.
* **Extraction is a route dependency.** `bind_invocation_envelope` reads the body the framework
  buffered and parsed (`request.json()` is Starlette-cached), so the `/invoke` body is held and
  decoded exactly once per request. `install_invocation_envelope` contributes that path-aware
  dependency through the router's public dependency list before `/invoke` is registered; no
  private FastAPI dependency graph is mutated. It also registers the failure response shape and
  can optionally install `InvokeBodyLimitMiddleware`, a streaming byte counter that answers 413
  over a host-selected cap without buffering. The cap is disabled by default so a wrapper upgrade
  cannot impose an unvalidated fleet-wide request limit. Async-generator plugins explicitly
  re-enter the captured request binding inside response iteration, so streaming stays correct
  independently of FastAPI's yield-dependency cleanup timing.
* **Sealed settings consumption remains opt-in.** Pass
  `invoke_with_sealed_dag_node_settings_v2=True` to `wrap_in_fastapi` / `generate_fast_api` (or
  `--sealed-dag-node-settings-v2` on the CLI) only for a plugin that consumes per-invoke settings;
  it advertises that the application accepts and acts on the versioned v2 document.
  Transport support alone continues to advertise only `invocation_settings` and
  `invocation_context`. A
  plugin that serves a custom `/metadata` payload must register it via `add_metadata_route` (which
  replaces the wrapper's route) — a plain `@app.get("/metadata")` added after construction is
  shadowed by the wrapper's earlier registration.
* **Resolution runs off the event loop.** Resolution may perform blocking cryptography for
  independently sealed fields and this dependency fronts every invoke on the pod, so it is
  dispatched with `asyncio.to_thread` rather than blocking the loop.
* **Failures map through the library's blame taxonomy**, not a flat 500: only a caller-fixable
  fault answers 422. Sealing drift, an envelope addressed to another recipient and a broken local
  mount are all 5xx, which keeps the controller's blame classification off the customer. Responses
  carry the error's class name and never its message, which can embed request-controlled values.
* **Python floor is now 3.11** (required by `utic-invocation-settings`).

## 0.0.46

* **Carry preflight failure categories through standard `/precheck` responses.**
  `InvokeResponse` and `InvokePrecheckResponse` now expose an optional `failure_category`
  copied from a raised error, allowing plugins to preserve the centralized preflight
  taxonomy through the normal `precheck_func` route wiring. Successful responses leave
  the field unset.

## 0.0.45

* **`/invoke` no longer demands a body from a plugin whose parameters are all optional.** A pydantic
  body parameter with no default is mandatory even when every field inside the model is optional, so
  such a plugin required a body that no caller has a reason to populate — and before it grew those
  parameters the same plugin accepted no body at all, which made adding one look
  backward-compatible while silently flipping the HTTP contract to 422 for every bodyless caller.
  An absent body now resolves each field to its own default, which is what the signature already
  promised. Plugins with at least one required field are unchanged: a missing `file_data` still
  fails validation rather than arriving as `None`.
* **An optional `file_data` no longer 500s when absent.** The wrapper converted `file_data` from its
  dict form unconditionally, so a plugin declaring it optional hit
  `AttributeError: 'NoneType' object has no attribute 'model_dump'` on any body that omitted it —
  previously reachable via `POST {}`, and via a bodyless request once the change above landed. `None`
  is now passed through untouched and only a real value is converted.

## 0.0.44

* **Ignore SIGTERM in plugin uvicorn Servers**: plugin webservers now keep
  serving on SIGTERM so their controller container can finish dispatching
  in-flight work before the pod is SIGKILLed. SIGINT still terminates for
  local-dev Ctrl-C.

## 0.0.43

* **Deprecate `wrap_in_fastapi`** - Mark `wrap_in_fastapi` (and the `etl-uvicorn` CLI it backs) as deprecated via PEP 702 `@deprecated`. New plugins should build a FastAPI app directly with explicit handlers for the plugin contract routes.

## 0.0.42

* **Support "none" value for OTEL_TRACES_EXPORTER and OTEL_METRICS_EXPORTER** - Filter "none" from exporter lists and return None when no exporters configured to properly disable OpenTelemetry instrumentation

## 0.0.39

* **Remove wrap_error logic as exceptions are categorized in unstructured-ingest**

## 0.0.29

* **Support persisting file data changes**

## 0.0.28

* **Isolate what gets bundled in package**

## 0.0.27

* **Update repo to us `uv`**

## 0.0.26

* **Bump `unstructured-ingest` to 0.5.23**
* **Change how we import FileData type for slimmer import graph at runtime**

## 0.0.25

* **Remove message channels from input signature**

## 0.0.24

* **Add support for passing messages back other than errors**

## 0.0.23

* **Handle errors in streaming responses**

## 0.0.22

* **Bump `unstructured-ingest` to 0.4.0**

## 0.0.21

* **Bump `unstructured-ingest` to 0.3.15**

## 0.0.20

* **Expand support to Python 3.13**

## 0.0.19

* **Add more granular error response texts and codes**

## 0.0.18

* **Receive ingest 0.3.12**

## 0.0.17

* **Bugfix supporting list union types in response**

## 0.0.16

* **Bugfix for file data deserialization**

## 0.0.15

* **Bugfix for file data serialization**

## 0.0.14

* **Add support for batch file data**

## 0.0.13

* **Conform to PEP-625 compliance for project naming**

## 0.0.12

* **Bugfix: Fix UnrecoverableException exception handling to include full response**

## 0.0.11

* **Bugfix: Add UnrecoverableException exception handling back**

## 0.0.10

* **Bugfix: Add `None` support in mapping `FileDataMeta` response**

## 0.0.9

* **Support optionally exposing addition metadata around FileData**

## 0.0.8

* **reduce usage data log level** We do not want to have so much verbosity for something that might happen a lot
* **Support unrecoverable errors** Throw a 512 error for an unrecoverable error

## 0.0.7

* **Improve code separation to help with unit tests**

## 0.0.6

* **Support streaming response types for /invoke if callable is async generator**

## 0.0.5

* **Improve logging to hide body in case of sensitive data unless TRACE level**

## 0.0.4

### Fixes

* **Do not block event loop when running plugin code**

## 0.0.3

### Features

* **OTEL middleware added**

## 0.0.2

### Enhancements

### Features

### Fixes

* **FileData Literal not handled** FileData content was updated to use Literal rather than Enum. This case needed to be added. 

## 0.0.1

### Enhancements

### Features

### Fixes

* **Model generation when schema is empty fixed** Key error was being thrown when properties not in schema, but this doesn't exist when schema is null. Null check added. 

## 0.0.0

### Enhancements

### Features

* **Initial Release** First release of the project with all existing implementations in place. 

### Fixes
