from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from tests.support.paths import REPO_ROOT
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport

SOURCE = '''\
import asyncio
from pathlib import Path
from time import sleep
from opencollab.application.session import Session

async def main(ctx, args):
    close_session = Session.aclose

    async def close_after_cleanup_deadline(session):
        await asyncio.sleep(args["close_delay"])
        await close_session(session)
        Path("session-closed").touch()

    Session.aclose = close_after_cleanup_deadline
    answer = await ctx.agent("Count the inventory.", label="counter", tools=[])
    if args["blocking"]:
        Path("inventory.txt").write_text(answer)
        if args["blocking"] == "cancellation-handler":
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                pass
        sleep(24)
        Path("blocking-step-returned").touch()
        await asyncio.Future()
    scratch = await ctx.sessions[0].env.write_temp_file(answer, prefix="owned-inventory-")
    Path("scratch-path").write_text(scratch)
    Path("inventory.txt").write_text(answer)
    if args["stop"]:
        await asyncio.Future()
    return {"count": answer}
'''


@pytest.mark.parametrize(("stop", "cleanup_timeout", "blocking"), [
    (False, 0.5, None),
    (True, 0.5, None),
    (True, 5.1, None),
    (True, 2.0, "synchronous"),
    (True, 2.0, "cancellation-handler"),
], ids=["finish", "stop", "configured-grace", "unresponsive", "cancellation-handler"])
async def test_authored_runner_stop_settles_or_terminates_child(tmp_path, monkeypatch, stop, cleanup_timeout, blocking):
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "inventory.txt"
    (workspace / "measure.py").write_text(SOURCE, encoding="utf-8")
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: inventory\nroles:\n  inventory:\n    prompt: Inventory\n    tools: [bash, manage_workflow]\n",
        encoding="utf-8",
    )
    artifacts = tmp_path / "artifacts"
    answer = "Inventory count 17."
    child_results = []
    child_requests = []

    async def wait_for_inventory():
        while not report.is_file():
            await asyncio.sleep(0.01)

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if any(message["role"] == "user" and "Count the inventory." in message["content"] for message in messages):
            child_requests.append(request)
            return completion_http_response(request, text=answer, output_tokens=5)

        replies = [message for message in messages if message["role"] == "tool"]
        if not replies:
            arguments = {
                "action": "launch", "source": "measure.py", "python": sys.executable, "budget": 5_000,
                "cleanup_timeout": cleanup_timeout,
                "args": {"stop": stop, "close_delay": cleanup_timeout + 0.2, "blocking": blocking},
            }
        elif len(replies) == 1:
            child = json.loads(replies[-1]["content"])
            if stop:
                await asyncio.wait_for(wait_for_inventory(), 8)
            arguments = {"action": "stop" if stop else "wait", "id": child["id"]}
        else:
            child_results.append(json.loads(replies[-1]["content"]))
            return completion_http_response(request, text="Collected the child outcome.")

        response = completion_http_response(request).json()
        choice = response["choices"][0]
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[{
            "id": f"workflow-{arguments['action']}", "type": "function",
            "function": {"name": "manage_workflow", "arguments": json.dumps(arguments)},
        }])
        return http_response(request, 200, json=response)

    install_sdk_transport(monkeypatch, "openai", respond)
    result = await OpenCollab(
        workspace, model="offline-inventory", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False,
                "llm_max_retries": 0, "max_output_tokens": 128},
    ).team(
        "Collect the inventory.", config=team, artifacts=artifacts, trace=False, use_worktrees=False,
        allow_unisolated_shell=True, timeout=17 if blocking else 25,
    )

    assert result.ok and result.tokens == 19
    assert len(child_requests) == 1
    child, = child_results
    assert report.read_text(encoding="utf-8") == answer
    if blocking:
        assert child["status"] == "stopped" and child["tokens"] == 7
        assert not (workspace / "blocking-step-returned").exists()
        return
    assert child["status"] == "failed" and child["tokens"] == 7
    assert "teardown exceeded its cleanup deadline" in json.dumps(child["result"])
    assert (workspace / "session-closed").is_file()
    scratch = Path((workspace / "scratch-path").read_text(encoding="utf-8"))
    assert not scratch.exists()

    exported = Path(child["artifacts"])
    assert json.loads((exported / "result.json").read_text(encoding="utf-8")) == child
    transcript, = exported.glob("*_counter.json")
    snapshot = OpenCollab.read_session_snapshot(transcript)
    assert snapshot["session_state"]["used_tokens"] == 7
    assert snapshot["messages"][-1]["content"] == answer
    assert not (workspace / ".opencollab" / "child-runs" / child["id"]).exists()
