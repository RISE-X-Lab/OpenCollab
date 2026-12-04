from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab, RunControl
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.application.session_run import ENFORCEMENT_ON
from opencollab.sdk import BudgetDecision
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", "")


def user_label(messages):
    return next(row["content"] for row in reversed(messages) if row["role"] == "user")


async def wait(event):
    await asyncio.wait_for(event.wait(), 4)


def brief(row):
    return row.status, row.output, row.hard_budget_tokens, row.reason


@pytest.mark.parametrize("first_cost,overlap", [(100, False), (650, True), (100, True)])
async def test_later_review_can_spend_immediately_free_tokens(tmp_path, first_cost, overlap):
    preparing, release_prepare = asyncio.Event(), asyncio.Event()
    entered, start_first, first_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    outsider_active, release_outsider, start_review = (asyncio.Event() for _ in range(3))
    estimates = {"prepare": 590, "intro": first_cost, "outside": 90, "review": 3000}
    calls, rows, views = [], {}, {}

    class Model:
        def estimate_request_tokens(self, messages, tools=None, **kwargs):
            return estimates[user_label(messages)]

        async def complete(self, messages, *, max_output_tokens, **kwargs):
            name = user_label(messages)
            calls.append((name, max_output_tokens))
            if name == "prepare":
                preparing.set()
                await wait(release_prepare)
            elif name == "outside":
                outsider_active.set()
                await wait(release_outsider)
            return LLMResponse(content=name, usage=Usage(estimates[name], 10), finish_reason="stop")

    async def flow(ctx, _inputs):
        async def intro():
            entered.set()
            await wait(start_first)
            views["first_entry"] = ctx.tokens_remaining()
            row = await ctx.agent_run("intro", tools=[])
            rows["intro"] = brief(row)
            first_done.set()
            return row.output

        async def review():
            await wait(start_review)
            views["review_entry"] = ctx.tokens_remaining()
            row = await ctx.agent_run("review", tools=[])
            rows["review"] = brief(row)
            return row.output

        outs = None
        collection = None
        preparer = asyncio.create_task(ctx.agent_run("prepare", budget=19000, tools=[]))
        try:
            await wait(preparing)
            views["collection_entry"] = ctx.tokens_remaining()
            collection = asyncio.create_task(ctx.parallel([intro, review]))
            await wait(entered)
            release_prepare.set()
            await preparer
            start_first.set()
            await wait(first_done)
            if overlap:
                outs = asyncio.create_task(ctx.agent_run("outside", budget=15000, tools=[]))
                await wait(outsider_active)
            start_review.set()
            output = await collection
            if outs is not None:
                release_outsider.set()
                await outs
            views["lease_count"] = len(ctx.budget._leases)
            views["remaining"] = ctx.tokens_remaining()
            return output
        finally:
            for event in (release_prepare, start_first, start_review, release_outsider):
                event.set()
            await asyncio.gather(*[t for t in (preparer, collection, outs) if t], return_exceptions=True)

    result = await OpenCollab(tmp_path, model="offline", config={"max_output_tokens": 128}).workflow(
        flow, llm=Model(), budget=20000, concurrency=3, task_concurrency=2,
        limit_mode="explicit", timeout=10, trace=False,
    )
    assert result.status == "completed", result.reason
    assert views["collection_entry"] == 1000
    assert views["first_entry"] == 19400
    assert views["review_entry"] >= estimates["review"] + 128
    assert views["lease_count"] == 0
    assert views["remaining"] == 20000 - result.tokens
    assert result.output == ["intro", "review"]
    assert calls[-1] == ("review", 128)


