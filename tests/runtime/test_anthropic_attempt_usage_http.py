"""Anthropic Messages usage through the installed SDK and session budget."""

from __future__ import annotations

import json
import threading
from errno import ENOSPC
from types import SimpleNamespace

import anthropic
import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm import retry
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.storage import SessionStore
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.application.run_control import RunControl
from opencollab.bootstrap import build_session
from opencollab.domain.agent import Agent
from opencollab.domain.token_estimation import estimate_request_tokens, estimate_tokens
from tests.support.environment_test_support import local_environment_factory as local_environment_factory
from tests.support.provider_sdk_http import http_response, install_sdk_transport

_MODEL = "claude-sonnet-4-6"
_ANSWER = "The controlled answer."
_CACHED_USAGE = {
    "input_tokens": 8,
    "output_tokens": 3,
    "cache_read_input_tokens": 11,
    "cache_creation_input_tokens": 12,
    "output_tokens_details": {"thinking_tokens": 2},
}
_FINAL_USAGE = {
    "input_tokens": 22,
    "output_tokens": 5,
    "cache_read_input_tokens": 7,
    "cache_creation_input_tokens": 4,
    "output_tokens_details": {"thinking_tokens": 4},
}
_OMITTED = object()


@pytest.fixture
def usage_log(monkeypatch, tmp_path):
    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(path))
    monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", "false")
    return path


def _client(**kwargs):
    return LLMClient(
        provider="anthropic", model=_MODEL,
        api_key="controlled-test",  # pragma: allowlist secret
        base_url="https://controlled.invalid/v1", **kwargs,
    )


def _session(client, env, tools=(), *, run_control=None):
    return build_session(
        env=env, llm=client, max_budget_tokens=4000, run_control=run_control,
        agent=Agent(
            name="worker", system_prompt="Answer directly.", provider="anthropic", model=_MODEL, tools=list(tools),
        ),
    )


def _reply(request, usage, status=200, *, content=None, stop_reason="end_turn"):
    if status == 200:
        body = {
            "id": "msg_usage", "type": "message", "role": "assistant", "model": _MODEL,
            "content": [{"type": "text", "text": _ANSWER}] if content is None else content,
            "stop_reason": stop_reason, "stop_sequence": None,
        }
    else:
        body = {"type": "error", "error": {"type": "overloaded_error", "message": "Controlled error"}}
    if usage is not _OMITTED:
        body["usage"] = usage
    return http_response(request, status, headers={"Retry-After": "0.125"}, json=body)


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
@pytest.mark.parametrize(
    ("usage", "expected_input", "expected_output", "expected_reasoning", "estimated"),
    [
        (_CACHED_USAGE, 31, 3, 2, False),
        ({**_CACHED_USAGE, "input_tokens": 0}, 23, 3, 2, False),
        (_OMITTED, None, None, None, True),
        (None, None, None, None, True),
        ({}, None, None, None, True),
        ({"input_tokens": 0, "output_tokens": 0}, None, None, None, True),
        ({key: value for key, value in _CACHED_USAGE.items() if key != "input_tokens"}, None, 3, 2, True),
        ({"cache_read_input_tokens": 200, "cache_creation_input_tokens": 12, "output_tokens": 3}, 212, 3, None, True),
        ({**_CACHED_USAGE, "input_tokens": "unavailable"}, None, 3, 2, True),
        ({**_CACHED_USAGE, "output_tokens": 2.5}, 31, None, 2, True),
        ({**_CACHED_USAGE, "cache_read_input_tokens": -5}, None, 3, 2, True),
        ({**_CACHED_USAGE, "output_tokens_details": {"thinking_tokens": "unavailable"}}, 31, 3, None, False),
    ],
    ids=[
        "exact", "cache-only-input", "omitted", "null", "empty", "zero-placeholder",
        "missing-uncached", "cache-floor", "invalid-input",
        "fractional-output", "invalid-cache", "invalid-optional-thinking",
    ],
)
async def test_session_accounts_successful_anthropic_reply(
    local_environment_factory, monkeypatch, usage_log,
    usage, expected_input, expected_output, expected_reasoning, estimated,
):
    wire = []

    def handle(request):
        wire.append(json.loads(request.content))
        return _reply(request, usage)

    install_sdk_transport(monkeypatch, "anthropic", handle)
    async with _client(max_retries=0) as client:
        session = _session(client, local_environment_factory())
        await session.add_user_message("Return the available answer.")
        assert await session.run_loop() == _ANSWER

    request, = wire
    assert not request.get("stream", False)
    if expected_input is None:
        messages = [{"role": "system", "content": request["system"]}, *request["messages"]]
        expected_input = estimate_request_tokens(messages, request.get("tools"))
        assert request["max_tokens"] == 4000 - expected_input
    if expected_output is None:
        expected_output = estimate_tokens(_ANSWER)
    assert session.used_tokens == expected_input + expected_output
    assert session.state.context_tokens == expected_input
    record, = map(json.loads, usage_log.read_text().splitlines())
    assert record["status"] == "success"
    assert record["usage"]["input_tokens"] == expected_input
    assert record["usage"]["output_tokens"] == expected_output
    assert record["usage"]["total_tokens"] == session.used_tokens
    assert record["usage"]["estimated"] is estimated
    assert record["usage"]["reasoning_tokens"] == expected_reasoning
    if isinstance(usage, dict) and "cache_read_input_tokens" in usage:
        expected_cache_read = usage["cache_read_input_tokens"]
        assert record["usage"]["cached_input_tokens"] == (expected_cache_read if expected_cache_read >= 0 else None)
        assert record["usage"]["cache_creation_tokens"] == 12


