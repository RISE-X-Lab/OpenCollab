import asyncio
import json

import pytest
from typer.testing import CliRunner

from opencollab import OpenCollab
from opencollab.adapters.cli.main import app as cli
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.bootstrap import build_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_run_test_support import tool_call


@pytest.mark.parametrize("save_at", ["text_delta", "error"])
def test_cli_reopens_a_truncated_response_with_its_tool_result_and_stop_reason(tmp_path, monkeypatch, save_at):
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "OPENCOLLAB_API_USAGE_LOG": str(tmp_path / "usage.jsonl"),
        "OPENCOLLAB_WIRE_PROTOCOL": "chat_completions",
        "OPENCOLLAB_LLM_STREAM_CHAT": "false",
        "OPENCOLLAB_LLM_MAX_RETRIES": "0",
        "OPENCOLLAB_BUDGET_NUDGE_MODE": "off",
        "OPENCOLLAB_WRITE_NUDGE_MODE": "off",
    }.items():
        monkeypatch.setenv(name, value)
    system = "Audit the inventory."
    old_request = "Read both yard counts and report the inventory."
    follow_up = "What parts of the audit did you finish?"
    partial = "The audit found 17 crates in the north yard and"
    answer = "The audit was cut off after reporting the north yard."
    note = "[Output truncated by the provider. Partial response preserved; session stopped.]"
    original_path = tmp_path / "truncated.json"
    provider = {
        "provider": "openai", "model": "fixture-model",
        "api_key": tmp_path.name, "base_url": "https://fixture.invalid/v1",
    }
    team = tmp_path / "team.yaml"
    team.write_text(
        f"entry: lead\nroles:\n  lead:\n    prompt: {system}\n    tools: [file_read]\n",
        encoding="utf-8",
    )
    (tmp_path / "counts.txt").write_text("north yard: 17 crates\nsouth yard: 42 crates\n", encoding="utf-8")
    reads = []
    execute_read = FileReadTool.execute_with_runtime

    async def read(tool, params, runtime):
        reads.append(params["path"])
        return await execute_read(tool, params, runtime)

    monkeypatch.setattr(FileReadTool, "execute_with_runtime", read)
    requests = []

    def peer(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        latest = messages[-1]
        if latest == {"role": "user", "content": follow_up}:
            return completion_http_response(request, text=answer, output_tokens=3)
        response = completion_http_response(request, text=partial, output_tokens=3).json()
        choice = response["choices"][0]
        if latest["role"] == "tool":
            choice["finish_reason"] = "length"
        else:
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=None, tool_calls=[
                tool_call("read-counts", "file_read", '{"path":"counts.txt"}'),
            ])
        return http_response(request, 200, json=response)

    install_sdk_transport(monkeypatch, "openai", peer)

    async def export():
        environment = local_environment(tmp_path)
        session = build_session(
            agent=Agent(name="lead", system_prompt=system, tools=[FileReadTool()], **provider),
            env=environment,
        )

        def observe(event):
            if event.type == save_at:
                session.save(str(original_path))

        session.event_bus.subscribe(observe)
        try:
            await session.add_user_message(old_request)
            assert await session.run_loop() == partial
        finally:
            await session.aclose()
            await environment.cleanup()

    asyncio.run(export())
    original = OpenCollab.read_session_snapshot(original_path)
    original_bytes = original_path.read_bytes()

    result = CliRunner().invoke(cli, [
        "--workspace", str(tmp_path), "--team-config", str(team), "--no-worktrees",
        "--provider", provider["provider"], "--model", provider["model"], "--base-url", provider["base_url"],
        "--api-key", provider["api_key"], "--session", str(original_path), "--prompt", follow_up,
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    assert answer in result.output
    assert reads == ["counts.txt"]
    assert len(requests) == 3
    original_tool = requests[1][-1]
    assert original_tool["tool_call_id"] == "read-counts"
    assert "south yard: 42 crates" in original_tool["content"]
    assert requests[2] == [
        *requests[1],
        {"role": "assistant", "content": partial},
        {"role": "system", "content": note},
        {"role": "user", "content": follow_up},
    ]
    state = original["session_state"]
    assert state["phase"] == "stopped"
    assert state["terminal_reason"] == "output truncated: provider reached its generation limit"
    assert original["messages"][state["completed_turn_start_message_index"]]["content"] == partial
    assert state["used_tokens"] == 10
    assert original_path.read_bytes() == original_bytes
    persisted, = (tmp_path / ".opencollab" / "sessions").glob("*/agent_0_*.json")
    finished = OpenCollab.read_session_snapshot(persisted)
    assert finished["session_state"]["used_tokens"] == 15
    assert [message["content"] for message in finished["messages"][-4:]] == [partial, note, follow_up, answer]
