from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


@pytest.mark.parametrize("held_resource", ["budget", "slot"])
async def test_expired_agent_run_releases_its_reservations_without_starting(tmp_path, monkeypatch, held_resource):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        requests.append(prompt)
        if prompt == "Prepare the inventory.":
            started.set()
            await release.wait()
        return completion_http_response(request, text="Inventory processed.")

    install_sdk_transport(monkeypatch, "openai", respond)
    app = OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_max_retries": 0, "llm_stream_chat": False},
    )

    async def workflow(ctx, _args):
        holder = asyncio.create_task(ctx.agent(
            "Prepare the inventory.", tools=[], budget=20_000 if held_resource == "budget" else 5_000,
        ))
        try:
            await asyncio.wait_for(started.wait(), 5)
            expired = await asyncio.wait_for(asyncio.create_task(ctx.agent_run(
                "Start only with a timely grant.", label="expired", tools=[], budget=10_000, timeout=0.3,
            )), 3)
            actual = expired.status, expired.reason, expired.tokens, expired.session_id
            assert actual == ("stopped", "timeout", 0, None)
            assert expired.cleanup_complete and expired.workspace_ready
            assert requests == ["Prepare the inventory."] and not holder.done()
        finally:
            release.set()
            await holder
        ready = await ctx.agent_run("Report the prepared inventory.", tools=[], budget=20_000, timeout=5)
        assert ready.status == "completed" and ready.hard_budget_tokens == 19_996
        return ready.output

    result = await app.workflow(
        workflow, budget=20_000, concurrency=1 if held_resource == "slot" else 2,
        trace=False, timeout=15, cleanup_timeout=3, limit_mode="explicit",
    )
    assert result.ok and result.output == "Inventory processed." and result.tokens == 8
    assert requests == ["Prepare the inventory.", "Report the prepared inventory."]
