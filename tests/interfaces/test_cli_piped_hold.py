from __future__ import annotations

import json
import os
from io import StringIO

import pytest
from rich.console import Console

from opencollab import OpenCollab
from opencollab.adapters.cli import main as cli
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_run_test_support import tool_call


@pytest.mark.parametrize("hold", [False, True])
async def test_piped_reply_then_follow_up_stays_in_session_with_hold(tmp_path, monkeypatch, hold):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(tmp_path / "config.env"))
    monkeypatch.setenv("OPENCOLLAB_WIRE_PROTOCOL", "chat_completions")
    monkeypatch.setenv("OPENCOLLAB_LLM_STREAM_CHAT", "false")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    (tmp_path / "config.env").touch()
    team = tmp_path / "team.yaml"
    team.write_text("entry: lead\nroles:\n  lead:\n    prompt: Report inventory.\n    tools: [ask_user]\n")
    initial = "Prepare the inventory report."
    reply = "West annex"
    follow_up = "Where is the inventory kept?"
    initial_answer = "Finished the inventory report."
    follow_up_answer = "The inventory is in the west annex."
    messages_sent = []

    def respond(request):
        messages = json.loads(request.content)["messages"]
        latest = messages[-1]
        messages_sent.append(latest)
        if latest["content"] == initial:
            response = completion_http_response(request).json()
            choice = response["choices"][0]
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=None, tool_calls=[
                tool_call("inventory-zone", "ask_user", '{"question":"Which inventory zone?"}'),
            ])
            return http_response(request, 200, json=response)
        answer = initial_answer if latest["role"] == "tool" else follow_up_answer
        return completion_http_response(request, text=answer)

    install_sdk_transport(monkeypatch, "openai", respond)
    cfg = cli.resolve_config(str(tmp_path), "offline-model", "openai", "fixture", "https://fixture.invalid/v1", None)
    output = StringIO()
    monkeypatch.setattr(cli, "console", Console(file=output, width=120, color_system=None))
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "w", encoding="utf-8") as writer:
        writer.write(f"{reply}\n{follow_up}\n/save\nq\n")
    with os.fdopen(read_fd, encoding="utf-8") as reader:
        monkeypatch.setattr(cli.sys, "stdin", reader)
        await cli._run(
            str(tmp_path), cfg, None, False, True, False, team_config_path=str(team),
            one_shot_prompt=initial, hold_after_run=hold,
        )

    expected_inputs = [{"role": "user", "content": initial}, {
        "role": "tool", "tool_call_id": "inventory-zone", "content": reply,
    }]
    if hold:
        expected_inputs.append({"role": "user", "content": follow_up})
    assert messages_sent == expected_inputs
    sessions = list(tmp_path.glob("session-*.jsonl"))
    assert len(sessions) == int(hold)
    assert initial_answer in output.getvalue()
    assert (follow_up_answer in output.getvalue()) is hold
    if hold:
        snapshot = OpenCollab.read_session_snapshot(sessions[0])
        assert snapshot["session_state"]["phase"] == "done"
        assert snapshot["messages"][-1]["content"] == follow_up_answer
