"""Customer document text in an exception must not reach the wire or the pod log."""

import json
import logging
import re

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from unstructured_ingest.data_types.file_data import FileData
from unstructured_ingest.error import UnstructuredIngestError

from unstructured_platform_plugins.etl_uvicorn.api_generator import _raised_at, wrap_in_fastapi
from unstructured_platform_plugins.schema import FileDataMeta, NewRecord

SENTINEL = "SENTINEL-FIE571-DOC"
FILE_DATA = {
    "identifier": "id",
    "connector_type": "CON",
    "source_identifiers": {"filename": "n", "fullpath": "n"},
}
CANONICAL_ERROR_TYPES = {
    "timeout",
    "transport",
    "dependency",
    "contract",
    "stale",
    "configuration",
    "internal",
}


class DocumentError(Exception):
    pass


def raises_generic():
    raise DocumentError(f"cannot parse: {SENTINEL}")


async def async_gen_raises_mid_stream():
    if False:  # pragma: no cover - makes this an async generator that fails on first iteration
        yield None
    raise DocumentError(f"cannot parse: {SENTINEL}")


class HostileTracebackError(Exception):
    """A plugin exception whose ``__traceback__`` is not a traceback."""

    @property
    def __traceback__(self):
        return "not a traceback"

    @__traceback__.setter
    def __traceback__(self, value):
        pass


def raises_hostile_traceback():
    raise HostileTracebackError(f"cannot parse: {SENTINEL}")


def raises_ingest_error():
    raise UnstructuredIngestError(f"provider said: {SENTINEL}")


async def async_gen_raises_ingest_error():
    if False:  # pragma: no cover - makes this an async generator that fails on first iteration
        yield None
    raise UnstructuredIngestError(f"provider said: {SENTINEL}")


class Out(BaseModel):
    ok: bool


def bad_filedata_record(file_data: FileData, filedata_meta: FileDataMeta) -> Out:
    """Records a new record whose contents do not fit the declared type, so the response fails."""
    filedata_meta.new_records.append(NewRecord(file_data=file_data, contents=f"text {SENTINEL}"))
    return Out(ok=True)


async def streaming_bad_filedata_record(file_data: FileData, filedata_meta: FileDataMeta):
    filedata_meta.new_records.append(NewRecord(file_data=file_data, contents=f"text {SENTINEL}"))
    yield Out(ok=True)


def bad_record_then_http_exception(file_data: FileData, filedata_meta: FileDataMeta) -> Out:
    filedata_meta.new_records.append(NewRecord(file_data=file_data, contents=f"text {SENTINEL}"))
    raise HTTPException(status_code=422, detail="bad request")


def bad_record_then_ingest_error(file_data: FileData, filedata_meta: FileDataMeta) -> Out:
    filedata_meta.new_records.append(NewRecord(file_data=file_data, contents=f"text {SENTINEL}"))
    raise UnstructuredIngestError("provider rejected the request")


async def async_gen_raises_http_exception():
    if False:  # pragma: no cover - makes this an async generator that fails on first iteration
        yield None
    raise HTTPException(status_code=422, detail=f"bad request: {SENTINEL}")


def raises_http_exception():
    raise HTTPException(status_code=422, detail=f"bad request: {SENTINEL}")


def _invoke(fn) -> dict:
    client = TestClient(wrap_in_fastapi(func=fn, plugin_id="mock_plugin"))
    resp = client.post("/invoke", json={"file_data": FILE_DATA})
    last_line = resp.content.decode().strip().split("\n")[-1]
    return json.loads(last_line)


@pytest.mark.parametrize("fn", [raises_generic, async_gen_raises_mid_stream])
def test_arbitrary_exception_text_stays_off_the_wire(fn):
    body = _invoke(fn)

    assert SENTINEL not in json.dumps(body)
    assert "DocumentError" in body["status_code_text"]
    assert re.search(r"ref [0-9a-f]{12}", body["status_code_text"])
    # A canonical error_type is what lets the controller publish this text instead of
    # replacing it with "reason unknown"; an arbitrary exception is declared "internal".
    assert body["plugin_error"]["error_type"] == "internal"
    assert body["plugin_error"]["error_type"] in CANONICAL_ERROR_TYPES
    assert body["plugin_error"]["error_reason"] == "plugin_invocation_failed"
    # No audience declared: the status code must not decide whose fault it is.
    assert body["plugin_error"]["audience"] is None


