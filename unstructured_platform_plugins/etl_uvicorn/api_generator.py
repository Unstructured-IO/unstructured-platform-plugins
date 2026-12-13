import asyncio
import hashlib
import inspect
import json
import logging
import re
import traceback
import uuid
from typing import Any, Callable, Optional, Union, get_origin

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import StreamingResponse
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pydantic import BaseModel, Field, create_model
from starlette.responses import RedirectResponse
from typing_extensions import deprecated
from unstructured_ingest.data_types.file_data import BatchFileData, FileData, file_data_from_dict
from unstructured_ingest.error import RateLimitError, UnstructuredIngestError, UserError
from uvicorn.config import LOG_LEVELS
from uvicorn.importer import import_from_string

from unstructured_platform_plugins.etl_uvicorn.otel import get_metric_provider, get_trace_provider
from unstructured_platform_plugins.etl_uvicorn.utils import (
    get_func,
    get_input_schema,
    get_output_sig,
    get_plugin_id,
    get_schema_dict,
    map_inputs,
)
from unstructured_platform_plugins.generated.error_audience_v1 import ErrorAudience
from unstructured_platform_plugins.invocation_settings import (
    add_metadata_route,
    current_invocation_context,
    current_invocation_settings,
    install_invocation_envelope,
    invocation_envelope,
)
from unstructured_platform_plugins.schema import FileDataMeta, NewRecord, UsageData
from unstructured_platform_plugins.schema.json_schema import (
    schema_to_base_model,
)

FileDataType = Union[FileData, BatchFileData]


class EtlApiException(Exception):
    pass


logger = logging.getLogger("uvicorn.error")


class MessageChannels(BaseModel):
    infos: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PluginErrorMetadata(BaseModel):
    """Canonical metadata nested at ``plugin_error`` on a failed legacy response."""

    error_type: str
    error_reason: str
    dependency: Optional[str] = None
    audience: Optional[ErrorAudience] = None
    retryable: bool = False


def log_func_and_body(func: Callable, body: Optional[str] = None) -> None:
    msg = None
    if logger.level == LOG_LEVELS.get("debug", logging.NOTSET):
        if not body:
            msg = f"invoking function without inputs: {func.__name__}"
        else:
            msg = f"invoking function {func.__name__} with body"
    elif logger.level == LOG_LEVELS.get("trace", logging.NOTSET):
        if not body:
            msg = f"invoking function without inputs: {func}"
        else:
            msg = f"invoking function {func} with body: {body}"
    if msg:
        logger.log(level=logger.level, msg=msg)


def _error_attr(error: BaseException, name: str) -> Any:
    """Read an attribute off a raised error, treating a raising property as absent.

    Runs while an exception handler is building the sanitized response; an
    attribute access that itself raises must not replace that response with a
    raw 500.
    """
    try:
        return getattr(error, name, None)
    except Exception:
        return None


def _safe_str(value: object) -> str:
    """str() on a plugin-supplied error can itself raise; never let that escape the handler.

    An escape replaces the sanitized envelope with a raw HTTP 500, which the
    controller's preflight reads as fail-open — a plugin-reported failure would
    silently become a proceed.
    """
    try:
        return str(value)
    except Exception:
        return "<unrenderable error>"


def _content_free_failure(error: BaseException) -> tuple[str, PluginErrorMetadata]:
    """The wire text and declaration for an exception whose message is not ours to publish.

    An arbitrary exception can carry the customer's document (a parser quoting the bytes it
    choked on, a pydantic ``ValidationError`` echoing ``input_value``), and both
    ``status_code_text`` and the pod log leave the plugin's trust boundary. Only the class
    name, a reason code and a reference id go out; the same reference is on the log line so a
    failure can still be joined to its record.

    ``error_type`` has to be a member of the canonical taxonomy: a consumer reads that as the
    plugin having sanitized the text and publishes it, otherwise it withholds it. No audience
    is declared, so the status code still does not decide whose fault this is. Not retryable:
    terminal is the safe default, and a transient condition has to declare itself.
    """
    ref = uuid.uuid4().hex[:12]
    text = f"[{type(error).__name__}] plugin invocation failed (ref {ref})"
    return text, PluginErrorMetadata(
        error_type="internal",
        error_reason="plugin_invocation_failed",
        retryable=False,
    )


