from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.application.workflow import WorkflowBudgetExceeded
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["agent", "agent_run"])
@pytest.mark.parametrize("first_tokens", [5_000, 15_000, 20_000, 21_000])
async def test_queued_call_uses_budget_after_prior_usage_lands(tmp_path, method, first_tokens):
    started, release = asyncio.Event(), asyncio.Event()
    contexts, call_starts, grants = [], [], []

    class Model:
        async def complete(self, messages, **kwargs):
            ctx = contexts[0]
            call_starts.append(ctx.tokens_spent())
            grants.append(ctx.sessions[-1].max_budget_tokens)
            if len(call_starts) == 1:
                started.set()
                await release.wait()
                return LLMResponse(content="first answer", usage=Usage(first_tokens - 10, 10))
            return LLMResponse(content="second answer", usage=Usage(5, 10))

    async def flow(ctx, _args):
        contexts.append(ctx)
        run = getattr(ctx, method)
        tasks = [asyncio.create_task(run("first", label="first", budget=10_000, tools=[]))]

        async def wait_for_reservations():
            while len(ctx.budget._leases) < 2:
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(started.wait(), 10)
            tasks.append(asyncio.create_task(run("second", label="second", budget=10_000, tools=[])))
            await asyncio.wait_for(wait_for_reservations(), 10)
            assert len(ctx.sessions) == 1
            assert ctx.tokens_remaining() == 0
            release.set()
            values = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
            if first_tokens >= 20_000:
                assert isinstance(values[1], WorkflowBudgetExceeded)
            elif method == "agent_run":
                assert values[1].status == "completed"
                assert values[1].hard_budget_tokens == min(10_000, 20_000 - first_tokens)
            else:
                assert values[1] == "second answer"
            return "finished"
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await ctx.wait_for_pending_cleanup()

    result = await OpenCollab(
        tmp_path, model="test-model", config={"max_output_tokens": 128},
    ).workflow(flow, llm=Model(), budget=20_000, concurrency=1, trace=False, limit_mode="explicit")

    assert result.status == "completed", result.reason
    expected_calls = 1 if first_tokens >= 20_000 else 2
    assert call_starts == ([0] if expected_calls == 1 else [0, first_tokens])
    assert grants == ([10_000] if expected_calls == 1 else [10_000, min(10_000, 20_000 - first_tokens)])
    assert result.tokens == first_tokens + (15 if expected_calls == 2 else 0)
    ctx = contexts[0]
    assert len(ctx.sessions) == expected_calls
    assert ctx.tokens_remaining() == 20_000 - result.tokens
    assert ctx.budget._leases == []
    assert not ctx.pending_cleanup_tasks
    assert ctx._semaphore._value == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["agent", "agent_run"])
async def test_overspend_retains_already_started_requests(tmp_path, method):
    first_started, second_started = asyncio.Event(), asyncio.Event()
    release_first, release_second = asyncio.Event(), asyncio.Event()
    contexts, calls = [], []

    class Model:
        async def complete(self, messages, **kwargs):
            prompt = messages[-1]["content"].splitlines()[0]
            calls.append(prompt)
            if prompt == "first":
                first_started.set()
                await release_first.wait()
                return LLMResponse(content="first answer", usage=Usage(20_990, 10))
            second_started.set()
            await release_second.wait()
            return LLMResponse(content="second answer", usage=Usage(5, 10))

    async def flow(ctx, _args):
        contexts.append(ctx)
        run = getattr(ctx, method)
        tasks = [asyncio.create_task(run("first", budget=10_000, tools=[]))]
        try:
            await asyncio.wait_for(first_started.wait(), 10)
            tasks.append(asyncio.create_task(run("second", budget=10_000, tools=[])))
            await asyncio.wait_for(second_started.wait(), 10)
            release_first.set()
            await asyncio.wait_for(tasks[0], 10)
            assert ctx.tokens_spent() == 21_000
            assert not tasks[1].done()
            release_second.set()
            value = await asyncio.wait_for(tasks[1], 10)
            assert getattr(value, "output", value) == "second answer"
            return "finished"
        finally:
            release_first.set()
            release_second.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await ctx.wait_for_pending_cleanup()

    result = await OpenCollab(
        tmp_path, model="test-model", config={"max_output_tokens": 128},
    ).workflow(flow, llm=Model(), budget=20_000, concurrency=2, trace=False, limit_mode="explicit")

    assert result.status == "completed", result.reason
    assert calls == ["first", "second"]
    assert result.tokens == 21_015
    assert contexts[0].budget._leases == []
    assert contexts[0]._semaphore._value == 2