@pytest.mark.parametrize(
    "review_input,prepare_tokens,configured_output,first_text,expected_output,expected_limits,review_tokens",
    [
        (5750, 3000, 128, "", "Review complete", [128], 5774),
        (5990, 3000, 128, "", "Review complete", [10, 128], 12014),
        (5990, 3000, 8192, "", "Review complete", [10, 1510], 12014),
        (5990, 10000, 128, "", "", [10], 6000),
        (5990, 3000, 128, "Partial review", "Partial review", [10], 6000),
    ],
)
async def test_truncated_request_replays_only_with_full_budget(
    tmp_path, review_input, prepare_tokens, configured_output, first_text, expected_output, expected_limits,
    review_tokens,
):
    preparing, release_prepare = asyncio.Event(), asyncio.Event()
    entered, start = asyncio.Event(), asyncio.Event()
    calls = []

    class Model:
        def estimate_request_tokens(self, messages, tools=None, **kwargs):
            return 2990 if user_label(messages) == "prepare" else review_input

        async def complete(self, messages, *, max_output_tokens, **kwargs):
            name = user_label(messages)
            calls.append((name, max_output_tokens))
            if name == "prepare":
                preparing.set()
                await wait(release_prepare)
                return LLMResponse(content="prepared", usage=Usage(prepare_tokens - 10, 10), finish_reason="stop")
            if max_output_tokens < 24:
                return LLMResponse(
                    content=first_text, usage=Usage(review_input, max_output_tokens), finish_reason="length",
                )
            return LLMResponse(content="Review complete", usage=Usage(review_input, 24), finish_reason="stop")

    async def flow(ctx, _inputs):
        async def review():
            entered.set()
            await wait(start)
            return brief(await ctx.agent_run("review", tools=[]))

        async def record():
            return "recorded"

        prep = asyncio.create_task(ctx.agent_run("prepare", budget=18000, tools=[]))
        group = None
        try:
            await wait(preparing)
            assert ctx.tokens_remaining() == 12000
            group = asyncio.create_task(ctx.parallel([review, record]))
            await wait(entered)
            release_prepare.set()
            await prep
            assert ctx.tokens_remaining() == 30000 - prepare_tokens
            start.set()
            return await group
        finally:
            release_prepare.set()
            start.set()
            await asyncio.gather(*[t for t in (prep, group) if t], return_exceptions=True)

    result = await OpenCollab(tmp_path, model="offline", config={"max_output_tokens": configured_output}).workflow(
        flow, llm=Model(), budget=30000, concurrency=2, task_concurrency=2,
        limit_mode="explicit", timeout=10, trace=False,
    )
    assert result.status == "completed", result.reason
    row_status, output = result.output[0][:2]
    assert output == expected_output
    if len(expected_limits) == 1 and expected_limits[0] == 10:
        assert row_status == "stopped"
        assert "output truncated" in result.output[0][3]
    else:
        assert row_status == "completed"
    assert calls == [("prepare", configured_output), *(("review", limit) for limit in expected_limits)]
    assert result.tokens == prepare_tokens + review_tokens


