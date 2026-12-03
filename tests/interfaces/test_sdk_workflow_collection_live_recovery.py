from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
@pytest.mark.parametrize("scene", ["active-peer", "settled-peer", "explicit-cap", "cancelled-review"])
async def test_collection_recovery_preserves_its_live_lease_spend(tmp_path, monkeypatch, kind, scene):
    prepare_started, release_prepare = asyncio.Event(), asyncio.Event()
    group_started, start_group = asyncio.Event(), asyncio.Event()
    peer_started, release_peer = asyncio.Event(), asyncio.Event()
    peer_done = asyncio.Event()
    review_started, release_review = asyncio.Event(), asyncio.Event()
    answer_started, answer_cancelled = asyncio.Event(), asyncio.Event()
    requests, outcomes = [], {}
    inventory = tmp_path / "inventory.txt"
    inventory.write_text("sku=A-077, count=42, state=ready\n" * 140)
    report = tmp_path / "receipt.txt"
    artifacts = tmp_path / "artifacts"
    ledger_path = tmp_path / "usage.jsonl"
    review_prompt = "Review the inventory for the receipt.\n" + "row-07|x+1 " * 550
    review_output = "Receipt verified for 42 items."

    async def respond(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        if prompt.startswith("Prepare the summary."):
            name, total, text = "prepare", 12_000, "Prepared."
            prepare_started.set()
            await release_prepare.wait()
        elif prompt == "Review the footer.":
            name, total, text = "peer", 2_500, "Footer ready."
            peer_started.set()
            await release_peer.wait()
        else:
            assert prompt == review_prompt
            if messages[-1]["role"] == "tool":
                assert messages[-1]["tool_call_id"] == "read-inventory"
                assert "sku=A-077, count=42, state=ready" in messages[-1]["content"]
                name, total, text = "review", 3_700, review_output
            else:
                name, total, text = "read", 4_000, None
        requests.append((name, payload["max_tokens"]))
        if name == "read":
            review_started.set()
            await release_review.wait()
        elif name == "review":
            answer_started.set()
            if scene == "cancelled-review":
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    answer_cancelled.set()
        response = completion_http_response(request, text=text, output_tokens=8).json()
        response["usage"].update(prompt_tokens=total - 8, total_tokens=total)
        response["usage"]["prompt_tokens_details"] = {"cached_tokens": 0}
        if name == "read":
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={"role": "assistant", "content": None, "tool_calls": [{
                    "id": "read-inventory", "type": "function", "function": {
                        "name": "file_read", "arguments": '{"path": "inventory.txt"}',
                    },
                }]},
            )
        return http_response(request, 200, json=response)

    async def flow(ctx, _inputs):
        async def review():
            group_started.set()
            await start_group.wait()
            await peer_started.wait()
            try:
                run = ctx.agent_run(
                    review_prompt, label="review", tools=builtin_tools("file_read", headless=True),
                    budget=6_000 if scene == "explicit-cap" else None,
                )
                if scene == "cancelled-review":
                    call = asyncio.create_task(run)
                    try:
                        await asyncio.wait_for(answer_started.wait(), 2)
                        call.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await call
                        return None
                    finally:
                        if not call.done():
                            call.cancel()
                            await asyncio.gather(call, return_exceptions=True)
                row = await run
                outcomes["review"] = (row.status, row.reason, row.hard_budget_tokens, row.tokens)
                if row.status == "completed":
                    report.write_text(row.output + "\n")
                return row.output
            finally:
                release_peer.set()

        async def footer():
            await start_group.wait()
            row = await ctx.agent_run("Review the footer.", budget=6_000, tools=[])
            outcomes["peer"] = (row.status, row.reason, row.hard_budget_tokens, row.tokens)
            peer_done.set()
            return row.output

        async def stage(_previous, operation, _index):
            return await operation()

        async def collect():
            units = [review, footer]
            if kind == "parallel":
                return await ctx.parallel(units)
            return await ctx.pipeline(units, stage)

        prepare = asyncio.create_task(ctx.agent_run(
            "Prepare the summary.\n" + " inventory-row: 0;" * 1_800,
            label="prepare", budget=18_000, tools=[],
        ))
        group = None
        try:
            await asyncio.wait_for(prepare_started.wait(), 4)
            assert ctx.tokens_remaining() == 12_000
            group = asyncio.create_task(collect())
            await asyncio.wait_for(group_started.wait(), 4)
            start_group.set()
            await asyncio.wait_for(review_started.wait(), 4)
            assert ctx.tokens_remaining() == 0
            release_prepare.set()
            assert (await prepare).output == "Prepared."
            assert ctx.tokens_remaining() == 6_000
            if scene == "settled-peer":
                release_peer.set()
                await peer_done.wait()
            release_review.set()
            result = await group
            assert ctx.tokens_remaining() == 30_000 - ctx.tokens_spent()
            return result
        finally:
            release_prepare.set()
            start_group.set()
            release_peer.set()
            release_review.set()
            await asyncio.gather(prepare, *([group] if group is not None else []), return_exceptions=True)

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(ledger_path))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_INPUT_USD_PER_MTOK", "2")
    monkeypatch.setenv("OPENCOLLAB_OUTPUT_USD_PER_MTOK", "10")
    install_sdk_transport(monkeypatch, "openai", respond)
    app = OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=__name__, base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False,
                "llm_max_retries": 0, "max_output_tokens": 128},
    )
    result = await app.workflow(
        flow, artifacts=artifacts, trace=True, budget=30_000, limit_mode="explicit",
        concurrency=3, task_concurrency=2, timeout=8, cleanup_timeout=2,
        system_prompt="Verify the inventory receipt.",
    )
    ledger = [json.loads(line) for line in ledger_path.read_text().splitlines()]
    billed = [row["usage"] for row in ledger if row.get("usage")]
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert result.status == "completed", result.reason
    assert manifest["status"] == "completed" and manifest["evidence_complete"]
    assert outcomes["peer"] == ("completed", None, 6_000, 2_500)
    assert result.tokens == manifest["tokens_spent"] == sum(row["total_tokens"] for row in billed)
    assert sum(row["cost_usd"] for row in billed) == pytest.approx(result.tokens * 0.000002 + len(billed) * 0.000064)
    if scene == "active-peer":
        assert outcomes["review"][0] == "completed", (outcomes, requests, result.tokens)
        assert result.output == [review_output, "Footer ready."]
        assert [name for name, _limit in requests] == ["read", "prepare", "review", "peer"]
        assert report.read_text() == review_output + "\n"
        assert 8_000 < outcomes["review"][2] <= 9_000
        assert result.tokens == 22_200
        snapshot = app.read_session_snapshot(artifacts / "002_review.json")
        assert snapshot["messages"][-1]["content"] == review_output
    elif scene == "cancelled-review":
        assert answer_cancelled.is_set(), (outcomes, requests, result.output)
        assert result.output == [None, "Footer ready."]
        assert [name for name, _limit in requests] == ["read", "prepare", "review", "peer"]
        assert not report.exists()
        assert result.tokens == 22_200
        snapshot = app.read_session_snapshot(artifacts / "002_review.json")
        assert snapshot["session_state"]["used_tokens"] == 7_700
        assert snapshot["session_state"]["phase"] == "stopped"
        assert all(row.get("content") != review_output for row in snapshot["messages"])
    else:
        assert outcomes["review"][0] == "stopped", (outcomes, requests, result.tokens)
        assert "budget exhausted before model call" in outcomes["review"][1]
        assert [name for name, _limit in requests] == ["read", "prepare", "peer"]
        assert not report.exists()
        assert result.tokens == 18_500