def test_raised_at_survives_a_traceback_attribute_that_is_not_a_traceback():
    assert _raised_at(HostileTracebackError("x")) == "unknown"


def test_error_with_raising_traceback_attribute_keeps_the_sanitized_envelope():
    body = _invoke(raises_hostile_traceback)

    assert SENTINEL not in json.dumps(body)
    assert "HostileTracebackError" in body["status_code_text"]
    assert body["plugin_error"]["error_type"] == "internal"


@pytest.mark.parametrize(
    "fn",
    [
        raises_generic,
        async_gen_raises_mid_stream,
        raises_ingest_error,
        async_gen_raises_ingest_error,
        raises_http_exception,
    ],
)
def test_failure_log_carries_no_exception_text_or_traceback(fn, caplog):
    with caplog.at_level(logging.DEBUG):
        body = _invoke(fn)

    assert body["status_code"] >= 400
    for record in caplog.records:
        assert SENTINEL not in record.getMessage()
        assert record.exc_info is None
        assert record.exc_text is None
    assert SENTINEL not in caplog.text


def test_log_and_wire_share_the_reference_id(caplog):
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error"):
        body = _invoke(raises_generic)

    ref = re.search(r"ref ([0-9a-f]{12})", body["status_code_text"]).group(1)
    assert any(ref in r.getMessage() and "DocumentError" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "fn", [raises_generic, async_gen_raises_mid_stream, raises_ingest_error, raises_http_exception]
)
def test_failure_log_names_the_raising_frame(fn, caplog):
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error"):
        _invoke(fn)

    assert any(
        "test_content_free_failures.py:" in r.getMessage()
        and f" in {fn.__name__}" in r.getMessage()
        for r in caplog.records
    )


def test_streaming_ingest_error_keeps_its_own_declaration():
    """The plugin-authored text goes out with the plugin's own declaration, not the fallback."""
    body = _invoke(async_gen_raises_ingest_error)

    assert body["status_code_text"] == f"[UnstructuredIngestError] provider said: {SENTINEL}"
    assert body["plugin_error"] is None


@pytest.mark.parametrize("fn", [raises_ingest_error, raises_http_exception])
def test_precheck_log_keeps_the_settings_error_message(fn, caplog):
    """Precheck reads the plugin's own settings, never a document: its message stays in the log."""
    client = TestClient(
        wrap_in_fastapi(func=raises_generic, precheck_func=fn, plugin_id="mock_plugin")
    )
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error"):
        client.get("/precheck")

    assert SENTINEL in caplog.text


@pytest.mark.parametrize("fn", [bad_filedata_record, streaming_bad_filedata_record])
def test_response_validation_failure_stays_content_free(fn, caplog):
    """A record that fails the response model must not re-raise a ValidationError echoing it."""
    with caplog.at_level(logging.DEBUG):
        client = TestClient(wrap_in_fastapi(func=fn, plugin_id="mock_plugin"))
        resp = client.post(
            "/invoke", json={"file_data": {**FILE_DATA, "metadata": {}, "additional_metadata": {}}}
        )

    assert resp.status_code == 200
    body = json.loads(resp.content.decode().strip().split("\n")[-1])
    assert SENTINEL not in resp.text
    assert re.fullmatch(
        r"\[ValidationError\] plugin invocation failed \(ref [0-9a-f]{12}\)",
        body["status_code_text"],
    )
    assert SENTINEL not in caplog.text


def test_unclassified_failure_is_not_declared_retryable():
    assert _invoke(raises_generic)["plugin_error"]["retryable"] is False