def _raised_at(error: BaseException) -> str:
    """Every traceback frame (file, line, function) plus the chain of cause class names.

    The innermost frame of a failure this module sanitizes is usually library code (pydantic,
    json), so the frames above it are what point at the plugin. Never the message.
    """
    try:
        frames = traceback.extract_tb(_error_attr(error, "__traceback__"))
        if not frames:
            return "unknown"
        where = " <- ".join(f"{f.filename}:{f.lineno} in {f.name}" for f in reversed(frames))
    except Exception:
        return "unknown"
    return f"{where}{_cause_chain(error)}"


def _cause_chain(error: BaseException) -> str:
    """`` caused by A <- B`` for the ``__cause__``/``__context__`` chain, class names only."""
    names: list[str] = []
    seen = {id(error)}
    try:
        current = error
        while len(names) < 5:
            nxt = _error_attr(current, "__cause__") or _error_attr(current, "__context__")
            if not isinstance(nxt, BaseException) or id(nxt) in seen:
                break
            seen.add(id(nxt))
            names.append(type(nxt).__name__)
            current = nxt
    except Exception:
        pass
    return f" (caused by {' <- '.join(names)})" if names else ""


def failure_category_of(error: BaseException) -> Optional[str]:
    """Return the error's failure_category only when it is a plain string."""
    category = _error_attr(error, "failure_category")
    return category if isinstance(category, str) else None


def _as_error_reason(category: Optional[str]) -> Optional[str]:
    """Render a failure_category as an ``error.reason`` token, or None when it cannot be.

    ``failure_category`` and ``error.reason`` are two vocabularies, not one: the preflight
    categories are SCREAMING_SNAKE (``AUTH_PERMISSION_DENIED``) while ``error.reason`` is
    specified lower_snake_case. ``failure_category`` still rides its own top-level response
    field verbatim, so nothing is lost by normalizing the copy that lands here.

    The category is plugin-supplied free text rather than a closed enum, so lowercasing
    alone would not produce a snake_case token; punctuation and whitespace collapse to
    single underscores and a category with no usable characters yields None.
    """
    if category is None:
        return None
    # -- str.lower, not category.lower: the isinstance check upstream admits str SUBCLASSES,
    # -- and this renders an error response, where raising is the one thing it must not do --
    reason = re.sub(r"[^a-z0-9]+", "_", str.lower(category)).strip("_")
    return reason or None


def plugin_error_of(error: BaseException) -> Optional[PluginErrorMetadata]:
    """Map the legacy UserError family onto the canonical plugin-error envelope.

    The ratified ErrorAudience vocabulary owns the wire spelling. A non-user failure remains
    unclassified: orchestrators must not infer actionability from its HTTP status.

    Terminal is the safe default, so a transient condition has to declare itself: a provider
    rate limit is the one member of this family that clears on its own, and it mirrors the
    utic_plugin_base ``RateLimitError`` declaration (platform-libs #889) field for field.
    Retryability is orthogonal to audience -- a throttled request is still the caller's
    quota, so the audience stays ``user``.

    The class picks the DEFAULT reason; an explicit ``failure_category`` still wins on this
    branch. A plugin that declares a category has said something more specific than the class did
    (a rate limit raised as ``PROVIDER_RATE_LIMITED``), and dropping it here would discard the
    more precise of the two. The generic fallback (``_content_free_failure``) does not read it: it
    declares every unclassified failure ``internal`` and terminal whatever the status code or
    category, and ``failure_category`` still rides its own response field.
    """
    if not isinstance(error, UserError):
        return None
    if isinstance(error, RateLimitError):
        error_type, default_reason, retryable = "dependency", "rate_limited", True
    else:
        error_type, default_reason, retryable = "configuration", "invalid_input", False
    return PluginErrorMetadata(
        error_type=error_type,
        error_reason=_as_error_reason(failure_category_of(error)) or default_reason,
        audience=ErrorAudience.USER,
        retryable=retryable,
    )


