import asyncio
import json

from typer.testing import CliRunner

from opencollab import OpenCollab
from opencollab.adapters.cli.main import app as cli
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.bootstrap import build_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport
from tests.support.session_run_test_support import FakeLLM, llm_response, tool_call


def test_cli_reopen_resumes_tool_call_and_preserves_visible_final_answer(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "OPENCOLLAB_API_USAGE_LOG": str(tmp_path / "usage.jsonl"),
        "OPENCOLLAB_WIRE_PROTOCOL": "chat_completions",
        "OPENCOLLAB_LLM_STREAM_CHAT": "false",
        "OPENCOLLAB_LLM_MAX_RETRIES": "0",
        "OPENCOLLAB_BUDGET_NUDGE_MODE": "off",
        "OPENCOLLAB_WRITE_NUDGE_MODE": "off",
    }.items():
        monkeypatch.setenv(key, value)

    system = "Report inventory readings."
    old_request = "Read note.txt and report the count."
    new_request = "What is the report title?"
    tool_text = "I will read the note."
    old_answer = "The inventory count is 42."
    resumed_answer = "The saved read was interrupted."
    new_answer = "The report is called Orchard."
    (tmp_path / "note.txt").write_text("inventory count 42\n", encoding="utf-8")
    team = tmp_path / "team.yaml"
    team.write_text(f"entry: lead\nroles:\n  lead:\n    prompt: {system}\n    tools: [file_read]\n", encoding="utf-8")
    before_tool = tmp_path / "before-tool.json"
    visible_final = tmp_path / "visible-final.json"
    agent = Agent(name="lead", system_prompt=system, tools=[FileReadTool()])

    async def export_from_observer():
        model = FakeLLM([
            llm_response(content=tool_text, tool_calls=[tool_call("read", "file_read", '{"path":"note.txt"}')]),
            llm_response(content=old_answer, total_tokens=11),
        ])
        environment = local_environment(tmp_path)
        session = build_session(agent=agent, llm=model, env=environment)

        def observe(event):
            if event.type == "text_delta":
                session.save(str(before_tool if event.data["content"] == tool_text else visible_final))

        session.event_bus.subscribe(observe)
        try:
            await session.add_user_message(old_request)
            assert await session.run_loop() == old_answer
        finally:
            await session.aclose()
            await environment.cleanup()

    asyncio.run(export_from_observer())
    final = OpenCollab.read_session_snapshot(visible_final)
    assert final["session_state"]["phase"] == "handling_response"
    assert final["session_state"]["active_turn_start_message_index"] == 2
    assert [row["tool_call_id"] for row in final["messages"] if row["role"] == "tool"] == ["read"]
    assert final["messages"][-1]["content"] == old_answer

    for path, expected_requests in ((visible_final, [new_request]), (before_tool, [old_request, new_request])):
        calls = []

        def respond(request):
            messages = json.loads(request.content)["messages"]
            latest = next(row["content"] for row in reversed(messages) if row["role"] == "user")
            calls.append((latest, messages))
            answer = new_answer if latest == new_request else resumed_answer
            return completion_http_response(request, text=answer, output_tokens=5)

        saved_bytes = path.read_bytes()
        sessions = tmp_path / ".opencollab" / "sessions"
        before = set(sessions.glob("*/agent_0_*.json"))
        with monkeypatch.context() as provider:
            install_sdk_transport(provider, "openai", respond)
            result = CliRunner().invoke(cli, [
                "--workspace", str(tmp_path), "--team-config", str(team), "--no-worktrees",
                "--provider", "openai", "--model", "reopen-model", "--base-url", "https://fixture.invalid/v1",
                "--api-key", tmp_path.name, "--session", str(path), "--prompt", new_request,
            ])
        assert result.exit_code == 0, (result.output, result.exception)
        assert [prompt for prompt, _ in calls] == expected_requests
        if path == before_tool:
            tool_results = [row for row in calls[0][1] if row["role"] == "tool"]
            assert len(tool_results) == 1
            assert tool_results[0]["tool_call_id"] == "read"
            assert "interrupted by session restore" in tool_results[0]["content"]
        persisted, = set(sessions.glob("*/agent_0_*.json")) - before
        snapshot = OpenCollab.read_session_snapshot(persisted)
        assert [row["content"] for row in snapshot["messages"] if row["role"] == "assistant"] == [
            tool_text, resumed_answer if path == before_tool else old_answer, new_answer,
        ]
        assert snapshot["session_state"]["used_tokens"] == (19 if path == before_tool else 23)
        assert new_answer in result.output
        assert path.read_bytes() == saved_bytes
