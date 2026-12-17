"""Retry decisions and the wall clock for one admitted completion."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from opencollab.adapters.llm import client as client_module
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.first_token import begin_attempt, recording
from opencollab.adapters.llm.retry import RetryTimeBudget, with_retry
from opencollab.adapters.llm.types import Usage
from tests.runtime.test_llm_first_token_latency import MESSAGES, MODEL, _completion


async def test_retry_timing_identifies_attempts_without_logging_payloads(monkeypatch):
    monkeypatch.setattr("opencollab.adapters.llm.retry.random.uniform", lambda *_: 0)
    attempts = 0

    async def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429, headers={"x-request-id": "first", "Retry-After": "0", "X-Extra": "private-header"},
                json={"error": {"message": "private-body"}},
            )
        return httpx.Response(200, headers={"x-request-id": "second"}, json=_completion().model_dump())

    async with LLMClient(model=MODEL, api_key=__name__) as client:
        await client._openai.close()
        client._openai = openai.AsyncOpenAI(
            api_key=__name__, max_retries=0, base_url="https://test.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        result = await client.complete(MESSAGES)
    timing = result.transport_timing
    assert timing["attempts"] == attempts == 2
    assert timing["request_id"] == "second"
    failure, = timing["failed_attempts"]
    assert failure["attempt"] == 1 and failure["elapsed_s"] >= 0
    assert failure["error_type"] == "RateLimitError"
    assert failure["status_code"] == 429 and failure["request_id"] == "first"
    assert failure["decision"] == "retry_after" and failure["planned_backoff_s"] == 0
    assert "private" not in json.dumps(timing)

@pytest.mark.parametrize(("budget", "retries", "decision"), [(0.1, 3, "time_budget"), (10, 0, "retry_limit")])
async def test_retry_stops_before_unaffordable_sleep(budget, retries, decision):
    async def fail():
        begin_attempt(streamed=False)
        raise TimeoutError("timeout")

    with recording() as timer, pytest.raises(TimeoutError):
        await with_retry(fail, retries, retry_time_budget=RetryTimeBudget(budget))
    failure, = timer.snapshot()["failed_attempts"]
    assert failure["decision"] == decision
    assert failure["planned_backoff_s"] == 0

@pytest.mark.parametrize("during_backoff", [False, True])
async def test_completion_deadline_covers_provider_and_backoff(monkeypatch, during_backoff):
    calls = []
    records = []
    settled = []
    usage = Usage(input_tokens=12, output_tokens=4)

    async def record(**kwargs):
        records.append(kwargs)

    async def create(**kwargs):
        calls.append(kwargs)
        if during_backoff:
            error = TimeoutError("timeout")
            error.usage = usage
            raise error
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            exc.usage = usage
            raise

    monkeypatch.setattr(client_module, "_record_api_usage_async", record)
    async with LLMClient(model=MODEL, api_key=__name__, max_retries=30, completion_timeout=0.05) as client:
        monkeypatch.setattr(client._openai, "chat", SimpleNamespace(completions=SimpleNamespace(create=create)))
        with pytest.raises(asyncio.TimeoutError, match="completion deadline") as caught:
            await asyncio.wait_for(client.complete(MESSAGES, on_usage=settled.append), timeout=2)
    assert len(calls) == len(records) == 1
    assert caught.value.usage.total_tokens == 16
    assert settled == [caught.value.usage]
    assert records[0]["error"] is caught.value
    assert records[0]["transport_timing"]["attempts"] == 1

async def test_completion_timeout_keeps_provider_timeout_and_caller_cancellation_distinct(monkeypatch):
    entered = asyncio.Event()
    failure = asyncio.TimeoutError("transport timed out")

    async def create(**kwargs):
        if not entered.is_set():
            entered.set()
            raise failure
        await asyncio.Event().wait()

    async with LLMClient(model=MODEL, api_key=__name__, max_retries=0, completion_timeout=2) as client:
        monkeypatch.setattr(client._openai, "chat", SimpleNamespace(completions=SimpleNamespace(create=create)))
        with pytest.raises(asyncio.TimeoutError) as caught:
            await client.complete(MESSAGES)
        assert caught.value is failure
        task = asyncio.create_task(client.complete(MESSAGES))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