async def test_anthropic_empty_reply_keeps_measured_zero_output(monkeypatch):
    usage = {"input_tokens": 30, "output_tokens": 0}
    install_sdk_transport(monkeypatch, "anthropic", lambda request: _reply(request, usage, content=[]))
    async with _client(max_retries=0) as client:
        response = await client.complete([{"role": "user", "content": "Check the available record."}])

    assert response.content is None
    assert response.usage.total_tokens == 30
    assert response.usage.output_tokens == 0
    assert response.usage.estimated is False


async def test_anthropic_budget_fallback_counts_generated_tool_call_and_native_result(
    local_environment_factory, monkeypatch, tmp_path, usage_log,
):
    requests = []
    arguments = {"path": "sample.txt"}
    (tmp_path / arguments["path"]).write_text(
        "Previously reviewed physical item 42, supported by tool evidence.\n" * 30
    )
    baseline = "Keep the baseline record in the report."

    def handle(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            usage = {key: value for key, value in _CACHED_USAGE.items() if key != "output_tokens"}
            return _reply(request, usage, content=[
                {"id": "tool_read", "type": "tool_use", "name": "file_read", "input": arguments},
            ], stop_reason="tool_use")
        return _reply(request, {"cache_read_input_tokens": 11, "cache_creation_input_tokens": 12})

    install_sdk_transport(monkeypatch, "anthropic", handle)
    async with _client(max_retries=0) as client:
        session = _session(
            client, local_environment_factory(str(tmp_path)), [FileReadTool()],
            run_control=RunControl(history_trigger_tokens=1300),
        )
        session.messages = [
            {"role": "system", "content": "Answer directly."},
            {"role": "user", "content": (baseline + " ") * 14},
            {"role": "assistant", "content": "The baseline record is noted. " * 10},
        ]
        await session.add_user_message("Read sample.txt before answering. " * 11)
        assert await session.run_loop() == _ANSWER

    _, second = requests
    assert baseline in json.dumps(second)
    tool_result, = (
        block
        for message in second["messages"] if isinstance(message["content"], list)
        for block in message["content"] if block["type"] == "tool_result"
    )
    assert tool_result["tool_use_id"] == "tool_read"
    assert "tool evidence" in tool_result["content"]
    messages = [{"role": "system", "content": second["system"]}, *second["messages"]]
    first_output = estimate_tokens("file_read" + json.dumps(arguments))
    second_input = estimate_request_tokens(messages, second["tools"])
    second_output = estimate_tokens(_ANSWER)
    assert second["max_tokens"] == 4000 - 31 - first_output - second_input
    assert session.used_tokens == 31 + first_output + second_input + second_output
    first_record, second_record = map(json.loads, usage_log.read_text().splitlines())
    assert first_record["usage"]["output_tokens"] == first_output
    assert second_record["usage"]["input_tokens"] == second_input
    assert second_record["usage"]["output_tokens"] == second_output
    assert second_record["usage"]["cached_input_tokens"] == 11


@pytest.mark.parametrize(
    ("first_usage", "last_status", "time_budget", "prepaid", "total"),
    [
        (_CACHED_USAGE, 200, 0.75, 34, 72),
        (_CACHED_USAGE, 529, 0.75, 34, 72),
        (_CACHED_USAGE, 200, 0.05, 34, 34),
        (_OMITTED, 200, 0.75, 0, 38),
        ({"input_tokens": 23, "output_tokens": 2.5}, 529, 0.75, 23, 61),
    ],
    ids=["success", "exhausted", "time-budget", "no-first-receipt", "partial-first-receipt"],
)
async def test_anthropic_retry_accounts_gateway_usage_before_the_next_attempt(
    local_environment_factory, monkeypatch, usage_log,
    first_usage, last_status, time_budget, prepaid, total,
):
    wire, delays = [], []

    def handle(request):
        wire.append(json.loads(request.content))
        if len(wire) == 1:
            return _reply(request, first_usage, 529)
        return _reply(request, _FINAL_USAGE, last_status)

    async def record_delay(seconds):
        assert session.used_tokens == prepaid
        delays.append(seconds)

    install_sdk_transport(monkeypatch, "anthropic", handle)
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=record_delay))
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(retry, "RETRY_JITTER_MAX_SECONDS", 0)
    async with _client(max_retries=1, provider_error_time_budget=time_budget) as client:
        session = _session(client, local_environment_factory())
        await session.add_user_message("Return the available answer.")
        retries = time_budget > 0.125
        success = retries and last_status == 200
        if success:
            assert await session.run_loop() == _ANSWER
            assert session.state.context_tokens == 33
        else:
            with pytest.raises(anthropic.OverloadedError) as captured:
                await session.run_loop()
            assert captured.value.status_code == 529
            assert captured.value.body["error"]["message"] == "Controlled error"
            assert captured.value.usage.total_tokens == total

    assert session.used_tokens == total
    assert delays == ([0.125] if retries else [])
    assert len(wire) == 1 + int(retries)
    if retries:
        assert wire[1]["max_tokens"] == wire[0]["max_tokens"] - prepaid
    record, = map(json.loads, usage_log.read_text().splitlines())
    assert record["status"] == ("success" if success else "error")
    assert record["usage"]["total_tokens"] == total
    assert record["usage"]["estimated"] is (prepaid != 34)
    raw = record["usage"]["raw_usage"]
    if retries:
        first, last = raw["attempts"]
        if first_usage is _OMITTED:
            assert first is None
        else:
            assert first["input_tokens"] == first_usage["input_tokens"]
        assert last == _FINAL_USAGE
    else:
        assert raw == _CACHED_USAGE