@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
@pytest.mark.parametrize("visible", [True, False], ids=["keep-partial", "recover-empty"])
async def test_budget_replay_preserves_the_inventory_verification(tmp_path, monkeypatch, kind, visible):
    ledger = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(ledger))
    preparing, release_preparation, preparation_finished = (asyncio.Event() for _ in range(3))
    requests = []
    rows = {}
    workflow_budget = 20_000 if visible else 24_000
    inventory_total = "Reported total is 42."
    verification = "Verified against the recorded rows. Total is 42."
    estimates = {"Load inventory": 90, "Summarize inventory": 2990, "Verify totals": 15_000}

    def prompt_for(messages):
        return next((row["content"].splitlines()[0] for row in reversed(messages) if row["role"] == "user"), "")

    def estimate(_client, messages, tools=None, **kwargs):
        return estimates.get(prompt_for(messages), 50)

    async def reply(request):
        body = json.loads(request.content)
        prompt = prompt_for(body["messages"])
        limit = body["max_tokens"]
        requests.append((prompt, limit))
        finish = "stop"
        if prompt == "Load inventory":
            preparing.set()
            await wait(release_preparation)
            answer, output = "Inventory loaded.", 10
        elif prompt == "Summarize inventory":
            if limit == 10:
                release_preparation.set()
                await wait(preparation_finished)
                answer, output, finish = (inventory_total if visible else ""), limit, "length"
            elif visible:
                answer, output, finish = "", limit, "length"
            else:
                answer, output = inventory_total, 24
        else:
            assert prompt == "Verify totals"
            assert inventory_total in user_label(body["messages"])
            answer, output = verification, 12
        payload = completion_http_response(request, text=answer, output_tokens=output).json()
        payload["choices"][0]["finish_reason"] = finish
        inputs = estimates[prompt]
        payload["usage"].update(prompt_tokens=inputs, total_tokens=inputs + output)
        return http_response(request, 200, json=payload)

    async def flow(ctx, _inputs):
        async def load():
            row = await ctx.agent_run("Load inventory", tools=[], budget=workflow_budget - 6000)
            assert row.output == "Inventory loaded."
            preparation_finished.set()

        async def summarize():
            row = await ctx.agent_run("Summarize inventory\n" + " inventory" * 2980, tools=[])
            rows["summary"] = row
            return row.output

        async def record_date():
            return "2026-11-29"

        async def stage(_previous, item, _index):
            return await item()

        preparation = asyncio.create_task(load())
        try:
            await wait(preparing)
            assert ctx.tokens_remaining() == 6000
            operations = [summarize, record_date]
            if kind == "pipeline":
                summary, date = await ctx.pipeline(operations, stage)
            else:
                summary, date = await ctx.parallel(operations)
            if summary:
                prompt = "Verify totals\n" + summary + "\n" + " ledger" * 14_900
                rows["verification"] = await ctx.agent_run(prompt, tools=[])
            return {"date": date, "verification": rows["verification"].output if "verification" in rows else None}
        finally:
            release_preparation.set()
            await preparation

    monkeypatch.setattr(LLMClient, "estimate_request_tokens", estimate)
    install_sdk_transport(monkeypatch, "openai", reply)
    artifacts = tmp_path / "artifacts"
    client = OpenCollab(
        tmp_path, model="gpt-4o", provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False,
                "llm_max_retries": 0, "max_output_tokens": 128},
    )
    result = await client.workflow(
        flow, budget=workflow_budget, concurrency=2, task_concurrency=2, limit_mode="explicit",
        artifacts=artifacts, trace=False, timeout=10,
    )

    attempts = [("Load inventory", 128), ("Summarize inventory", 10)]
    if not visible:
        attempts.append(("Summarize inventory", 128))
    assert requests == [*attempts, ("Verify totals", 128)]
    assert (result.status, result.output) == ("completed", {"date": "2026-11-29", "verification": verification})
    assert rows["summary"].output == inventory_total
    assert rows["summary"].hard_budget_tokens == (3000 if visible else 6118)
    assert rows["summary"].status == ("stopped" if visible else "completed")
    assert (rows["verification"].status, rows["verification"].tokens) == ("completed", 15_012)
    billed = [json.loads(line)["usage"]["total_tokens"] for line in ledger.read_text().splitlines()]
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert sorted(billed) == ([100, 3000, 15_012] if visible else [100, 3000, 3014, 15_012])
    assert result.tokens == manifest["tokens_spent"] == sum(billed)
    assert manifest["status"] == "completed" and manifest["evidence_complete"]


