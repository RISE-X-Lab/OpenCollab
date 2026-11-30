from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


@pytest.mark.parametrize("held_resource", ["budget", "slot"])
@pytest.mark.parametrize("interruption", ["deadline", "cancel_with_grant"])
async def test_abandoned_agent_run_releases_its_reservations(tmp_path, monkeypatch, held_resource, interruption):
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
            cancellations = []
            cancellation_requests = []

            async def next_role():
                try:
                    return await ctx.agent_run(
                        "Start only with a timely grant.", label="waiting", tools=[], budget=10_000,
                        timeout=0.3 if interruption == "deadline" else 4,
                    )
                except asyncio.CancelledError as exc:
                    cancellations.append(exc.args)
                    return None

            waiting = asyncio.create_task(next_role())
            if interruption == "cancel_with_grant":
                resource = ctx.budget if held_resource == "budget" else ctx._semaphore
                release_resource = resource.release
                loop = asyncio.get_running_loop()

                def cancel_waiter():
                    if not cancellation_requests:
                        cancellation_requests.append(waiting.cancel("operator stopped at admission"))

                def release_then_cancel(*args, **kwargs):
                    release_resource(*args, **kwargs)
                    loop.call_soon(cancel_waiter)

                monkeypatch.setattr(resource, "release", release_then_cancel)

                async def wait_until_queued():
                    while True:
                        queue = resource._release_event if held_resource == "budget" else resource
                        if queue is not None and queue._waiters:
                            return
                        await asyncio.sleep(0)

                await asyncio.wait_for(wait_until_queued(), 2)
                release.set()
            result = await asyncio.wait_for(waiting, 5)
            if interruption == "deadline":
                actual = result.status, result.reason, result.tokens, result.session_id
                assert actual == ("stopped", "timeout", 0, None)
                assert result.cleanup_complete and result.workspace_ready
                assert not holder.done()
            else:
                assert result is None and cancellation_requests == [True]
                assert cancellations == [("operator stopped at admission",)]
            assert requests == ["Prepare the inventory."]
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
