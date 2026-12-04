from __future__ import annotations

import asyncio
import json
import shlex
import sys

import pytest

from opencollab import OpenCollab
from opencollab.builtin_workflows import WeaveConfig, WeaveGroup, run_weave
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


def _client(tmp_path, monkeypatch, respond):
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    return OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_max_retries": 0, "llm_stream_chat": False},
    )


@pytest.mark.parametrize("wall_seconds", [1, 5], ids=["short-wall", "enough-time"])
@pytest.mark.parametrize("stage", ["generation", "repair"])
async def test_weave_solver_respects_the_remaining_wall_time(tmp_path, monkeypatch, wall_seconds, stage):
    request_records = []
    output = tmp_path / "inventory.py"
    if stage == "repair":
        output.write_text("COUNT = 0\n")
    check = tmp_path / "check_inventory.py"
    check.write_text(
        "from inventory import COUNT\nassert COUNT == 42\nprint('INVENTORY CHECK PASSED')\n",
        encoding="utf-8",
    )
    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if any(message["role"] == "tool" for message in messages):
            request_records.append("after-write")
            assert output.read_text() == "COUNT = 42\n"
            return completion_http_response(request, text="Wrote the requested inventory count.")
        request_records.append("start")
        await asyncio.sleep(1.35)
        response = completion_http_response(request).json()
        response["choices"][0].update(finish_reason="tool_calls", message={
            "role": "assistant", "content": None, "tool_calls": [{
                "id": "write-count", "type": "function", "function": {
                    "name": "file_write", "arguments": json.dumps({
                        "path": output.name, "mode": "create", "content": "COUNT = 42\n", "overwrite": True,
                    }),
                },
            }],
        })
        return http_response(request, 200, json=response)

    app = _client(tmp_path, monkeypatch, respond)
    result = await app.workflow(
        "weave", {
            "groups": [{"id": "inventory", "prompt": "Write inventory.py with COUNT = 42."}],
            "check_commands": [{
                "command": f"{shlex.quote(sys.executable)} {check.name}",
                "expected_output": "INVENTORY CHECK PASSED",
            }],
            "config": {
                "wall_seconds": wall_seconds, "minimum_session_seconds": 2.5,
                "main_wall_time_reserve": wall_seconds if stage == "repair" else 0,
            },
        },
        budget=20_000, limit_mode="explicit", artifacts=tmp_path / "artifacts",
        trace=False, timeout=15, cleanup_timeout=3,
    )
    details = result.output
    assert result.ok
    assert result.metrics["cleanup_quiesced"]
    if wall_seconds == 1:
        assert request_records == ["start"]
        assert result.tokens == 0
        if stage == "repair":
            assert output.read_text() == "COUNT = 0\n"
        else:
            assert not output.exists()
        assert details["status"] == "unverified"
    else:
        assert request_records == ["start", "after-write"]
        assert result.tokens == 8 and output.read_text() == "COUNT = 42\n"
        assert details["status"] == "completed" and details["verification"]["ok"] is True


async def test_weave_keeps_a_group_unstarted_if_its_slot_wait_expires(tmp_path, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        requests.append(prompt)
        assert prompt == "Prepare the inventory."
        started.set()
        await release.wait()
        return completion_http_response(request, text="Inventory prepared.")

    app = _client(tmp_path, monkeypatch, respond)

    async def workflow(ctx, _args):
        other = asyncio.create_task(ctx.agent("Prepare the inventory.", tools=[], budget=4_000))
        try:
            await asyncio.wait_for(started.wait(), 5)
            result = await asyncio.wait_for(run_weave(
                ctx, [WeaveGroup("inventory", "Report the prepared count.")],
                config=WeaveConfig(wall_seconds=0.5, cleanup_seconds=0.25),
            ), 3)
            assert not other.done()
            return result
        finally:
            release.set()
            assert await other == "Inventory prepared."

    result = await app.workflow(
        workflow, budget=20_000, concurrency=1, limit_mode="explicit", trace=False, timeout=15,
    )
    assert result.ok and result.output["unstarted_ids"] == ["inventory"]
    assert result.output["groups"] == {} and result.output["total_tokens"] == 0
    assert requests == ["Prepare the inventory."] and result.tokens == 4