@pytest.mark.parametrize(
    "control_kind,budget,expected",
    [
        ("none", None, "completed"),
        ("observer", None, "completed"),
        ("soft", None, "stopped"),
        ("policy", None, "stopped"),
        ("none", 750, "stopped"),
    ],
)
async def test_recovery_respects_session_authority(tmp_path, control_kind, budget, expected):
    preparing, release_prepare, collection_entered, start = [asyncio.Event() for _ in range(4)]
    events, snapshots, calls = [], [], []

    def decide(snapshot):
        snapshots.append(snapshot)
        return BudgetDecision(snapshot.soft_budget_tokens)

    control = {
        "none": None,
        "observer": RunControl(on_event=events.append),
        "soft": RunControl(initial_soft_budget_tokens=400, on_event=events.append),
        "policy": RunControl(decide_budget=decide, on_event=events.append),
    }[control_kind]

    class Model:
        def estimate_request_tokens(self, messages, tools=None, **kwargs):
            return {"prepare": 590, "review": 800}[user_label(messages)]

        async def complete(self, messages, *, max_output_tokens, **kwargs):
            name = user_label(messages)
            calls.append((name, max_output_tokens))
            if name == "prepare":
                preparing.set()
                await wait(release_prepare)
                return LLMResponse(content=name, usage=Usage(590, 10), finish_reason="stop")
            return LLMResponse(content=name, usage=Usage(800, 10), finish_reason="stop")

    async def flow(ctx, _inputs):
        async def review():
            collection_entered.set()
            await wait(start)
            return await ctx.agent_run("review", budget=budget, tools=[], run_control=control)

        async def note():
            return "noted"

        prep = asyncio.create_task(ctx.agent_run("prepare", budget=19000, tools=[]))
        group = None
        try:
            await wait(preparing)
            group = asyncio.create_task(ctx.parallel([review, note]))
            await wait(collection_entered)
            release_prepare.set()
            await prep
            start.set()
            return await group
        finally:
            release_prepare.set()
            start.set()
            await asyncio.gather(*[t for t in (prep, group) if t], return_exceptions=True)

    result = await OpenCollab(tmp_path, model="offline", config={"max_output_tokens": 128}).workflow(
        flow, llm=Model(), budget=20000, concurrency=2, task_concurrency=2,
        limit_mode="explicit", timeout=10, trace=False,
    )
    row = result.output[0]
    assert result.status == "completed", result.reason
    assert row.status == expected
    if expected == "completed":
        assert row.output == "review"
        assert row.hard_budget_tokens == row.soft_budget_tokens == 928
        assert calls[-1] == ("review", 128)
    else:
        assert calls == [("prepare", 128)]
        assert row.hard_budget_tokens == (budget or 500)
        assert row.soft_budget_tokens == (400 if control_kind == "soft" else row.hard_budget_tokens)
    if control_kind == "observer":
        assert sum(event.type == "usage" for event in events) == 1
        assert sum(event.type == "cleanup_completed" for event in events) == 1
    if control_kind == "policy":
        assert snapshots
        assert {snap.hard_budget_tokens for snap in snapshots} == {500}