def status_code_of(error: BaseException) -> int:
    """Return the error's status_code only when it is an int in the HTTP range, else 500."""
    status_code = _error_attr(error, "status_code")
    if (
        isinstance(status_code, int)
        and not isinstance(status_code, bool)
        and 100 <= status_code <= 599
    ):
        return status_code
    return status.HTTP_500_INTERNAL_SERVER_ERROR


async def invoke_func(func: Callable, kwargs: Optional[dict[str, Any]] = None) -> Any:
    kwargs = kwargs or {}
    if inspect.iscoroutinefunction(func):
        return await func(**kwargs)
    # to_thread copies contextvars into the worker thread, so OpenTelemetry
    # context (and any wide-event adoption inside func) survives the hop;
    # run_in_executor does not.
    return await asyncio.to_thread(func, **kwargs)


def check_precheck_func(precheck_func: Callable):
    try:
        # eval_str resolves postponed/string annotations ('list', 'None')
        sig = inspect.signature(precheck_func, eval_str=True)
    except (NameError, TypeError):
        sig = inspect.signature(precheck_func)
    inputs = list(sig.parameters.values())
    outputs = sig.return_annotation
    if len(inputs) == 1:
        i = inputs[0]
        annotation_is_list = (
            i.annotation is sig.empty or i.annotation is list or get_origin(i.annotation) is list
        )
        if i.name != "usage" or not annotation_is_list:
            raise ValueError("the only input available for precheck is usage which must be a list")
    if outputs not in [None, sig.empty]:
        raise ValueError(f"no output should exist for precheck function, found: {outputs}")


def is_optional(t: Any) -> bool:
    return (
        hasattr(t, "__origin__")
        and t.__origin__ is Union
        and hasattr(t, "__args__")
        and type(None) in t.__args__
    )


def update_filedata_model(new_type) -> BaseModel:
    field_info = NewRecord.model_fields["contents"]
    if is_optional(new_type):
        field_info.default = None
    if new_type is None:
        new_type = type(None)
        field_info.default = None
    new_record_model = create_model(
        NewRecord.__name__, contents=(new_type, field_info), __base__=NewRecord
    )
    new_filedata_model = create_model(
        FileDataMeta.__name__,
        new_records=(list[new_record_model], Field(default_factory=list)),
        __base__=FileDataMeta,
    )
    return new_filedata_model


@deprecated(
    "wrap_in_fastapi is deprecated; build a FastAPI app directly with "
    "explicit handlers for the plugin contract routes."
)
def wrap_in_fastapi(
    func: Callable,
    plugin_id: str,
    precheck_func: Optional[Callable] = None,
    invoke_with_sealed_dag_node_settings_v2: bool = False,
) -> FastAPI:
    try:
        return _wrap_in_fastapi(
            func=func,
            plugin_id=plugin_id,
            precheck_func=precheck_func,
            invoke_with_sealed_dag_node_settings_v2=invoke_with_sealed_dag_node_settings_v2,
        )
    except Exception as e:
        logger.error(f"failed to wrap function in FastAPI: {e}", exc_info=True)
        raise EtlApiException(e) from e


