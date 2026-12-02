from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.application.scheduler import Scheduler
from opencollab.bootstrap import container
from opencollab.sdk import OpenCollab
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport

SOURCE = '''from pathlib import Path

from opencollab import workflow

async def write_report(ctx, args):
    Path(ctx.workspace_root, "report.txt").write_text("prepared report\\n")
    first = await ctx.agent("Prepare report summary.", tools=[])
    final = await ctx.agent("Write final title.", tools=[], over_budget_ok=args["one_more"])
    return {"summary": first, "title": final, "budget": ctx.budget.total}

@workflow(name="local-report")
async def main(ctx, args):
    if not args.get("candidate"):
        return await write_report(ctx, args)
    candidate = await ctx.candidate_workflow(write_report, args, label="report", budget=1000)
    await ctx.adopt_candidate(candidate)
    return {"candidate_output": candidate.output}
'''


@pytest.mark.parametrize(
    "scene", ["ordinary", "escape", "candidate", "inherited", "default-team-budget", "top-level", "unbounded"],
)
async def test_registered_team_workflow_budget_and_top_level_escape(tmp_path, monkeypatch, scene):
    workspace = tmp_path / "workspace"
    workflows = workspace / "workflows"
    workflows.mkdir(parents=True)
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", "")
    (workflows / "local_report.py").write_text(SOURCE)
    if scene == "candidate":
        for command in (
            ("init", "-q"), ("add", "workflows/local_report.py"),
            ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-qm", "Prepare workflow fixture"),
        ):
            subprocess.run(["git", *command], cwd=workspace, check=True, capture_output=True)
    config = tmp_path / "team.yaml"
    config.write_text(
        "entry: writer\nroles:\n  writer:\n    prompt: Writer\n"
        "    tools: [run_workflow]\n"
    )
    seen = {}
    calls = []
    inputs = {"one_more": scene != "ordinary", "candidate": scene == "candidate"}
    direct = scene in {"top-level", "unbounded"}

    class Model:
        def __init__(self, **kwargs):
            pass

        def context_window(self):
            return 200_000

        def estimate_request_tokens(self, messages, tools=None, **kwargs):
            return 10

        async def close(self):
            pass

        async def complete(self, messages, **kwargs):
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            if prompt == "Prepare report summary.":
                calls.append("summary")
                return LLMResponse(content="Report summary", usage=Usage(978, 22), finish_reason="stop")
            if prompt == "Write final title.":
                calls.append("title")
                return LLMResponse(content="Final title", usage=Usage(40, 10), finish_reason="stop")
            replies = [message for message in messages if message["role"] == "tool"]
            if not replies:
                arguments = {"name": "local-report", "args": inputs}
                if scene not in {"inherited", "default-team-budget"}:
                    arguments["budget"] = 1000
                call = {
                    "id": "local-report", "type": "function", "function": {
                        "name": "run_workflow", "arguments": json.dumps(arguments),
                    },
                }
                return LLMResponse(tool_calls=[call], finish_reason="tool_calls", usage=Usage(3, 2))
            seen.update(json.loads(replies[-1]["content"]))
            return LLMResponse(content="Report reviewed.", usage=Usage(3, 2), finish_reason="stop")

    if scene == "unbounded":
        monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", "true")
    client = OpenCollab(workspace, model="offline-model", config={"max_output_tokens": 128})
    if direct:
        result = await client.workflow(
            "local-report", inputs, llm=Model(), budget=None if scene == "unbounded" else 1000,
            limit_mode="environment" if scene == "unbounded" else "explicit",
            trace=False, artifacts=tmp_path / "artifacts", timeout=12,
        )
        seen.update(output=result.output, stop_reason=None, tokens=result.tokens)
    else:
        monkeypatch.setattr(container, "LLMClient", Model)
        result = await client.team(
            "Complete a local report.", config=config, budget=None if scene == "default-team-budget" else 6000,
            trace=False, artifacts=tmp_path / "artifacts", use_worktrees=False, timeout=12,
        )
    assert result.ok, (result.status, result.reason, result.error)
    assert (workspace / "report.txt").read_text() == "prepared report\n"
    allowed = direct or scene in {"inherited", "default-team-budget"}
    assert calls == (["summary", "title"] if allowed else ["summary"])
    expected_child_tokens = 1050 if allowed else 1000
    assert seen["tokens"] == expected_child_tokens
    assert result.tokens == expected_child_tokens + (0 if direct else 10)
    if scene == "candidate":
        assert seen["output"] == {"candidate_output": None}
        assert seen["agent_failures"][0]["exception_type"] == "WorkflowBudgetExceeded"
    elif allowed:
        assert seen["output"]["title"] == "Final title"
        assert seen["stop_reason"] is None
        if scene in {"inherited", "default-team-budget"}:
            assert seen["output"]["budget"] > seen["tokens"]
        elif scene == "unbounded":
            assert seen["output"]["budget"] is None
    else:
        assert seen["stop_reason"] == "budget_exceeded"