@pytest.mark.parametrize("fn", [bad_record_then_http_exception, bad_record_then_ingest_error])
def test_declared_failure_after_a_bad_record_keeps_its_own_text(fn):
    client = TestClient(wrap_in_fastapi(func=fn, plugin_id="mock_plugin"))
    resp = client.post(
        "/invoke", json={"file_data": {**FILE_DATA, "metadata": {}, "additional_metadata": {}}}
    )

    assert resp.status_code == 200
    assert SENTINEL not in resp.text
    assert json.loads(resp.text)["status_code_text"] in (
        "bad request",
        "provider rejected the request",
    )


def test_streaming_http_exception_goes_through_the_generic_path(caplog):
    """A streaming HTTPException loses its detail: the sentinel is off the wire and the log."""
    with caplog.at_level(logging.DEBUG):
        body = _invoke(async_gen_raises_http_exception)

    assert SENTINEL not in json.dumps(body)
    assert "HTTPException" in body["status_code_text"]
    assert body["plugin_error"]["error_type"] == "internal"
    assert SENTINEL not in caplog.text


def bad_usage_then_raise(usage: list) -> Out:
    usage.append({"name": "pages", "value": f"not an int {SENTINEL}"})
    raise DocumentError(f"cannot parse: {SENTINEL}")


async def streaming_bad_usage_then_raise(usage: list):
    usage.append({"name": "pages", "value": f"not an int {SENTINEL}"})
    yield Out(ok=True)


def good_and_bad_usage_then_raise(usage: list) -> Out:
    usage.append({"name": "pages", "value": 3})
    usage.append({"name": "pages", "value": f"not an int {SENTINEL}"})
    raise DocumentError(f"cannot parse: {SENTINEL}")


def test_invalid_usage_does_not_turn_a_failure_into_a_raw_500():
    client = TestClient(wrap_in_fastapi(func=bad_usage_then_raise, plugin_id="mock_plugin"))
    resp = client.post("/invoke", json={"file_data": FILE_DATA})

    assert resp.status_code == 200
    body = resp.json()
    assert SENTINEL not in resp.text
    assert body["usage"] == []
    assert body["plugin_error"]["error_type"] == "internal"


def test_valid_usage_entries_survive_a_failure_that_also_has_an_invalid_one():
    client = TestClient(
        wrap_in_fastapi(func=good_and_bad_usage_then_raise, plugin_id="mock_plugin")
    )
    resp = client.post("/invoke", json={"file_data": FILE_DATA})

    assert SENTINEL not in resp.text
    assert resp.json()["usage"] == [{"name": "pages", "value": 3}]


def test_invalid_usage_in_a_stream_ends_with_a_terminal_failure_record():
    body = _invoke(streaming_bad_usage_then_raise)

    assert SENTINEL not in json.dumps(body)
    assert body["status_code"] >= 400
    assert body["plugin_error"]["error_type"] == "internal"


def raises_with_cause():
    try:
        raise KeyError(f"inner {SENTINEL}")
    except KeyError as inner:
        raise DocumentError(f"outer {SENTINEL}") from inner


def test_raised_at_names_every_frame_and_the_cause_class_but_no_message():
    try:
        raises_with_cause()
    except DocumentError as e:
        located = _raised_at(e)

    assert "raises_with_cause" in located
    assert "test_raised_at_names_every_frame_and_the_cause_class_but_no_message" in located
    assert "caused by KeyError" in located
    assert SENTINEL not in located


def bad_record_then_terminate(file_data: FileData, filedata_meta: FileDataMeta) -> Out:
    filedata_meta.new_records.append(NewRecord(file_data=file_data, contents=f"text {SENTINEL}"))
    filedata_meta.terminate_current = True
    raise DocumentError("stop")


def test_terminate_current_survives_dropped_records():
    client = TestClient(wrap_in_fastapi(func=bad_record_then_terminate, plugin_id="mock_plugin"))
    resp = client.post(
        "/invoke", json={"file_data": {**FILE_DATA, "metadata": {}, "additional_metadata": {}}}
    )

    assert SENTINEL not in resp.text
    assert resp.json()["filedata_meta"]["terminate_current"] is True