@pytest.mark.parametrize("failed_checkpoint", ["retry", "preceding"])
@pytest.mark.parametrize("storage_kind", ["journal", "snapshot"])
async def test_anthropic_retry_waits_for_a_successful_usage_checkpoint(
    local_environment_factory, monkeypatch, tmp_path, usage_log, failed_checkpoint, storage_kind,
):
    snapshot_path = tmp_path / "snapshot.json"
    storage_error = OSError(ENOSPC, "Disk is full")
    requests, checkpoint_tokens = [], []
    release_preceding = threading.Event()
    failed_at = 34 if failed_checkpoint == "retry" else 0
    armed = False
    append = SessionStore.append_snapshot_delta
    backing_store = SessionStore()

    def fail_first_usage_checkpoint(meta):
        used = meta["session_state"]["used_tokens"]
        if armed and used == failed_at and not checkpoint_tokens:
            checkpoint_tokens.append(used)
            if failed_checkpoint == "preceding":
                assert release_preceding.wait(3)
            raise storage_error

    def append_with_fault(store, path, **kwargs):
        fail_first_usage_checkpoint(kwargs["meta"])
        return append(store, path, **kwargs)

    class SnapshotStore:
        load_messages = staticmethod(backing_store.load_messages)
        save_manifest = staticmethod(backing_store.save_manifest)

        def save(self, path, messages, *, meta=None):
            fail_first_usage_checkpoint(meta)
            backing_store.save(path, messages, meta=meta)

    def handle(request):
        requests.append(request.url.path)
        if len(requests) == 1:
            return _reply(request, _CACHED_USAGE, 529)
        assert OpenCollab.read_session_snapshot(snapshot_path)["session_state"]["used_tokens"] == 34
        return _reply(request, _FINAL_USAGE)

    if storage_kind == "journal":
        monkeypatch.setattr(SessionStore, "append_snapshot_delta", append_with_fault)
    monkeypatch.setattr(retry, "RETRY_JITTER_MAX_SECONDS", 0)
    install_sdk_transport(monkeypatch, "anthropic", handle)

    async with _client(max_retries=1, provider_error_time_budget=1) as client:
        session = build_session(
            env=local_environment_factory(), llm=client, auto_save_path=str(snapshot_path),
            store=backing_store if storage_kind == "journal" else SnapshotStore(),
            agent=Agent(name="worker", system_prompt="Answer directly.", provider="anthropic", model=_MODEL),
        )
        session.save(str(snapshot_path))
        armed = True
        subscriber = session._auto_save_subscriber
        enqueue = subscriber.enqueue_with_result

        def enqueue_and_release_preceding():
            owner = enqueue()
            if session.used_tokens == 34:
                release_preceding.set()
            return owner

        monkeypatch.setattr(subscriber, "enqueue_with_result", enqueue_and_release_preceding)
        await session.add_user_message("Return the available answer.")
        try:
            if failed_checkpoint == "retry":
                with pytest.raises(RuntimeError, match="provider retry usage could not be persisted") as captured:
                    await session.run_loop()
                assert captured.value.__cause__ is storage_error
                assert captured.value.usage.total_tokens == 34
            else:
                assert await session.run_loop() == _ANSWER
        finally:
            release_preceding.set()
            await session.aclose()

    retry_failed = failed_checkpoint == "retry"
    attempts = 1 if retry_failed else 2
    expected_total = 34 if retry_failed else 72
    assert len(requests) == attempts
    assert checkpoint_tokens == [failed_at]
    assert storage_error in session.persistence_errors
    assert session.used_tokens == expected_total
    snapshot = OpenCollab.read_session_snapshot(snapshot_path)
    assert snapshot["session_state"]["used_tokens"] == expected_total
    record, = map(json.loads, usage_log.read_text().splitlines())
    assert record["status"] == ("error" if retry_failed else "success")
    assert record["transport_timing"]["attempts"] == attempts
    assert record["usage"]["total_tokens"] == expected_total
