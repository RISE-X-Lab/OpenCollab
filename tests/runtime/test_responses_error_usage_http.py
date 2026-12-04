"""Real SDK and Session accounting for reported Responses failure costs."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm import client as client_module
from opencollab.adapters.llm import retry
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.errors import TransientProviderError
from opencollab.adapters.llm.responses_errors import (
    ResponsesProtocolError,
    ResponsesTerminalEventError,
    ResponsesTransientEventError,
)
from opencollab.adapters.llm.responses_provider import _wait_for_transport
from opencollab.adapters.storage import SessionStore
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.adapters.trace import Tracer
from opencollab.application.event_bus import EventBus
from opencollab.application.run_control import RunControl
from opencollab.application.session_run import GenerationTimeoutError
from opencollab.application.structured_output import StructuredOutputTool
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.domain.session import SessionPhase
from tests.runtime.test_async_compaction import history
from tests.support.environment_test_support import local_environment_factory as local_environment_factory
from tests.support.provider_sdk_http import http_response, install_sdk_transport, provider_http
from tests.support.responses_provider_test_support import function_item, message_item

KNOWN_USAGE = {
    "input_tokens": 30, "output_tokens": 7, "total_tokens": 37,
    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}
STRUCTURED_SCHEMA = {
    "type": "object", "properties": {"answer": {"type": "integer"}},
    "required": ["answer"], "additionalProperties": False,
}

def _response(body, spec):
    kind = spec.get("kind", "answer")
    items = [] if kind in {"filter", "empty", "failed"} else [message_item(spec.get("text", "ok"))]
    if "function_arguments" in spec:
        items = [function_item("call_usage", "structured_output", spec["function_arguments"])]
    return {
        "id": "resp_usage_test", "object": "response", "created_at": 1,
        "model": spec.get("provider_model", body["model"]),
        "instructions": body.get("instructions"),
        "status": "incomplete" if kind == "filter" else "failed" if kind == "failed" else "completed",
        "error": spec.get("error", {"code": "server_error", "message": "An internal server error occurred."})
        if kind == "failed" else None,
        "incomplete_details": {"reason": "content_filter"} if kind == "filter" else None,
        "output": spec.get("output", items), "usage": spec.get("usage", KNOWN_USAGE),
    }

def _payload(body, spec):
    response = _response(body, spec)
    if not body["stream"]:
        return "application/json", json.dumps(response).encode()
    events = [{"type": "response.output_item.done", "sequence_number": i,
               "output_index": i, "item": item} for i, item in enumerate(response["output"])]
    terminal = {"completed": "response.completed", "failed": "response.failed", "incomplete": "response.incomplete"}
    events.append({"type": terminal[response["status"]], "sequence_number": len(events), "response": response})
    return "text/event-stream", "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()

@pytest.fixture
def local_responses_server():
    servers = []

    def start(specs):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                spec = specs[min(len(requests) - 1, len(specs) - 1)]
                content_type, payload = _payload(body, spec)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}/v1", requests

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()

@pytest.fixture
def usage_log(monkeypatch, tmp_path):
    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(path))
    monkeypatch.delenv("OPENCOLLAB_EXTERNAL_PROVIDER_ISOLATION", raising=False)
    monkeypatch.setattr(retry, "extract_retry_after_seconds", lambda _error: 0.0)
    monkeypatch.setattr(retry.random, "uniform", lambda _lo, _hi: 0.0)
    return path

def _records(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]

@pytest.fixture
def trajectory(tmp_path):
    tracer = Tracer("error-usage", str(tmp_path / "trace"))
    try:
        yield tracer
    finally:
        tracer.close()

def _llm_records(tracer):
    tracer.flush()
    return [record for record in _records(tracer.path) if record["type"] == "llm_call"]

def _client(model, base_url, *, retries=0):
    return LLMClient(
        model=model, wire_protocol="responses", api_key="controlled-local",  # pragma: allowlist secret
        base_url=base_url, max_retries=retries, context_window=40000,
        first_event_timeout=None, request_timeout=None,
    )

def _agent(model="gpt-4o"):
    return Agent(name="reader", system_prompt="Reply briefly", model=model, wire_protocol="responses")

async def test_ordinary_success_usage_is_charged_once(
    local_environment_factory, local_responses_server, usage_log, trajectory,
):
    base_url, requests = local_responses_server([{}])
    async with _client("gpt-4o", base_url) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client, tracer=trajectory)
        await session.add_user_message("Give a short answer")
        assert await session.run_loop() == "ok"
    assert session.phase is SessionPhase.DONE
    assert session.used_tokens == 37
    assert session.state.context_tokens == 30
    assert len(requests) == 1
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["usage"]["total_tokens"] == 37
    assert records[0]["usage"]["raw_usage"] == KNOWN_USAGE
    calls = _llm_records(trajectory)
    assert len(calls) == 1
    assert calls[0]["payload"]["usage"]["total_tokens"] == 37
    assert "status" not in calls[0]["payload"]

@pytest.mark.parametrize("model", ["gpt-4o", "o1-pro"])
@pytest.mark.parametrize("kind", ["filter", "failed"])
async def test_reported_terminal_error_usage_reaches_session_and_ledger(
    local_environment_factory,
    model, kind, local_responses_server, usage_log, trajectory,
):
    reported = {
        **KNOWN_USAGE, "input_tokens_details": {"cached_tokens": 5},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    provider_model = f"{model}-provider-revision"
    base_url, requests = local_responses_server([{"kind": kind, "usage": reported, "provider_model": provider_model}])
    async with _client(model, base_url) as client:
        session = build_session(
            env=local_environment_factory(),
            agent=_agent(model), llm=client, tracer=trajectory, aid=7)
        await session.add_user_message("Give a short answer")
        with pytest.raises(ResponsesProtocolError) as captured:
            await session.run_loop()
    assert session.phase is SessionPhase.ERROR
    assert session.used_tokens == 37
    assert len(requests) == 1
    assert requests[0]["stream"] is (model == "gpt-4o")
    if kind == "failed":
        assert captured.value.code == "server_error"
    else:
        assert "content_filter" in str(captured.value)
    assert getattr(captured.value, "provider_model", None) == provider_model
    assert captured.value.usage.raw_usage == reported
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["usage"]["total_tokens"] == 37
    assert records[0]["usage"]["estimated"] is False
    calls = _llm_records(trajectory)
    assert len(calls) == 1
    payload = calls[0]["payload"]
    assert payload["status"] == "error"
    assert payload["error"] == {"type": type(captured.value).__name__, "message": str(captured.value)}
    assert payload["purpose"] == "completion"
    assert (payload["aid"], payload["session_step"], payload["model"]) == (7, 1, model)
    assert payload["provider_model"] == provider_model
    assert payload["wire_protocol"] == "responses"
    assert payload["usage"] == {
        "input_tokens": 30, "output_tokens": 7, "total_tokens": 37,
        "cache_read_tokens": 5, "cache_creation_tokens": None, "uncached_input_tokens": None,
        "estimated": False, "reasoning_tokens": 2, "raw_usage": reported,
    }
    assert calls[0]["metrics"]["tokens"] == 37

@pytest.mark.parametrize("kind", ["filter", "failed"])
async def test_terminal_error_without_model_keeps_provider_identity_unknown(monkeypatch, usage_log, kind):
    def respond(request):
        content_type, body = _payload(json.loads(request.content), {"kind": kind, "provider_model": None})
        return http_response(request, 200, headers={"content-type": content_type}, content=body)

    install_sdk_transport(monkeypatch, "openai", respond)
    async with _client("gpt-4o", "https://fixture.invalid/v1") as client:
        with pytest.raises(ResponsesProtocolError) as captured:
            await client.complete([{"role": "user", "content": "Report the measurement."}])
    assert getattr(captured.value, "provider_model", None) is None
    assert captured.value.usage.total_tokens == 37

@pytest.mark.parametrize("model", ["gpt-4o", "o1-pro"])
async def test_invalid_function_json_retains_terminal_usage(model, local_responses_server, usage_log):
    base_url, requests = local_responses_server([{"function_arguments": '{"answer":4'}])
    async with _client(model, base_url, retries=1) as client:
        with pytest.raises(ResponsesProtocolError, match="invalid JSON") as captured:
            await client.complete(
                [{"role": "user", "content": "Return answer four"}],
                tools=[StructuredOutputTool(STRUCTURED_SCHEMA).to_openai_schema()],
            )
    assert len(requests) == 1
    assert requests[0]["stream"] is (model == "gpt-4o")
    assert requests[0]["tools"][0]["name"] == "structured_output"
    assert captured.value.usage.raw_usage == KNOWN_USAGE
    assert captured.value.usage.total_tokens == 37
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error"]["type"] == "ResponsesProtocolError"
    assert records[0]["usage"]["total_tokens"] == 37
    assert records[0]["usage"]["estimated"] is False

@pytest.mark.parametrize("model", ["gpt-4o", "o1-pro"])
@pytest.mark.parametrize("malformed", [False, True])
async def test_public_structured_correction_accounts_for_every_request(
    model, malformed, local_responses_server, usage_log, tmp_path,
):
    specs = [{"function_arguments": '{"answer":4' if malformed else '{"answer":4}'}]
    if malformed:
        specs.append({"function_arguments": '{"answer":4}', "usage": {
            "input_tokens": 20, "output_tokens": 3, "total_tokens": 23,
        }})
    base_url, requests = local_responses_server(specs)
    snapshots = []

    async def flow(ctx, _args):
        value = await ctx.agent("Return answer four", schema=STRUCTURED_SCHEMA, tools=[])
        snapshots.extend((session.phase, session.used_tokens) for session in ctx.sessions)
        return {"value": value, "tokens_spent": ctx.tokens_spent()}

    artifacts = tmp_path / "artifacts"
    client = OpenCollab(
        tmp_path, provider="openai", model=model,
        api_key="controlled-local",  # pragma: allowlist secret
        base_url=base_url, config={"wire_protocol": "responses", "llm_max_retries": 0},
    )
    result = await client.workflow(
        flow, artifacts=artifacts, trace=False, budget=10_000, max_steps=4,
        concurrency=1, limit_mode="explicit",
    )
    expected_tokens = 60 if malformed else 37
    assert result.status == "completed"
    assert result.output == {"value": {"answer": 4}, "tokens_spent": expected_tokens}
    assert result.tokens == expected_tokens
    assert len(requests) == (2 if malformed else 1)
    assert all(request["stream"] is (model == "gpt-4o") for request in requests)
    assert all(request["tools"][0]["name"] == "structured_output" for request in requests)
    assert snapshots == (
        [(SessionPhase.ERROR, 37), (SessionPhase.STOPPED, 23)]
        if malformed else [(SessionPhase.STOPPED, 37)]
    )
    persisted = json.loads((artifacts / "workflow.json").read_text())
    assert persisted["tokens_spent"] == expected_tokens
    records = _records(usage_log)
    assert [record["status"] for record in records] == (["error", "success"] if malformed else ["success"])
    assert [record["usage"]["total_tokens"] for record in records] == ([37, 23] if malformed else [37])
    assert all(record["usage"]["estimated"] is False for record in records)

@pytest.mark.parametrize("model", ["gpt-4o", "o1-pro"])
@pytest.mark.parametrize("first_kind", ["empty", "failed"])
@pytest.mark.parametrize("recover", [False, True])
async def test_retry_usage_is_charged_once_with_final_request_context(
    local_environment_factory,
    model, first_kind, recover, local_responses_server, usage_log,
):
    specs = [{"kind": first_kind}, {"kind": "answer" if recover else first_kind}]
    base_url, requests = local_responses_server(specs)
    async with _client(model, base_url, retries=1) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(model), llm=client)
        await session.add_user_message("Give a short answer")
        if recover:
            assert await session.run_loop() == "ok"
            assert session.phase is SessionPhase.DONE
            assert session.state.context_tokens == 30
        else:
            with pytest.raises(ResponsesProtocolError):
                await session.run_loop()
            assert session.phase is SessionPhase.ERROR
    assert len(requests) == 2
    assert session.used_tokens == 74
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["status"] == ("success" if recover else "error")
    assert records[0]["usage"]["input_tokens"] == 60
    assert records[0]["usage"]["output_tokens"] == 14
    assert records[0]["usage"]["total_tokens"] == 74
    assert records[0]["usage"]["raw_usage"]["attempts"] == [KNOWN_USAGE, KNOWN_USAGE]

@pytest.mark.parametrize(("code", "message", "retries", "attempts", "error_status"), [
    ("upstream_timeout", "Upstream inference request timeout", 1, 2, None),
    ("upstream_timeout", "Upstream inference request timeout", 0, 1, 504),
    ("stream_interrupted", "upstream stream was interrupted before it finished", 1, 2, None),
    ("stream_truncated", "upstream stream ended before the response was complete", 1, 2, None),
    ("server_is_overloaded", "backend is overloaded or unavailable; retry shortly", 1, 2, None),
    ("invalid_prompt", "The prompt's timeout option is not supported", 1, 1, None),
    ("unknown_failure", "Unrecognized provider failure", 1, 1, None),
])
async def test_responses_stream_retries_transient_gateway_events(
    local_environment_factory, local_responses_server, usage_log, code, message, retries, attempts, error_status,
):
    base_url, requests = local_responses_server([
        {"kind": "failed", "error": {"code": code, "message": message}},
        {"text": "The result is 42."},
    ])
    recovers = attempts > 1
    async with _client("gpt-4o", base_url, retries=retries) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client)
        await session.add_user_message("Give a short answer")
        if recovers:
            assert await session.run_loop() == "The result is 42."
        else:
            with pytest.raises(ResponsesTerminalEventError) as captured:
                await session.run_loop()
            assert captured.value.code == code
            assert captured.value.status_code == error_status
    assert all(request["stream"] for request in requests)
    assert len(requests) == attempts
    assert session.phase is (SessionPhase.DONE if recovers else SessionPhase.ERROR)
    assert session.used_tokens == 37 * attempts
    record, = _records(usage_log)
    assert record["status"] == ("success" if recovers else "error")
    assert record["usage"]["total_tokens"] == session.used_tokens

async def test_retry_cost_can_exhaust_session_budget(local_environment_factory, local_responses_server, usage_log):
    usage = {**KNOWN_USAGE, "input_tokens": 600, "output_tokens": 300, "total_tokens": 900}
    base_url, requests = local_responses_server([{"kind": "empty", "usage": usage}, {"usage": usage}])
    async with _client("gpt-4o", base_url, retries=1) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client, max_budget_tokens=1200)
        await session.add_user_message("Give a short answer")
        await session.run_loop()
    assert len(requests) == 2
    assert session.phase is SessionPhase.STOPPED
    assert session.used_tokens == 1800
    assert session.state.context_tokens == 600
    assert "budget exceeded after model call" in session.state.terminal_reason
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["usage"]["total_tokens"] == 1800

@pytest.mark.parametrize("recover", [False, True])
async def test_unknown_failure_usage_is_retained_as_unknown(
    local_environment_factory, recover, local_responses_server, usage_log, trajectory,
):
    specs = [{"kind": "empty" if recover else "filter", "usage": None}]
    if recover:
        specs.append({})
    base_url, requests = local_responses_server(specs)
    async with _client("gpt-4o", base_url, retries=int(recover)) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client, tracer=trajectory)
        await session.add_user_message("Give a short answer")
        if recover:
            assert await session.run_loop() == "ok"
        else:
            with pytest.raises(ResponsesProtocolError):
                await session.run_loop()
    assert len(requests) == (2 if recover else 1)
    assert session.used_tokens == (37 if recover else 0)
    record = _records(usage_log)[0]
    assert record["usage"]["estimated"] is True
    assert record["usage"]["cached_input_tokens"] is None
    assert record["usage"]["cost_usd"] is None
    if recover:
        assert record["usage"]["raw_usage"]["attempts"] == [None, KNOWN_USAGE]
    assert len(_llm_records(trajectory)) == int(recover)

@pytest.mark.parametrize("reported", [{"input_tokens": 30}, {"input_tokens": 30, "output_tokens": 0}])
async def test_partial_and_zero_failure_counts_use_only_reported_tokens(
    local_environment_factory, reported, local_responses_server, usage_log,
):
    base_url, _requests = local_responses_server([{"kind": "filter", "usage": reported}])
    async with _client("gpt-4o", base_url) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client)
        await session.add_user_message("Give a short answer")
        with pytest.raises(ResponsesProtocolError):
            await session.run_loop()
    assert session.used_tokens == 30
    record = _records(usage_log)[0]
    assert record["usage"]["raw_usage"] == reported
    assert record["usage"]["output_tokens"] == 0
    assert record["usage"]["estimated"] is ("output_tokens" not in reported)


@pytest.mark.parametrize(("mode", "reported", "counts"), [
    ("answer", {"input_tokens": 30, "total_tokens": 37}, (30, 7, 0)),
    ("answer", {"input_tokens": 30, "output_tokens": 7, "total_tokens": 41}, (30, 7, 4)),
    ("answer", {"total_tokens": 37}, (0, 0, 37)),
    ("failure", {"input_tokens": 30, "total_tokens": 37}, (30, 7, 0)),
    ("failure", {"output_tokens": 7, "total_tokens": 37}, (30, 7, 0)),
    ("failure", {"total_tokens": 37}, (0, 0, 37)),
    ("retry", {"total_tokens": 37}, (30, 7, 37)),
])
async def test_reported_total_survives_partial_usage(
    local_environment_factory, local_responses_server, usage_log, tmp_path, mode, reported, counts,
):
    inputs, outputs, unallocated = counts
    expected_total = sum(counts)
    specs = [{"kind": "answer" if mode == "answer" else "failed", "usage": reported}]
    if mode == "retry":
        specs.append({})
    base_url, requests = local_responses_server(specs)
    events = []
    snapshot_path = tmp_path / "session.json"
    async with _client("gpt-4o", base_url, retries=int(mode == "retry")) as client:
        session = build_session(
            env=local_environment_factory(), agent=_agent(), llm=client,
            auto_save_path=str(snapshot_path), run_control=RunControl(on_event=events.append),
        )
        try:
            await session.add_user_message("Give a short answer")
            if mode == "failure":
                with pytest.raises(ResponsesProtocolError):
                    await session.run_loop()
            else:
                assert await session.run_loop() == "ok"
            assert session.used_tokens == expected_total
            if mode == "answer":
                assert session.state.context_tokens > 0
                assert bool(session.runner._context_pressure._weights) is bool(inputs)
        finally:
            await session.aclose()

    assert len(requests) == len(specs)
    saved = OpenCollab.read_session_snapshot(snapshot_path)
    assert saved["session_state"]["used_tokens"] == expected_total
    usage = _records(usage_log)[0]["usage"]
    event, = [entry.data for entry in events if entry.type == "usage"]
    for data in (usage, event):
        assert data["total_tokens"] == expected_total
        assert data["input_tokens"] == inputs
        assert data["output_tokens"] == outputs
        assert data.get("unallocated_tokens", 0) == unallocated
        assert data["estimated"] is bool(unallocated)
    if unallocated:
        assert usage["cost_usd"] is None
    raw_usage = {"attempts": [reported, KNOWN_USAGE]} if mode == "retry" else reported
    assert usage["raw_usage"] == raw_usage


@pytest.mark.parametrize("failed_summary", [False, True])
async def test_summary_attempts_and_answer_are_each_charged_once(
    local_environment_factory,
    failed_summary, local_responses_server, usage_log, trajectory,
):
    specs = [{"kind": "filter"}] if failed_summary else [
        {"kind": "empty"}, {"text": "<summary>Earlier context.</summary>"},
    ]
    specs.append({"text": "answer"})
    base_url, requests = local_responses_server(specs)
    async with _client("gpt-4o", base_url, retries=1) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client, tracer=trajectory)
        session.messages = history()
        assert await session.run_loop() == "answer"
    assert len(requests) == (2 if failed_summary else 3)
    assert "Your task is to create a detailed summary" in requests[0]["input"][-1]["content"]
    assert session.used_tokens == (74 if failed_summary else 111)
    assert session.state.context_tokens == 30
    records = _records(usage_log)
    assert len(records) == 2
    assert [record["usage"]["total_tokens"] for record in records] == ([37, 37] if failed_summary else [74, 37])
    calls = _llm_records(trajectory)
    assert len(calls) == 2
    assert sum(call["payload"]["usage"]["total_tokens"] for call in calls) == session.used_tokens
    assert calls[0]["payload"]["purpose"] == "summary"
    assert calls[0]["payload"]["request_tool_names"] == []
    assert calls[0]["payload"]["request_tool_choice"] is None
    assert calls[0]["payload"].get("status") == ("error" if failed_summary else None)

@pytest.mark.parametrize(("model", "summary_specs", "charged"), [
    ("gpt-4o", [{"kind": "filter"}], 37),
    ("gpt-4o", [{"kind": "failed"}, {"kind": "filter"}], 74),
    ("o1-pro", [{"kind": "filter"}], 37),
    ("gpt-4o", [{"kind": "filter", "usage": None}], 0),
], ids=["stream", "stream-after-retry", "non-stream", "missing-usage"])
async def test_paid_summary_failure_is_saved_before_fallback_answer(
    monkeypatch, tmp_path, usage_log, local_environment_factory, model, summary_specs, charged,
):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handler(request):
        index = len(requests)
        body = json.loads(request.content)
        requests.append(body)
        if index < len(summary_specs):
            spec = summary_specs[index]
        else:
            spec = {"text": "answer"}
            started.set()
            await release.wait()
        content_type, content = _payload(body, spec)
        return http_response(request, 200, headers={"content-type": content_type}, content=content)

    install_sdk_transport(monkeypatch, "openai", handler)
    path = tmp_path / "session.json"
    async with _client(model, "https://offline.invalid/v1", retries=1) as client:
        session = build_session(
            env=local_environment_factory(), agent=_agent(model), llm=client,
            auto_save_path=str(path), max_budget_tokens=26_000,
        )
        session.messages = history()
        session.used_tokens = 250
        session.save(str(path))
        initial_sequence = OpenCollab.read_session_snapshot(path)["_autosave_sequence"]
        turn = asyncio.create_task(session.run_loop())
        try:
            await asyncio.wait_for(started.wait(), 10)
            receipt = OpenCollab.read_session_snapshot(path)
            assert session.used_tokens == receipt["session_state"]["used_tokens"] == 250 + charged
            assert receipt["_autosave_sequence"] == initial_sequence + (len(summary_specs) if charged else 0)
        finally:
            release.set()
            answer = await turn
            await session.aclose()

    assert answer == "answer"
    assert all("Your task is to create a detailed summary" in request["input"][-1]["content"]
               for request in requests[:-1])
    assert len(requests) == len(summary_specs) + 1
    assert [record["usage"]["total_tokens"] for record in _records(usage_log)] == [charged, 37]
    assert OpenCollab.read_session_snapshot(path)["session_state"]["used_tokens"] == 287 + charged

async def _drain(session):
    while session.pending_cleanup_tasks:
        await asyncio.gather(*session.pending_cleanup_tasks, return_exceptions=True)
        await asyncio.sleep(0)

@pytest.mark.parametrize(("summary", "retry_budget", "known_usage", "checkpoint_seconds"), [
    pytest.param(False, 0.0, True, 0.0, id="answer"),
    pytest.param(False, 30.0, True, 0.0, id="answer-shared-time"),
    pytest.param(True, 0.0, True, 0.0, id="summary"),
    pytest.param(True, 30.0, True, 0.0, id="summary-shared-time"),
    pytest.param(False, 0.0, False, 0.0, id="unreported"),
    pytest.param(False, 0.0, True, 0.75, id="checkpoint-within-cooldown"),
    pytest.param(False, 30.0, True, 1.25, id="checkpoint-outlasts-cooldown"),
])
async def test_settled_attempt_usage_is_saved_before_retry(
    monkeypatch, tmp_path, usage_log, local_environment_factory, summary, retry_budget, known_usage, checkpoint_seconds,
):
    sleeping, release = asyncio.Event(), asyncio.Event()
    clock = SimpleNamespace(now=0.0)
    requests, waits = [], []
    append = SessionStore.append_snapshot_delta

    def checkpoint(store, path, **kwargs):
        append(store, path, **kwargs)
        if kwargs["meta"]["session_state"]["used_tokens"] == 287 and not waits:
            clock.now += checkpoint_seconds

    async def sleep(delay):
        waits.append(delay)
        clock.now += delay
        sleeping.set()
        await release.wait()

    monkeypatch.setattr(SessionStore, "append_snapshot_delta", checkpoint)
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(retry, "extract_retry_after_seconds", lambda _error: 1.0)

    async def handler(request):
        body = json.loads(request.content)
        is_summary = "Your task is to create a detailed summary" in body["input"][-1]["content"]
        requests.append("summary" if is_summary else "answer")
        if len(requests) == 1:
            spec = {"kind": "failed"}
            if not known_usage:
                spec["usage"] = None
        else:
            spec = {"text": "<summary>Earlier context.</summary>" if is_summary else "answer"}
        content_type, content = _payload(body, spec)
        return http_response(request, 200, headers={"content-type": content_type}, content=content)

    install_sdk_transport(monkeypatch, "openai", handler)
    path = tmp_path / "session.json"
    async with LLMClient(
        model="gpt-4o", wire_protocol="responses", api_key=tmp_path.name,
        base_url="https://offline.invalid/v1", max_retries=1, context_window=40_000,
        provider_error_time_budget=retry_budget, first_event_timeout=None, request_timeout=None,
    ) as client:
        session = build_session(
            agent=_agent(), env=local_environment_factory(), llm=client,
            auto_save_path=str(path), max_budget_tokens=26_000,
        )
        session.messages = history(summary)
        session.used_tokens = 250
        session.save(str(path))
        initial_sequence = OpenCollab.read_session_snapshot(path)["_autosave_sequence"]
        turn = asyncio.create_task(session.run_loop())
        try:
            await asyncio.wait_for(sleeping.wait(), 10)
            snapshot = OpenCollab.read_session_snapshot(path)
            assert requests == (["summary"] if summary else ["answer"])
            assert session.used_tokens == snapshot["session_state"]["used_tokens"] == (287 if known_usage else 250)
            assert snapshot["_autosave_sequence"] == initial_sequence + (1 if known_usage else 0)
            assert waits == [max(0.0, 1.0 - checkpoint_seconds)]
            assert clock.now == max(1.0, checkpoint_seconds)
        finally:
            release.set()
            answer = await turn
            await session.aclose()

    assert answer == "answer"
    assert requests == (["summary", "summary", "answer"] if summary else ["answer", "answer"])
    expected = 250 + 37 * (len(requests) if known_usage else len(requests) - 1)
    assert OpenCollab.read_session_snapshot(path)["session_state"]["used_tokens"] == expected


@pytest.mark.parametrize("mode", ["live", "restore", "re-export", "legacy", "lower-limit"])
async def test_paid_retry_continues_the_last_step_after_restart(
    monkeypatch, tmp_path, local_environment_factory, usage_log, mode,
):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    current, backup, published = (tmp_path / name for name in ("session.json", "backup.json", "restored.json"))
    waiting, release = asyncio.Event(), asyncio.Event()
    requests = []
    first_answer, next_answer, last_answer = "Orange count verified.", "Pear count verified.", "Both counts verified."
    first_prompt, next_prompt, last_prompt = "Count the oranges.", "Count the pears.", "Confirm both counts."
    specs = [{"text": first_answer}, {"kind": "failed"}, {"text": next_answer}, {"text": last_answer}]

    async def sleep(_delay):
        waiting.set()
        await release.wait()

    def handler(request):
        body = json.loads(request.content)
        content_type, content = _payload(body, specs[len(requests)])
        requests.append(body["input"])
        return http_response(request, 200, headers={"content-type": content_type}, content=content)

    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=sleep))
    install_sdk_transport(monkeypatch, "openai", handler)
    env = local_environment_factory()
    agent = _agent()
    async with _client("gpt-4o", "https://offline.invalid/v1", retries=1) as client:
        source = build_session(
            agent=agent, llm=client, env=env, auto_save_path=str(current),
            max_budget_tokens=26_000, max_steps=2,
        )
        await source.add_user_message(first_prompt)
        assert await source.run_loop() == first_answer
        await source.add_user_message(next_prompt)
        turn = asyncio.create_task(source.run_loop())
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            snapshot = OpenCollab.read_session_snapshot(current)
            state = snapshot["session_state"]
            assert (state["phase"], state["used_tokens"], state["step_count"]) == ("calling_llm", 74, 2)
            if mode == "live":
                release.set()
                assert await turn == next_answer
                assert source.step_count == 2
                assert source.used_tokens == 111
            else:
                if mode == "legacy":
                    state.pop("llm_step_started", None)
                backup.write_text(json.dumps(snapshot))
                turn.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await turn
        finally:
            release.set()
            await asyncio.gather(turn, return_exceptions=True)
            await source.aclose()

    if mode == "live":
        assert [rows[-1]["content"] for rows in requests] == [first_prompt, next_prompt, next_prompt]
        return
    async with _client("gpt-4o", "https://offline.invalid/v1") as client:
        recovered = load_session(
            str(backup), agent=agent, llm=client, env=env, auto_save_path=str(published),
            max_budget_tokens=26_000, max_steps=1 if mode == "lower-limit" else 2,
        )
        try:
            assert recovered.used_tokens == 74
            if mode == "re-export":
                exported = tmp_path / "exported.json"
                recovered.save(str(exported))
                await recovered.aclose()
                recovered = load_session(
                    str(exported), agent=agent, llm=client, env=env, max_budget_tokens=26_000, max_steps=2,
                )
            if mode in {"legacy", "lower-limit"}:
                assert await recovered.run_loop() == ""
                assert recovered.state.terminal_reason == "step limit reached: 2 steps"
                assert [rows[-1]["content"] for rows in requests] == [first_prompt, next_prompt]
                return

            assert await recovered.run_loop() == next_answer
            assert await recovered.run_loop() == next_answer
            assert recovered.step_count == 2
            assert recovered.used_tokens == 111
            recovered.max_steps = 3
            await recovered.add_user_message(last_prompt)
            assert await recovered.run_loop() == last_answer
            assert recovered.step_count == 3
            assert recovered.used_tokens == 148
        finally:
            await recovered.aclose()

    assert [rows[-1]["content"] for rows in requests] == [first_prompt, next_prompt, next_prompt, last_prompt]
    assert [row["usage"]["total_tokens"] for row in _records(usage_log)] == [37] * 4


async def test_completed_tool_checkpoint_requires_a_new_step(
    monkeypatch, tmp_path, local_environment_factory, usage_log,
):
    source_path, backup = tmp_path / "session.json", tmp_path / "backup.json"
    (tmp_path / "count.txt").write_text("42 pears\n")
    env = local_environment_factory(str(tmp_path))
    agent = _agent()
    agent.tools = [FileReadTool()]
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body["input"])
        spec = {"output": [function_item("read_count", "file_read", '{"path":"count.txt"}')]}
        content_type, content = _payload(body, spec if len(requests) == 1 else {"text": "42 pears."})
        return http_response(request, 200, headers={"content-type": content_type}, content=content)

    async def snapshot_step(event):
        if event.type == "step_end" and event.data["step"] == 1:
            source.save(str(backup))

    install_sdk_transport(monkeypatch, "openai", handler)
    async with _client("gpt-4o", "https://offline.invalid/v1") as client:
        source = build_session(
            agent=agent, llm=client, env=env, event_sink=EventBus(snapshot_step),
            auto_save_path=str(source_path), max_budget_tokens=26_000, max_steps=1,
        )
        try:
            await source.add_user_message("Read count.txt and return the count.")
            assert await source.run_loop() == ""
            assert source.state.terminal_reason == "step limit reached: 1 steps"
        finally:
            await source.aclose()

        stopped = load_session(str(backup), agent=agent, llm=client, env=env, max_steps=1)
        resumed = load_session(str(backup), agent=agent, llm=client, env=env, max_steps=2)
        try:
            assert await stopped.run_loop() == ""
            assert stopped.state.terminal_reason == "step limit reached: 1 steps"
            assert len(requests) == 1
            assert await resumed.run_loop() == "42 pears."
            assert resumed.step_count == 2
            result, = [row for row in requests[-1] if row.get("type") == "function_call_output"]
            assert result["call_id"] == "read_count"
            assert "42 pears" in result["output"]
        finally:
            await stopped.aclose()
            await resumed.aclose()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("retry_budget", [0.0, 15.0])
async def test_direct_responses_completion_cancellation_keeps_reported_usage(
    monkeypatch, tmp_path, usage_log, cancel, retry_budget,
):
    started = asyncio.Event()
    interrupted = asyncio.Event()
    release = asyncio.Event()
    requests, reported = [], []
    cancellations = []

    async def handler(request):
        requests.append(request.url.path)
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                interrupted.set()
        content_type, payload = _payload(json.loads(request.content), {"text": "completed response"})
        return http_response(request, 200, headers={"content-type": content_type}, content=payload)

    install_sdk_transport(monkeypatch, "openai", handler)
    oc = OpenCollab(
        tmp_path, model="gpt-4o", provider="openai", api_key=tmp_path.name, base_url="https://offline.invalid/v1",
        config={
            "wire_protocol": "responses",
            "llm_timeout": 8.0,
            "llm_max_retries": 0,
            "provider_error_time_budget": retry_budget,
        },
    )
    async with oc.create_model_client() as client:
        messages = [{"role": "user", "content": "Reply briefly"}]

        async def invoke():
            try:
                return await client.complete(messages, on_usage=reported.append)
            except asyncio.CancelledError as exc:
                cancellations.append((exc.args, exc.usage.total_tokens))
                raise

        call = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(started.wait(), 5)
            if cancel:
                call.cancel("caller moved on")
                await asyncio.wait_for(interrupted.wait(), 5)
            release.set()
            done, _ = await asyncio.wait({call}, timeout=5)
            assert call in done
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                assert (await call).content == "completed response"
        finally:
            release.set()
            await asyncio.gather(call, return_exceptions=True)

    assert requests == ["/v1/responses"]
    assert cancellations == ([(("caller moved on",), 37)] if cancel else [])
    assert [usage.total_tokens for usage in reported] == [37]
    record, = _records(usage_log)
    assert record["status"] == "success"
    assert record["usage"]["total_tokens"] == 37

@pytest.mark.parametrize("stage", ["read", "close"])
@pytest.mark.parametrize("retry_mode", ["count", "time", "external"])
async def test_configured_responses_deadline_covers_terminal_read(
    monkeypatch, tmp_path, usage_log, stage, retry_mode,
):
    monkeypatch.setenv("OPENCOLLAB_LLM_TIMEOUT", "0.75")
    monkeypatch.setenv("OPENCOLLAB_LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET", "0" if retry_mode == "count" else "2")
    if retry_mode == "external":
        monkeypatch.setenv("OPENCOLLAB_EXTERNAL_PROVIDER_ISOLATION", "1")
    http = provider_http("openai")
    requests, interruptions, observed_usage = [], [], []

    class Stream(http.AsyncByteStream):
        def __init__(self, payload):
            self.payload = payload

        async def __aiter__(self):
            if stage == "read":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    interruptions.append("read")
            yield self.payload

        async def aclose(self):
            if stage == "close":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    interruptions.append("close")
                    raise

    def respond(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body["model"]))
        content_type, payload = _payload(body, {"text": "Completed reply."})
        return http.Response(200, headers={"content-type": content_type}, stream=Stream(payload))

    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(tmp_path, model="reader", model_routes={"reader": {
        "model": "gpt-4o", "base_url": "https://offline.invalid/v1",
        "api_key": tmp_path.name, "wire_protocol": "responses",
    }})
    async with client.create_model_client() as model:
        async def complete():
            return await model.complete(
                [{"role": "user", "content": "Reply briefly."}],
                on_usage=lambda usage: observed_usage.append(usage.total_tokens),
            )

        if stage == "read":
            with pytest.raises(
                (ResponsesProtocolError, TransientProviderError),
                match="Responses .*deadline|Responses request timeout",
            ) as error:
                await asyncio.wait_for(complete(), 5)
            assert error.value.usage.total_tokens == 37
        else:
            assert (await asyncio.wait_for(complete(), 5)).content == "Completed reply."

    assert interruptions == [stage]
    assert requests == [("/v1/responses", "gpt-4o")]
    assert observed_usage == [37]
    record, = _records(usage_log)
    assert record["status"] == ("error" if stage == "read" else "success")
    assert record["usage"]["total_tokens"] == 37

async def test_completed_transport_reports_simultaneous_caller_cancellation():
    interruptions = []

    async def transport():
        call.cancel("caller moved on")
        return "completed"

    call = asyncio.create_task(_wait_for_transport(transport(), None, on_interrupt=interruptions.append))
    assert await call == "completed"
    interruption, = interruptions
    assert isinstance(interruption, asyncio.CancelledError)
    assert interruption.args == ("caller moved on",)

@pytest.mark.parametrize("kind", ["answer", "failed"])
async def test_direct_responses_cancellation_races_with_terminal_result(monkeypatch, tmp_path, usage_log, kind):
    requests, reported, cancellations = [], [], []

    def cancel_after_terminal(_task):
        cancellations.append(caller.cancel("caller moved on"))

    async def handler(request):
        requests.append(request.url.path)
        assert asyncio.current_task() is not caller
        asyncio.current_task().add_done_callback(cancel_after_terminal)
        content_type, payload = _payload(json.loads(request.content), {"kind": kind})
        return http_response(request, 200, headers={"content-type": content_type}, content=payload)

    install_sdk_transport(monkeypatch, "openai", handler)
    async with LLMClient(
        model="gpt-4o", wire_protocol="responses", api_key=tmp_path.name,
        base_url="https://offline.invalid/v1", max_retries=0, request_timeout=8.0,
        first_event_timeout=None, stream_idle_timeout=None,
    ) as client:
        async def invoke():
            try:
                return await client.complete([{"role": "user", "content": "Reply briefly"}], on_usage=reported.append)
            except asyncio.CancelledError as exc:
                assert exc.args == ("caller moved on",)
                assert exc.usage.total_tokens == 37
                if kind == "failed":
                    assert isinstance(exc.__cause__, ResponsesTransientEventError)
                raise

        caller = asyncio.create_task(invoke())
        with pytest.raises(asyncio.CancelledError):
            await caller

    assert cancellations == [True]
    assert requests == ["/v1/responses"]
    assert [usage.total_tokens for usage in reported] == [37]
    record, = _records(usage_log)
    assert record["usage"]["total_tokens"] == 37
    assert record["status"] == ("error" if kind == "failed" else "success")
    if kind == "failed":
        assert record["error"]["type"] == "ResponsesTransientEventError"

@pytest.mark.parametrize("summary", [False, True])
@pytest.mark.parametrize(("trigger", "session_timeout"), [
    pytest.param("cancel", 600, id="cancel-with-deadline"),
    pytest.param("cancel", None, id="cancel-without-deadline"),
    pytest.param("timeout", 0.01, id="timeout"),
])
@pytest.mark.parametrize("kind", ["filter", "answer"])
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_late_sdk_terminal_usage_is_saved_once(
    local_environment_factory,
    monkeypatch, tmp_path, usage_log, summary, trigger, session_timeout, kind, repeat_cancel, trajectory,
):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
        content_type, payload = _payload(json.loads(request.content), {"kind": kind})
        return httpx.Response(200, headers={"content-type": content_type}, content=payload)

    install_sdk_transport(monkeypatch, "openai", handler)
    snapshot_path = tmp_path / "late.json"
    async with _client("gpt-4o", "http://controlled.invalid/v1") as client:
        session = build_session(
            env=local_environment_factory(),
            agent=_agent(), llm=client, llm_timeout=session_timeout,
            auto_save_path=str(snapshot_path), tracer=trajectory,
        )
        if summary:
            session.messages = history()
        else:
            await session.add_user_message("Give a short answer")
        session.state.wind_down_done = True
        session.runner._commit_reserve = session.max_budget_tokens - 30
        turn = asyncio.create_task(session.run_loop())
        try:
            await asyncio.wait_for(started.wait(), 1)
            if trigger == "cancel":
                turn.cancel()
                expected_error = asyncio.CancelledError
            else:
                expected_error = GenerationTimeoutError
            done, _ = await asyncio.wait({turn}, timeout=1)
            assert turn in done
            with pytest.raises(expected_error):
                await turn
            await asyncio.wait_for(cancelled.wait(), 1)
            assert session.used_tokens == 0
            if repeat_cancel:
                cancelled.clear()
                session.runner.pending_cleanup_tasks[0].cancel()
                await asyncio.wait_for(cancelled.wait(), 1)
            original_messages = session.messages.copy()
            release.set()
            await asyncio.wait_for(_drain(session), 1)
            assert session.used_tokens == 37
            assert session.runner.late_provider_usage == (37,)
            assert session.state.budget_reserve_consumed is True
            assert session.messages == original_messages
            assert session.phase is (SessionPhase.STOPPED if trigger == "cancel" else SessionPhase.ERROR)
            snapshot = SessionStore().load_snapshot(str(snapshot_path), session.agent.system_prompt)
            assert snapshot["session_state"]["used_tokens"] == 37
            records = _records(usage_log)
            assert len(records) == 1
            assert records[0]["usage"]["total_tokens"] == 37
            if kind == "filter":
                calls = _llm_records(trajectory)
                assert len(calls) == 1
                payload = calls[0]["payload"]
                assert payload["status"] == "error"
                assert payload["purpose"] == ("summary" if summary else "completion")
                assert payload["late"] is True
                assert payload["usage"]["total_tokens"] == 37
        finally:
            release.set()
            await asyncio.gather(turn, return_exceptions=True)
            await _drain(session)

@pytest.mark.parametrize("trace", [False, True])
async def test_error_trace_preserves_original_exception_and_persisted_usage(
    local_environment_factory, tmp_path, monkeypatch, trace, trajectory,
):
    monkeypatch.delenv("OPENCOLLAB_API_USAGE_LOG", raising=False)
    error = RuntimeError("provider failure with billed usage")
    error.usage = SimpleNamespace(input_tokens=30, output_tokens=7, total_tokens=37, raw_usage=KNOWN_USAGE)
    error.provider_model = "provider-confirmed-model"
    error.transport_timing = {"first_event_s": 0.01}
    failed_calls = []
    log_step = trajectory.log_step

    def fail_error_write(step_type, payload, *args, **kwargs):
        if step_type == "llm_call":
            failed_calls.append(payload)
            raise OSError("trace storage unavailable")
        return log_step(step_type, payload, *args, **kwargs)

    monkeypatch.setattr(trajectory, "log_step", fail_error_write)

    class Provider:
        async def complete(self, **kwargs):
            raise error

    snapshot_path = tmp_path / "error.json"
    session = build_session(
        env=local_environment_factory(),
        agent=_agent(), llm=Provider(), tracer=trajectory if trace else None,
        auto_save_path=str(snapshot_path),
    )
    await session.add_user_message("Give a short answer")
    with pytest.raises(RuntimeError) as captured:
        await session.run_loop()
    assert captured.value is error
    assert session.used_tokens == 37
    snapshot = SessionStore().load_snapshot(str(snapshot_path), session.agent.system_prompt)
    assert snapshot["session_state"]["used_tokens"] == 37
    assert len(failed_calls) == int(trace)
    if trace:
        assert failed_calls[0]["status"] == "error"
        assert failed_calls[0]["provider_model"] == error.provider_model
        assert failed_calls[0]["transport_timing"] == error.transport_timing
        assert failed_calls[0]["usage"]["raw_usage"] == KNOWN_USAGE

async def test_cancellation_during_retry_retains_previous_terminal_usage(
    local_environment_factory,
    monkeypatch, local_responses_server, usage_log,
):
    backoff_started = asyncio.Event()

    def retry_after(_error):
        backoff_started.set()
        return 60.0

    monkeypatch.setattr(retry, "extract_retry_after_seconds", retry_after)
    base_url, requests = local_responses_server([{"kind": "empty"}])
    async with _client("gpt-4o", base_url, retries=1) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client)
        await session.add_user_message("Give a short answer")
        turn = asyncio.create_task(session.run_loop())
        await asyncio.wait_for(backoff_started.wait(), 1)
        assert session.used_tokens == 37
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 1)
        await asyncio.wait_for(_drain(session), 1)
    assert len(requests) == 1
    assert session.used_tokens == 37
    assert session.runner.late_provider_usage == (37,)
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error"]["type"] == "CancelledError"
    assert records[0]["usage"]["total_tokens"] == 37

@pytest.mark.parametrize("trigger", ["cancel", "deadline"])
@pytest.mark.parametrize("retry_time_budget", [0.0, 30.0])
@pytest.mark.parametrize(("stage", "late_kind"), [
    ("headers", "answer"), ("first_event", "answer"), ("close", "answer"), ("close", "failed"),
])
async def test_round_timeout_retains_late_usage_after_retries(
    local_environment_factory, monkeypatch, tmp_path, usage_log, trigger, retry_time_budget, stage, late_kind,
):
    blocked = asyncio.Event()
    sdk_cancelled = asyncio.Event()
    release = asyncio.Event()
    prior_spend = []
    reported_usage = [(21, 10), (28, 13), (42, 11), (47, 15)]
    http = provider_http("openai")

    async def wait_for_release():
        blocked.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                sdk_cancelled.set()

    async def handler(request):
        index = len(prior_spend)
        prior_spend.append(session.used_tokens)
        input_tokens, output_tokens = reported_usage[index]
        kind = "failed" if index < 2 else late_kind if index == 2 else "answer"
        content_type, payload = _payload(json.loads(request.content), {
            "kind": kind,
            "usage": {
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            },
        })
        if index != 2:
            return http_response(request, 200, headers={"content-type": content_type}, content=payload)
        if stage == "headers":
            await wait_for_release()
            return http_response(request, 200, headers={"content-type": content_type}, content=payload)

        class LateStream(http.AsyncByteStream):
            async def __aiter__(self):
                if stage == "first_event":
                    await wait_for_release()
                yield payload

            async def aclose(self):
                if stage == "close":
                    await wait_for_release()

        return http_response(request, 200, headers={"content-type": content_type}, stream=LateStream())

    install_sdk_transport(monkeypatch, "openai", handler)
    snapshot_path = tmp_path / "late-round.json"
    async with LLMClient(
        model="gpt-4o", wire_protocol="responses", api_key="controlled-local",  # pragma: allowlist secret
        base_url="http://controlled.invalid/v1", max_retries=3, request_timeout=10.0,
        provider_error_time_budget=retry_time_budget, context_window=40000,
    ) as client:
        session = build_session(
            env=local_environment_factory(), agent=_agent(), llm=client,
            llm_timeout=0.75 if trigger == "deadline" else 10.0, auto_save_path=str(snapshot_path),
        )
        await session.add_user_message("Give a short answer")
        turn = asyncio.create_task(session.run_loop())
        try:
            await asyncio.wait_for(blocked.wait(), 5)
            if trigger == "cancel":
                turn.cancel()
            expected_error = asyncio.CancelledError if trigger == "cancel" else GenerationTimeoutError
            with pytest.raises(expected_error):
                await asyncio.wait_for(turn, 5)
            await asyncio.wait_for(sdk_cancelled.wait(), 5)
            assert session.used_tokens == 72
            stopped_messages = session.messages.copy()
            owner, = session.runner.pending_cleanup_tasks
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            release.set()
            await asyncio.wait_for(_drain(session), 5)
        finally:
            release.set()
            await asyncio.gather(turn, return_exceptions=True)
            await _drain(session)

    assert prior_spend == [0, 31, 72]
    assert session.messages == stopped_messages
    assert session.phase is (SessionPhase.STOPPED if trigger == "cancel" else SessionPhase.ERROR)
    assert session.used_tokens == 125
    assert session.runner.late_provider_usage == (125,)
    snapshot = SessionStore().load_snapshot(str(snapshot_path), session.agent.system_prompt)
    assert snapshot["session_state"]["used_tokens"] == 125
    record, = _records(usage_log)
    assert record["status"] == ("success" if late_kind == "answer" else "error")
    if late_kind == "failed":
        assert record["error"]["type"] == "CancelledError"
    assert record["transport_timing"]["attempts"] == 3
    assert record["usage"]["total_tokens"] == 125
    assert [attempt["total_tokens"] for attempt in record["usage"]["raw_usage"]["attempts"]] == [31, 41, 53]

@pytest.mark.parametrize("trigger", ["idle", "request", "cancel"])
@pytest.mark.parametrize("retry_time_budget", [0.0, 3.0])
async def test_completed_responses_survives_interrupted_http_close(
    monkeypatch, usage_log, trigger, retry_time_budget,
):
    http = provider_http("openai")
    close_started = asyncio.Event()
    interrupted = []
    caller_cancellations = []
    calls = []

    class SlowClose(http.AsyncByteStream):
        def __init__(self, payload):
            self.payload = payload

        async def __aiter__(self):
            yield self.payload

        async def aclose(self):
            close_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                interrupted.append(True)
                raise

    async def respond(request):
        calls.append(request.url.path)
        spec = {"text": "inventory count 42" if len(calls) == 1 else "replacement answer"}
        content_type, payload = _payload(json.loads(request.content), spec)
        headers = {"content-type": content_type}
        if len(calls) == 1:
            return http.Response(200, headers=headers, stream=SlowClose(payload))
        return http_response(request, 200, headers=headers, content=payload)

    install_sdk_transport(monkeypatch, "openai", respond)
    async with LLMClient(
        model="gpt-4o", wire_protocol="responses", api_key="controlled-local",  # pragma: allowlist secret
        base_url="https://fixture.invalid/v1", max_retries=1,
        request_timeout=0.4 if trigger == "request" else 5,
        stream_idle_timeout=0.15 if trigger == "idle" else 5,
        provider_error_time_budget=retry_time_budget,
    ) as client:
        async def invoke():
            try:
                return await client.complete([{"role": "user", "content": "Count the inventory"}])
            except asyncio.CancelledError as exc:
                caller_cancellations.append((exc.args, exc.usage.total_tokens))
                raise

        call = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(close_started.wait(), 5)
            if trigger == "cancel":
                call.cancel("caller stopped")
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(call, 5)
                assert caller_cancellations == [(("caller stopped",), 37)]
            else:
                reply = await asyncio.wait_for(call, 5)
                assert reply.content == "inventory count 42"
                assert reply.usage.total_tokens == 37
        finally:
            if not call.done():
                call.cancel()
            await asyncio.gather(call, return_exceptions=True)

    assert calls == ["/v1/responses"]
    assert interrupted == [True]
    record, = _records(usage_log)
    assert record["status"] == "success"
    assert record["usage"]["total_tokens"] == 37


@pytest.mark.parametrize("kind", ["filter", "answer"])
async def test_cancellation_during_ledger_write_does_not_duplicate_usage(
    local_environment_factory,
    monkeypatch, local_responses_server, usage_log, kind,
):
    started = threading.Event()
    release = threading.Event()
    original_record = client_module.record_api_usage

    def delayed_record(**kwargs):
        started.set()
        assert release.wait(2)
        original_record(**kwargs)

    monkeypatch.setattr(client_module, "record_api_usage", delayed_record)
    base_url, requests = local_responses_server([{"kind": kind}])
    async with _client("gpt-4o", base_url) as client:
        session = build_session(env=local_environment_factory(), agent=_agent(), llm=client)
        await session.add_user_message("Give a short answer")
        turn = asyncio.create_task(session.run_loop())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turn, 1)
            release.set()
            await asyncio.wait_for(_drain(session), 1)
        finally:
            release.set()
            await asyncio.gather(turn, return_exceptions=True)
            await _drain(session)
    assert len(requests) == 1
    assert session.phase is SessionPhase.STOPPED
    assert session.used_tokens == 37
    assert session.runner.late_provider_usage == (37,)
    records = _records(usage_log)
    assert len(records) == 1
    assert records[0]["status"] == ("success" if kind == "answer" else "error")
    assert records[0]["usage"]["total_tokens"] == 37