@pytest.mark.parametrize(
    "prepare_cap,commit_reserve,room,max_steps,appendix_finish_reason",
    [
        (18_000, 256, None, 100, "tool_calls"),
        (19_800, 256, None, 100, "tool_calls"),
        (19_800, 100, None, 100, "tool_calls"),
        (16_000, 1_000, 0, 100, "tool_calls"),
        (16_000, 1_000, 100, 100, "tool_calls"),
        (16_000, 1_000, 700, 100, "tool_calls"),
        (16_000, 1_000, 1800, 100, "tool_calls"),
        (16_000, 1_000, 100, 1, "tool_calls"),
        (16_000, 1_000, 1800, 2, "tool_calls"),
        (16_000, 1_000, 1800, 100, "length"),
        (16_000, 1_000, 1800, 100, "max_tokens"),
        (16_000, 1_000, 1800, 100, "content_filter"),
    ],
)
async def test_released_budget_reaches_enforced_scout_before_wind_down(
    tmp_path, prepare_cap, commit_reserve, room, max_steps, appendix_finish_reason,
):
    (tmp_path / "notes.txt").write_text("Observed measurement is 42 ms.\n")
    (tmp_path / "appendix.txt").write_text("Secondary check corroborates the result.\n")
    preparing, release = asyncio.Event(), asyncio.Event()
    entered, start = asyncio.Event(), asyncio.Event()
    reading, other_started, release_other = (asyncio.Event() for _ in range(3))
    actions, offered_tools = [], []
    partial = "I was about to check the appendix."

    async def wait(event):
        await asyncio.wait_for(event.wait(), 5)

    def call(name, arguments):
        return {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}

    def has_evidence(messages):
        return any(
            row["role"] == "tool" and "Observed measurement is 42 ms." in row["content"] for row in messages
        )

    class Model:
        def estimate_request_tokens(self, messages, tools=None, **kwargs):
            if room is None or user_label(messages) in {"prepare", "other"}:
                return 80
            if not has_evidence(messages):
                return 900
            return 1_400 if any(tool["function"]["name"] == "file_read" for tool in tools) else 850

        async def complete(self, messages, *, tools, max_output_tokens, **kwargs):
            user = user_label(messages)
            if user == "prepare":
                preparing.set()
                await wait(release)
                return LLMResponse(content="prepared", usage=Usage(590, 10), finish_reason="stop")
            if user == "other":
                other_started.set()
                await wait(release_other)
                return LLMResponse(content="other finished", usage=Usage(80, 10), finish_reason="stop")
            tool_names = [tool["function"]["name"] for tool in tools]
            evidence = has_evidence(messages)
            offered_tools.append(tool_names)
            if "file_read" in tool_names and not evidence:
                actions.append("read")
                response = call("file_read", {"path": "notes.txt"})
                if room is not None:
                    reading.set()
                    await wait(other_started)
                    return LLMResponse(tool_calls=[response], usage=Usage(911, 89), finish_reason="tool_calls")
            elif evidence:
                appendix_read = any(
                    row["role"] == "tool" and "Secondary check corroborates" in row["content"] for row in messages
                )
                if room in (700, 1800) and "file_read" in tool_names and not appendix_read:
                    actions.append("appendix")
                    response = call("file_read", {"path": "appendix.txt"})
                    response["id"] = "read_appendix"
                    if appendix_finish_reason != "tool_calls":
                        return LLMResponse(
                            content=partial, tool_calls=[response], usage=Usage(1_400, max_output_tokens),
                            finish_reason=appendix_finish_reason,
                        )
                    return LLMResponse(tool_calls=[response], usage=Usage(1_400, 100), finish_reason="tool_calls")
                actions.append("submit")
                if appendix_finish_reason in ("length", "max_tokens"):
                    assert not appendix_read
                    assert any(row["role"] == "assistant" and row.get("content") == partial for row in messages)
                response = call("submit_findings", {
                    "summary": "Measured time was 42 ms.",
                    "findings": [{
                        "aspect": "runtime", "claim": "Time was 42 ms", "evidence_anchor": "notes.txt:1",
                        "verified": True, "confidence": "high",
                    }],
                    "insufficient_evidence": False,
                })
            else:
                actions.append("premature-submit")
                response = call("submit_findings", {
                    "summary": "No evidence was collected.", "findings": [], "insufficient_evidence": True,
                })
            usage = Usage(self.estimate_request_tokens(messages, tools), 15)
            return LLMResponse(tool_calls=[response], usage=usage, finish_reason="tool_calls")

    async def flow(ctx, _inputs):
        async def scout():
            entered.set()
            await wait(start)
            return await ctx.agent(
                "Measure the saved time.", tools=[FileReadTool()], label="scout",
                enforcement_strength=ENFORCEMENT_ON, commit_reserve=commit_reserve,
            )

        async def note():
            return "recorded"

        prep = asyncio.create_task(ctx.agent_run("prepare", budget=prepare_cap, tools=[]))
        group = other = None
        try:
            await wait(preparing)
            assert ctx.tokens_remaining() == 20_000 - prepare_cap
            group = asyncio.create_task(ctx.parallel([scout, note]))
            await wait(entered)
            release.set()
            await prep
            assert ctx.tokens_remaining() == 19_400
            start.set()
            if room is not None:
                await wait(reading)
                remaining = ctx.tokens_remaining()
                other = asyncio.create_task(ctx.agent_run("other", budget=int(remaining) - room, tools=[]))
                await wait(other_started)
                assert ctx.tokens_remaining() == room
            return await group
        finally:
            for event in (release, start, other_started, release_other):
                event.set()
            await asyncio.gather(*[t for t in (prep, group, other) if t], return_exceptions=True)

    artifacts = tmp_path / "artifacts" if appendix_finish_reason in ("length", "max_tokens") else None
    result = await OpenCollab(tmp_path, model="offline", config={"max_output_tokens": 128}).workflow(
        flow, llm=Model(), budget=20000, concurrency=2, task_concurrency=2,
        limit_mode="explicit", timeout=10, max_steps=max_steps,
        artifacts=artifacts, trace=artifacts is not None,
    )

    assert result.status == "completed", result.reason
    if appendix_finish_reason == "content_filter":
        assert actions == ["read", "appendix"]
        assert result.output[0] == partial
        return
    expected = ["read", "appendix", "submit"] if room == 1800 else ["read", "submit"]
    assert actions == expected
    assert "Measured time was 42 ms." in result.output[0]
    if artifacts is not None:
        assert result.tokens == 4_083
        rows = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
        calls = [row for row in rows if row["type"] == "llm_call"]
        assert sum(row["metrics"]["tokens"] for row in calls) == result.tokens
        assert any(row["payload"]["finish_reason"] == appendix_finish_reason for row in calls)
    if room is not None:
        assert offered_tools[-1] == ["submit_findings"]
