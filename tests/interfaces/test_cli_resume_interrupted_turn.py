import asyncio
import json

from typer.testing import CliRunner

from opencollab import OpenCollab
from opencollab.adapters.cli.main import app as cli
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.bootstrap import build_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport
from tests.support.session_run_test_support import llm_response, tool_call


def test_cli_finishes_interrupted_tool_turn_before_accepting_follow_up(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_WIRE_PROTOCOL", "chat_completions")
    monkeypatch.setenv("OPENCOLLAB_LLM_STREAM_CHAT", "false")
    monkeypatch.setenv("OPENCOLLAB_LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    system = "Review the project."
    interrupted_prompt = "Read note.txt and report the inventory count."
    follow_up = "What is the project title?"
    recovered_answer = "The inventory count is 17."
    follow_up_answer = "The project title is Orchard."
    (tmp_path / "note.txt").write_text("inventory count 17\n")
    team = tmp_path / "team.yaml"
    team.write_text(f"entry: lead\nroles:\n  lead:\n    prompt: {system}\n    tools: [file_read]\n")

    reads = []
    execute_read = FileReadTool.execute_with_runtime

    async def count_read(tool, params, runtime):
        reads.append(params["path"])
        return await execute_read(tool, params, runtime)

    monkeypatch.setattr(FileReadTool, "execute_with_runtime", count_read)
    source = tmp_path / "source.json"
    interrupted = tmp_path / "interrupted.json"
    journal = interrupted.with_suffix(".json.journal")

    async def record_interrupted_turn():
        next_request = asyncio.Event()
        responses = iter([
            llm_response(content="Project title saved.", total_tokens=7),
            llm_response(
                tool_calls=[tool_call("read-note", "file_read", '{"path":"note.txt"}')],
                finish_reason="tool_calls", total_tokens=11,
            ),
        ])

        class OriginalModel:
            async def complete(self, messages, **kwargs):
                response = next(responses, None)
                if response is not None:
                    return response
                next_request.set()
                await asyncio.Future()

        env = local_environment(tmp_path)
        session = build_session(
            agent=Agent(name="lead", system_prompt=system, model="original-model", tools=builtin_tools("file_read")),
            env=env, llm=OriginalModel(), auto_save_path=str(source),
        )
        turn = None
        try:
            await session.add_user_message("Record Orchard as the project title.")
            assert await session.run_loop() == "Project title saved."
            await session.add_user_message(interrupted_prompt)
            await asyncio.wait_for(asyncio.gather(*session.event_bus.pending_tasks), timeout=5)
            turn = asyncio.create_task(session.run_loop())
            await asyncio.wait_for(next_request.wait(), timeout=5)
            await asyncio.wait_for(asyncio.gather(*session.event_bus.pending_tasks), timeout=5)
            interrupted.write_bytes(source.read_bytes())
            journal.write_bytes(source.with_suffix(".json.journal").read_bytes())
        finally:
            if turn is not None:
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
            await session.aclose()
            await env.cleanup()

    asyncio.run(record_interrupted_turn())
    snapshot = OpenCollab.read_session_snapshot(interrupted)
    assert snapshot["session_state"]["phase"] in {"autosaving", "precheck", "calling_llm"}
    assert snapshot["session_state"]["pending_external_user_turn"] is None
    assert snapshot["session_state"]["active_turn_start_message_index"] == 4
    assert snapshot["messages"][-1]["tool_call_id"] == "read-note"
    saved_bytes = interrupted.read_bytes(), journal.read_bytes()
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        answer = recovered_answer if body["messages"][-1]["role"] == "tool" else follow_up_answer
        return completion_http_response(request, text=answer, output_tokens=5)

    install_sdk_transport(monkeypatch, "openai", respond)
    result = CliRunner().invoke(cli, [
        "--workspace", str(tmp_path), "--team-config", str(team), "--no-worktrees",
        "--provider", "openai", "--model", "reopen-model", "--base-url", "https://fixture.invalid/v1",
        "--api-key", tmp_path.name, "--session", str(interrupted), "--prompt", follow_up,
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    assert [request["model"] for request in requests] == ["reopen-model", "reopen-model"]
    first, second = [request["messages"] for request in requests]
    assert first[-1]["tool_call_id"] == "read-note"
    assert "inventory count 17" in first[-1]["content"]
    assert first[-3] == {"role": "user", "content": interrupted_prompt}
    assert second == [
        *first, {"role": "assistant", "content": recovered_answer}, {"role": "user", "content": follow_up},
    ]
    transcript_lines = [
        line.strip() for line in result.output.splitlines()
        if any(text in line for text in (recovered_answer, follow_up, follow_up_answer))
    ]
    assert transcript_lines == [
        f"◆ {recovered_answer}", f"❯ {follow_up}", f"◆ {follow_up_answer}",
    ]
    assert reads == ["note.txt"]
    assert (interrupted.read_bytes(), journal.read_bytes()) == saved_bytes

    persisted, = (tmp_path / ".opencollab" / "sessions").glob("*/agent_0_*.json")
    finished = OpenCollab.read_session_snapshot(persisted)
    assert finished["session_state"]["used_tokens"] == 32
    assert finished["session_state"]["active_turn_start_message_index"] is None
    assert [message["content"] for message in finished["messages"][-3:]] == [
        recovered_answer, follow_up, follow_up_answer,
    ]