def _wrap_in_fastapi(
    func: Callable,
    plugin_id: str,
    precheck_func: Optional[Callable] = None,
    invoke_with_sealed_dag_node_settings_v2: bool = False,
) -> FastAPI:
    if precheck_func is not None:
        check_precheck_func(precheck_func=precheck_func)

    logger.debug(f"set static id response to: {plugin_id}")

    if "usage" not in inspect.signature(func).parameters:
        logger.warning("usage data not an expected parameter, omitting")

    fastapi_app = FastAPI()
    # Installation contributes a public router dependency, so it must happen before /invoke.
    install_invocation_envelope(fastapi_app)

    response_type = get_output_sig(func)
    filedata_meta_model = update_filedata_model(response_type)

    class InvokeResponse(BaseModel):
        usage: list[UsageData]
        status_code: int
        file_data: Optional[FileDataType] = None
        filedata_meta: Optional[filedata_meta_model] = None
        status_code_text: Optional[str] = None
        failure_category: Optional[str] = None
        plugin_error: Optional[PluginErrorMetadata] = None
        output: Optional[response_type] = None
        message_channels: MessageChannels = Field(default_factory=MessageChannels)

    input_schema = get_input_schema(func, omit=["usage", "filedata_meta", "message_channels"])
    input_schema_model = schema_to_base_model(input_schema)

    logging.getLogger("etl_uvicorn.fastapi")

    ResponseType = StreamingResponse if inspect.isasyncgenfunction(func) else InvokeResponse

    async def wrap_fn(
        func: Callable, kwargs: Optional[dict[str, Any]] = None, *, precheck: bool = False
    ) -> ResponseType:
        usage: list[UsageData] = []
        filedata_meta = FileDataMeta()
        message_channels = MessageChannels()
        request_dict = kwargs if kwargs else {}

        def _failure_filedata_meta():
            # The failure may BE this validation (a record whose contents do not fit the declared
            # type); revalidating it here would raise a ValidationError that echoes the record.
            # The records are dropped then, but terminate_current still reaches the controller.
            try:
                return filedata_meta_model.model_validate(filedata_meta.model_dump())
            except Exception:
                pass
            try:
                return filedata_meta_model(terminate_current=filedata_meta.terminate_current)
            except Exception:
                return None

        def _failure_usage():
            # The failure may BE a usage entry that does not fit UsageData (a str value);
            # revalidating the whole list here would raise a ValidationError that echoes it.
            valid: list[UsageData] = []
            for entry in usage:
                try:
                    valid.append(UsageData.model_validate(entry))
                except Exception:
                    continue
            return valid

        params = inspect.signature(func).parameters
        if "usage" in params:
            request_dict["usage"] = usage
        if "message_channels" in params:
            request_dict["message_channels"] = message_channels
        if "filedata_meta" in params:
            request_dict["filedata_meta"] = filedata_meta
        try:
            if inspect.isasyncgenfunction(func):
                bound_settings = current_invocation_settings()
                bound_context = current_invocation_context()

                # Stream response if function is an async generator
                async def _stream_response():
                    # FastAPI 0.117 closes yield dependencies before iterating a
                    # StreamingResponse. Re-enter the captured binding inside the generator so the
                    # plugin sees the right request regardless of dependency-cleanup timing.
                    with invocation_envelope(bound_settings, bound_context):
                        try:
                            async for output in func(**(request_dict or {})):
                                yield (
                                    InvokeResponse(
                                        usage=usage,
                                        message_channels=message_channels,
                                        filedata_meta=filedata_meta_model.model_validate(
                                            filedata_meta.model_dump()
                                        ),
                                        status_code=status.HTTP_200_OK,
                                        output=output,
                                        file_data=request_dict.get("file_data", None),
                                    ).model_dump_json()
                                    + "\n"
                                )
                        except Exception as e:
                            if isinstance(e, UnstructuredIngestError):
                                # Same plugin-authored text and declaration the non-streaming
                                # branch publishes; the generic fallback must not be attached to it.
                                status_code_text = f"[{type(e).__name__}] {_safe_str(e)}"
                                plugin_error = plugin_error_of(e)
                                logger.error(
                                    f"Failure streaming response: {type(e).__name__} "
                                    f"at {_raised_at(e)}"
                                )
                            else:
                                status_code_text, fallback = _content_free_failure(e)
                                plugin_error = plugin_error_of(e) or fallback
                                logger.error(
                                    f"Failure streaming response: {status_code_text} "
                                    f"at {_raised_at(e)}"
                                )
                            yield (
                                InvokeResponse(
                                    usage=_failure_usage(),
                                    message_channels=message_channels,
                                    filedata_meta=_failure_filedata_meta(),
                                    status_code=status_code_of(e),
                                    status_code_text=status_code_text,
                                    failure_category=failure_category_of(e),
                                    plugin_error=plugin_error,
                                ).model_dump_json()
                                + "\n"
                            )

                return StreamingResponse(_stream_response(), media_type="application/x-ndjson")
            else:
                output = await invoke_func(func=func, kwargs=request_dict)
                return InvokeResponse(
                    usage=usage,
                    message_channels=message_channels,
                    filedata_meta=filedata_meta_model.model_validate(filedata_meta.model_dump()),
                    status_code=status.HTTP_200_OK,
                    output=output,
                    file_data=request_dict.get("file_data", None),
                )
        except HTTPException as exc:
            if precheck:
                logger.error(
                    f"HTTPException: {_safe_str(exc.detail)} (status_code={exc.status_code})",
                    exc_info=True,
                )
            else:
                logger.error(f"HTTPException (status_code={exc.status_code}) at {_raised_at(exc)}")
            return InvokeResponse(
                usage=_failure_usage(),
                message_channels=message_channels,
                filedata_meta=_failure_filedata_meta(),
                status_code=exc.status_code,
                status_code_text=exc.detail
                if isinstance(exc.detail, str)
                else json.dumps(exc.detail, default=_safe_str),
                failure_category=failure_category_of(exc),
                file_data=request_dict.get("file_data", None),
            )
        except UnstructuredIngestError as exc:
            if precheck:
                logger.error(
                    f"UnstructuredIngestError: {_safe_str(exc)} "
                    f"(status_code={_error_attr(exc, 'status_code')})",
                    exc_info=True,
                )
            else:
                logger.error(
                    f"{type(exc).__name__} (status_code={_error_attr(exc, 'status_code')}) "
                    f"at {_raised_at(exc)}"
                )
            return InvokeResponse(
                usage=_failure_usage(),
                message_channels=message_channels,
                filedata_meta=_failure_filedata_meta(),
                status_code=status_code_of(exc),
                status_code_text=_safe_str(exc),
                failure_category=failure_category_of(exc),
                plugin_error=plugin_error_of(exc),
                file_data=request_dict.get("file_data", None),
            )
        except Exception as invoke_error:
            if precheck:
                # Precheck reads the plugin's own settings, never a document, and its message is
                # the text the user is shown for a failed connection check.
                status_code_text = f"[{type(invoke_error).__name__}] {_safe_str(invoke_error)}"
                plugin_error = None
                logger.error(f"failed to invoke plugin: {_safe_str(invoke_error)}", exc_info=True)
            else:
                status_code_text, plugin_error = _content_free_failure(invoke_error)
                logger.error(
                    f"failed to invoke plugin: {status_code_text} at {_raised_at(invoke_error)}"
                )
            return InvokeResponse(
                usage=_failure_usage(),
                message_channels=message_channels,
                filedata_meta=_failure_filedata_meta(),
                status_code=status_code_of(invoke_error),
                status_code_text=status_code_text,
                failure_category=failure_category_of(invoke_error),
                plugin_error=plugin_error,
                file_data=request_dict.get("file_data", None),
            )

    async def run_job_with_body(request: BaseModel) -> ResponseType:
        log_func_and_body(func=func, body=request.json())
        # Create dictionary from pydantic model while preserving underlying types
        request_dict = {f: getattr(request, f) for f in request.model_fields}
        # Make sure nested classes get instantiated correctly. `file_data` can legitimately be None
        # -- a plugin may declare it optional, and then an absent or partial body leaves it unset --
        # so convert only a real value. Calling `.model_dump()` on None would raise before `wrap_fn`
        # runs, turning the optional-body contract into a 500.
        file_data = request_dict.get("file_data")
        if file_data is not None:
            request_dict["file_data"] = file_data_from_dict(file_data.model_dump())
        map_inputs(func=func, raw_inputs=request_dict)
        if logger.level == LOG_LEVELS.get("trace", logging.NOTSET):
            logger.log(level=logger.level, msg=f"passing inputs to function: {request_dict}")
        return await wrap_fn(func=func, kwargs=request_dict)

    # A pydantic body parameter with no default is mandatory even when every field inside the model
    # is optional. So a plugin whose parameters are ALL optional would demand a body that no caller
    # has a reason to populate -- and before it grew those parameters that same plugin accepted no
    # body at all, so adding one flips the HTTP contract while looking backward-compatible. Default
    # the body in that case: an absent body resolves each field to its own default, which is exactly
    # what the function signature already promises.
    #
    # A plugin with at least one required field keeps a mandatory body, so an indexer that needs
    # `file_data` still fails validation rather than silently receiving None.
    body_is_optional = input_schema_model.model_fields and not any(
        field.is_required() for field in input_schema_model.model_fields.values()
    )

    if body_is_optional:

        @fastapi_app.post("/invoke", response_model=InvokeResponse)
        async def run_job(request: Optional[input_schema_model] = None) -> ResponseType:
            return await run_job_with_body(request if request is not None else input_schema_model())

    elif input_schema_model.model_fields:

        @fastapi_app.post("/invoke", response_model=InvokeResponse)
        async def run_job(request: input_schema_model) -> ResponseType:
            return await run_job_with_body(request)

    else:

        @fastapi_app.post("/invoke", response_model=InvokeResponse)
        async def run_job() -> ResponseType:
            log_func_and_body(func=func)
            return await wrap_fn(
                func=func,
            )

    class SchemaOutputResponse(BaseModel):
        inputs: dict[str, Any]
        outputs: dict[str, Any]

    @fastapi_app.get("/", include_in_schema=False)
    async def docs_redirect():
        return RedirectResponse("/docs")

    class InvokePrecheckResponse(BaseModel):
        usage: list[UsageData]
        status_code: int
        status_code_text: Optional[str] = None
        failure_category: Optional[str] = None
        plugin_error: Optional[PluginErrorMetadata] = None

    @fastapi_app.get("/schema")
    async def get_schema() -> SchemaOutputResponse:
        schema = get_schema_dict(func)
        resp = SchemaOutputResponse(inputs=schema["inputs"], outputs=schema["outputs"])
        return resp

    @fastapi_app.get("/precheck")
    async def run_precheck() -> InvokePrecheckResponse:
        if precheck_func:
            fn_response = await wrap_fn(func=precheck_func, precheck=True)
            return InvokePrecheckResponse(
                status_code=fn_response.status_code,
                status_code_text=fn_response.status_code_text,
                failure_category=fn_response.failure_category,
                plugin_error=fn_response.plugin_error,
                usage=fn_response.usage,
            )
        else:
            return InvokePrecheckResponse(status_code=status.HTTP_200_OK, usage=[])

    @fastapi_app.get("/id")
    async def get_id() -> str:
        return plugin_id

    # Run initial schema validation
    try:
        asyncio.run(get_schema())
    except TypeError as e:
        raise TypeError(f"failed to validate function schema: {e}") from e

    # Registered last so add_metadata_route replaces any /metadata the plugin registered itself.
    add_metadata_route(
        fastapi_app,
        identifier=plugin_id,
        invoke_with_sealed_dag_node_settings_v2=invoke_with_sealed_dag_node_settings_v2,
    )

    FastAPIInstrumentor.instrument_app(
        fastapi_app, tracer_provider=get_trace_provider(), meter_provider=get_metric_provider()
    )

    return fastapi_app


def generate_fast_api(
    app: str,
    method_name: Optional[str] = None,
    id_str: Optional[str] = None,
    id_method: Optional[str] = None,
    precheck_str: Optional[str] = None,
    precheck_method: Optional[str] = None,
    invoke_with_sealed_dag_node_settings_v2: bool = False,
) -> FastAPI:
    instance = import_from_string(app)
    func = get_func(instance, method_name)
    if id_str:
        id_ref = import_from_string(id_str)
        plugin_id = get_plugin_id(instance=id_ref, method_name=id_method)
    else:
        plugin_id = hashlib.sha256(
            json.dumps(get_schema_dict(func), sort_keys=True).encode()
        ).hexdigest()[:32]

    precheck_func = None
    if precheck_str:
        precheck_instance = import_from_string(precheck_str)
        precheck_func = get_func(precheck_instance, precheck_method)
    elif precheck_method:
        precheck_func = get_func(instance, precheck_method)

    return wrap_in_fastapi(
        func=func,
        plugin_id=plugin_id,
        precheck_func=precheck_func,
        invoke_with_sealed_dag_node_settings_v2=invoke_with_sealed_dag_node_settings_v2,
    )
