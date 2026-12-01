from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.tools.bash import BashTool
from opencollab.builtin_workflows import ReconstructionTask, register_task
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo
from tests.workflows.test_reconstruct_observation_delivery import execute

PROGRAM = """import json
import sys
from pathlib import Path

def solve(x):
    return EXPRESSION

if __name__ == "__main__":
    print(json.dumps([solve(x) for x in json.loads(sys.argv[1])]))
"""
CORRECT = PROGRAM.replace("EXPRESSION", "x + 3")
STALE = PROGRAM.replace("EXPRESSION", "7 if x == 4 else 11 if x == 8 else -1")


@pytest.mark.parametrize("scene", [
    "provider-before-write", "rejected-file-write", "rejected-shell-write",
    "provider-after-write", "provider-after-sidecar-write", "healthy-seed-approval",
    "silent-seed-approval", "reissued-write",
])
async def test_reconstruct_requires_a_coding_handoff_before_promoting(tmp_path, monkeypatch, scene):
    workspace = make_repo(tmp_path / "workspace")
    program = workspace / "candidate.py"
    content = STALE
    tool_name = "file_write"
    arguments = {"path": program.name, "mode": "create", "overwrite": True, "content": CORRECT}
    if scene in {"rejected-file-write", "reissued-write"}:
        if scene == "reissued-write":
            content = CORRECT
        arguments = {"path": program.name, "mode": "str_replace",
                     "old_str": "missing text", "new_str": "return x + 3"}
    elif scene == "rejected-shell-write":
        tool_name = "bash"
        arguments = {"command": "cp absent_revision.py candidate.py"}
    elif scene == "provider-after-sidecar-write":
        content = PROGRAM.replace("EXPRESSION", 'x + int(Path(__file__).with_suffix(".rate").read_text())')
        program.with_suffix(".rate").write_text("0", encoding="utf-8")
        arguments.update(path=program.with_suffix(".rate").name, content="3")
    elif scene in {"healthy-seed-approval", "silent-seed-approval"}:
        content = CORRECT
        tool_name = "file_read"
        arguments = {"path": program.name}
    program.write_text(content, encoding="utf-8")
    tool_results = []
    evaluations = []

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        replies = [message["content"] for message in messages if message["role"] == "tool"]
        tool_results.extend(replies)
        if scene == "provider-before-write" or (replies and scene.startswith("provider-after")):
            return http_response(request, 503, json={"error": {"message": "Test provider unavailable."}})
        text = "" if scene == "silent-seed-approval" else "Candidate ready."
        completed = completion_http_response(request, text=text)
        retry = scene == "reissued-write" and len(replies) == 1
        if replies and not retry:
            return completed
        command = (
            {"path": program.name, "mode": "create", "overwrite": True, "content": CORRECT}
            if retry else arguments
        )
        payload = completed.json()
        choice, = payload["choices"]
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[{
            "id": f"candidate-command-{len(replies)}", "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(command)},
        }])
        return http_response(request, 200, json=payload)

    async def evaluate(candidate: Path, inputs):
        values = await execute(candidate, inputs, workspace)
        evaluations.append(values)
        return [{"ok": True, "output": value} for value in values]

    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        workspace, provider="openai", model="test-model", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve", workspace=workspace,
        oracle=lambda x: x + 3, evaluate=evaluate, random_inputs=lambda *_: [4, 8],
        tools=(BashTool(),) if tool_name == "bash" else builtin_tools(tool_name),
    )
    result = await client.workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        budget=60_000, limit_mode="explicit", trace=False,
    )

    assert result.ok, result.reason
    if scene == "rejected-file-write":
        assert any("old_str not found" in reply for reply in tool_results)
    if scene == "rejected-shell-write":
        assert any(reply.startswith("Exit code: 1\n") for reply in tool_results), tool_results
    if scene.startswith("provider"):
        assert [item["status_code"] for item in result.agent_failures] == [503]
    if scene in {"provider-before-write", "rejected-file-write", "rejected-shell-write"}:
        assert result.output["promotions"] == 0
        assert result.output["final_program"] is None
        assert not evaluations and not list((workspace / ".oc_candidates").glob("*.py"))
        assert program.read_text(encoding="utf-8") == STALE
    else:
        assert result.output["promotions"] == 1
        assert result.output["final_program"] == "iter_001.py"
        assert evaluations == [[7, 11]] * 2
        assert await execute(program, [20], workspace) == [23]