@pytest.mark.parametrize("worker_tokens, role_allowances, follow_up", [
    pytest.param(9_000, False, "full", id="shared-room"),
    pytest.param(13_700, False, "limited", id="shared-limited-output"),
    pytest.param(13_999, False, "stopped", id="shared-one-token-left"),
    pytest.param(14_000, False, "stopped", id="shared-exhausted"),
    pytest.param(14_000, True, "full", id="independent-allowances"),
])
async def test_registered_workflow_respects_live_team_budget(
    tmp_path, monkeypatch, worker_tokens, role_allowances, follow_up,
):
    workspace = tmp_path / "workspace"
    workflows = workspace / "workflows"
    workflows.mkdir(parents=True)
    worker_settled = workspace / "worker-settled"
    artifacts = tmp_path / "artifacts"
    usage_path = tmp_path / "usage.jsonl"
    config = tmp_path / "team.yaml"
    allowance = "budget: {tokens: 10000}\n" if role_allowances else ""
    config.write_text(
        "entry: lead\ncontext: no_history_compaction\n" + allowance + "roles:\n"
        "  lead:\n    model: lead-model\n    prompt: Coordinate inventory checks.\n"
        "    tools: [message_agent, run_workflow]\n"
        "  worker:\n    model: worker-model\n    prompt: Verify the inventory.\n    tools: []\n"
        "topology:\n  lead: [worker]\n  worker: []\n",
    )
    (workflows / "inventory.py").write_text('''import asyncio
import json
from pathlib import Path
from opencollab import workflow

@workflow(name="inventory")
async def inventory(ctx, inputs):
    first = await ctx.agent_run("Inventory preliminary.", tools=[])
    root = Path(ctx.workspace_root)
    while not (root / "worker-settled").exists():
        await asyncio.sleep(0.003)
    second = await ctx.agent_run("Inventory follow-up.", tools=[])
    outcome = {"first": first.output, "second": second.output, "status": second.status, "reason": second.reason,
               "spend": ctx.tokens_spent()}
    (root / "inventory-result.json").write_text(json.dumps(outcome))
    return outcome
''')
    entries = []
    follow_up_limits = []
    first_child_started = asyncio.Event()
    release = Scheduler._release_leases

    def settle_worker(scheduler, aid):
        release(scheduler, aid)
        if aid == 1:
            worker_settled.touch()

    def tool(body, call_id, name, arguments):
        body["choices"][0].update(
            finish_reason="tool_calls", message={"role": "assistant", "content": None, "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]},
        )

    async def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        prompts = [row["content"] for row in body["messages"] if row["role"] == "user"]
        replies = {row["tool_call_id"] for row in body["messages"] if row["role"] == "tool"}
        text, cost = "Team review complete.", 4
        if model == "worker-model":
            action = "worker"
            await first_child_started.wait()
            text, cost = "Worker response.", worker_tokens
        elif "Inventory preliminary." in prompts:
            action = "preliminary"
            first_child_started.set()
            text, cost = "Preliminary inventory prepared.", 2_000
        elif "Inventory follow-up." in prompts:
            action = "follow-up"
            text, cost = "Follow-up inventory prepared.", 7
            follow_up_limits.append(body["max_tokens"])
        elif "peer" not in replies:
            action = "lead-message"
            cost = 2_000
        elif "workflow" not in replies:
            action = "lead-workflow"
            cost = 2_000
        else:
            action = "lead-final"
        entries.append(action)
        response = completion_http_response(request, text=text).json()
        response["usage"] = {"prompt_tokens": cost - 2, "completion_tokens": 2, "total_tokens": cost}
        if action == "lead-message":
            tool(response, "peer", "message_agent", {
                "to_aid": 1, "summary": "inventory", "content": "Review independently.",
            })
        elif action == "lead-workflow":
            tool(response, "workflow", "run_workflow", {"name": "inventory", "args": {}})
        return http_response(request, 200, json=response)

    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    monkeypatch.setattr(Scheduler, "_release_leases", settle_worker)
    monkeypatch.setenv("OPENCOLLAB_WORKFLOWS_DIR", str(workflows))
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_path))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        workspace, model="lead-model", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "max_output_tokens": 128},
    )
    result = await client.team(
        "Review the inventory.", config=config, budget=None if role_allowances else 20_000, artifacts=artifacts,
        prebuild_team=True, serialize_turns=False, use_worktrees=False, trace=False, timeout=8,
    )
    stage = json.loads((workspace / "inventory-result.json").read_text())
    ledger = sum(json.loads(row)["usage"]["total_tokens"] for row in usage_path.read_text().splitlines())
    assert stage["first"] == "Preliminary inventory prepared."
    assert entries.count("worker") == entries.count("preliminary") == 1
    assert result.tokens == ledger
    if follow_up == "stopped":
        assert not follow_up_limits and "follow-up" not in entries
        reason = "team budget exceeded" if worker_tokens == 14_000 else "budget exhausted before model call"
        assert stage["status"] == "stopped" and stage["reason"].startswith(reason)
        assert stage["second"] == "" and stage["spend"] == 2_000
        assert result.tokens == worker_tokens + 6_000
    else:
        assert stage["status"] == "completed" and stage["second"] == "Follow-up inventory prepared."
        assert entries.count("follow-up") == 1
        if follow_up == "limited":
            limit, = follow_up_limits
            assert 0 < limit < 128
            assert result.tokens <= 20_000
        else:
            assert follow_up_limits == [128]
            lead_replies = entries.count("lead-final")
            # The failed peer can wake the lead once more with a stop notice.
            assert lead_replies in ({1, 2} if role_allowances else {1})
            assert result.ok and result.tokens == worker_tokens + 6_007 + 4 * lead_replies