@pytest.mark.asyncio
async def test_parallel_agent_can_use_one_shot_escape_while_peer_holds_reservation(tmp_path, monkeypatch):
    requests = []
    review_started, finish_review = asyncio.Event(), asyncio.Event()
    review_text, publish_text = "Reviewed the receipt.", "Published the receipt."
    receipt = tmp_path / "receipt.txt"
    artifacts = tmp_path / "artifacts"

    async def respond(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        if prompt == "Review the receipt.":
            requests.append("review")
            assert payload["max_tokens"] == 4_000
            review_started.set()
            await finish_review.wait()
            assert receipt.read_text() == "42 items\n"
            return completion_http_response(request, text=review_text)

        assert prompt == "Publish the receipt."
        assert 0 < payload["max_tokens"] < 3_000
        if messages[-1]["role"] == "tool":
            requests.append("publication report")
            assert messages[-1]["tool_call_id"] == "write-receipt"
            assert receipt.read_text() == "42 items\n"
            return completion_http_response(request, text=publish_text)
        requests.append("receipt write")
        response = completion_http_response(request).json()
        response["choices"][0].update(
            finish_reason="tool_calls",
            message={"role": "assistant", "content": None, "tool_calls": [{
                "id": "write-receipt", "type": "function", "function": {
                    "name": "file_write", "arguments": json.dumps({
                        "path": receipt.name, "mode": "create", "content": "42 items\n",
                    }),
                },
            }]},
        )
        return http_response(request, 200, json=response)

    async def flow(ctx, _inputs):
        async def review():
            return await ctx.agent("Review the receipt.", label="review", budget=20_000, tools=[])

        async def publish():
            await review_started.wait()
            assert ctx.tokens_remaining() == 0
            try:
                summary = await ctx.agent(
                    "Publish the receipt.", label="publish", budget=3_000, over_budget_ok=True,
                    tools=builtin_tools("file_write", headless=True),
                )
                assert ctx.tokens_spent() == 8
                assert ctx.tokens_remaining() == -8
                with pytest.raises(WorkflowBudgetExceeded, match="one over-budget escape has already been used"):
                    await ctx.agent("Publish again.", label="repeat", budget=3_000, over_budget_ok=True, tools=[])
                return summary
            finally:
                finish_review.set()

        return await ctx.parallel([review, publish])

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    app = OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False,
                "llm_max_retries": 0, "max_output_tokens": 4_000},
    )
    result = await app.workflow(
        flow, artifacts=artifacts, trace=True, budget=20_000, limit_mode="explicit",
        concurrency=2, task_concurrency=2, timeout=8, cleanup_timeout=2,
    )

    assert result.status == "completed", result.reason
    assert result.output == [review_text, publish_text]
    assert requests == ["review", "receipt write", "publication report"]
    assert receipt.read_text() == "42 items\n"
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert result.tokens == manifest["tokens_spent"] == 12
    assert manifest["status"] == "completed" and manifest["sessions"] == 2 and manifest["evidence_complete"]
    snapshot = app.read_session_snapshot(artifacts / "001_publish.json")
    assert snapshot["messages"][-1]["content"] == publish_text
    assert any(row.get("tool_call_id") == "write-receipt" for row in snapshot["messages"])
    events = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
    escape, = [event["payload"] for event in events if event["type"] == "budget_escape"]
    assert (escape["label"], escape["remaining"], escape["requested_cap"]) == ("publish", 0, 3_000)
    refusal, = [event["payload"] for event in events if event["type"] == "budget_refusal"]
    assert (refusal["label"], refusal["remaining"]) == ("repeat", -8)
