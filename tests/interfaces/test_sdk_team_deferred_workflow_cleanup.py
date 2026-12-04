from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm import retry
from opencollab.adapters.worktree_pool import WorktreePool
from tests.support.provider_sdk_http import http_response, install_sdk_transport
from tests.support.responses_provider_test_support import function_item, message_item
from tests.support.worktree_delivery_support import git, make_repo

WORKFLOW = '''
from opencollab import workflow

@workflow(name="inventory")
async def inventory(ctx, args):
    await ctx.agent_run("Count the inventory rows.", tools=[])
    validation = await ctx.agent_run("Validate the inventory units.", tools=[], timeout=30)
    return validation.output
'''

TEAM = """entry: lead
roles:
  lead:
    model: lead-demo
    prompt: Coordinate the inventory.
    tools: [spawn_agent]
  reviewer:
    model: review-demo
    prompt: Review the totals.
    tools: []
  inventory:
    model: inventory-demo
    prompt: Count the units.
    tools: [run_workflow]
topology:
  lead: [reviewer, inventory]
  reviewer: []
  inventory: []
"""


def _response(request, model, serial, items, tokens, error=None):
    status = "failed" if error else "completed"
    response = {
        "id": f"response-{serial}", "object": "response", "model": model,
        "status": status, "error": error, "incomplete_details": None, "output": items,
        "usage": {"input_tokens": tokens - 2, "output_tokens": 2, "total_tokens": tokens},
    }
    events = [{"type": "response.output_item.done", "output_index": index, "item": item}
              for index, item in enumerate(items)]
    events.append({"type": f"response.{status}", "response": response})
    return http_response(
        request, 200, headers={"Content-Type": "text/event-stream"},
        text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
    )


@pytest.mark.parametrize("scene", ["team-deadline", "caller-cancellation", "completed"])
async def test_team_releases_worktrees_when_nested_workflow_settles(tmp_path, monkeypatch, scene):
    source = make_repo(tmp_path / "source")
    workflows = source / "workflows"
    workflows.mkdir()
    (workflows / "inventory.py").write_text(WORKFLOW, encoding="utf-8")
    git(source, "add", "workflows/inventory.py")
    git(source, "commit", "-qm", "Add inventory workflow")
    team = tmp_path / "team.yaml"
    team.write_text(TEAM, encoding="utf-8")
    artifacts, ledger = tmp_path / "artifacts", tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(ledger))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    monkeypatch.setattr(retry, "extract_retry_after_seconds", lambda _: 0)
    monkeypatch.setattr(retry.random, "uniform", lambda *_: 0)

    count_started, reviewer_replied, retry_started, retry_cancelled, release_retry = (
        asyncio.Event() for _ in range(5)
    )
    requests = Counter()
    interrupted = scene != "completed"
    checkouts = {}
    acquire = WorktreePool.acquire

    async def observe_checkout(pool, role, **kwargs):
        environment = await acquire(pool, role, **kwargs)
        if role in {"lead", "reviewer", "inventory"}:
            checkouts[role] = Path(environment.workspace).resolve()
        return environment

    monkeypatch.setattr(WorktreePool, "acquire", observe_checkout)

    def call(call_id, tool_name, **arguments):
        return function_item(call_id, tool_name, json.dumps(arguments))

    async def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        items = body["input"]
        text = json.dumps(items)
        error = None
        results = {item["call_id"]: item["output"] for item in items if item.get("type") == "function_call_output"}
        if results:
            assert not interrupted
            if model == "lead-demo":
                assert results["reviewer"] == "Totals reviewed independently."
                assert "Inventory status recorded." in results["inventory"]
                purpose, tokens, output = "lead_final", 53, [message_item("Combined report delivered.")]
            else:
                assert model == "inventory-demo"
                assert "Late units reply." in results["inventory-workflow"]
                purpose, tokens, output = "inventory_final", 43, [message_item("Inventory status recorded.")]
        elif model == "lead-demo":
            purpose, tokens = "delegate", 11
            output = [call(role, "spawn_agent", role=role, task="Check inventory.")
                      for role in ("reviewer", "inventory")]
        elif model == "review-demo":
            purpose, tokens = "review", 13
            await count_started.wait()
            reviewer_replied.set()
            output = [message_item("Totals reviewed independently.")]
        elif "Count the inventory rows." in text:
            purpose, tokens = "count", 19
            count_started.set()
            await reviewer_replied.wait()
            output = [message_item("Counted 42 rows.")]
        elif "Validate the inventory units." not in text:
            purpose, tokens = "run_workflow", 17
            output = [call("inventory-workflow", "run_workflow", name="inventory", args={})]
        elif not requests["units_error"]:
            purpose, tokens = "units_error", 29
            error = {"code": "server_error", "message": "Unit validation temporarily unavailable."}
            output = []
        else:
            purpose, tokens = "units_retry", 31
            retry_started.set()
            while not release_retry.is_set():
                try:
                    await release_retry.wait()
                except asyncio.CancelledError:
                    retry_cancelled.set()
            output = [message_item("Late units reply.")]
        requests[purpose] += 1
        return _response(request, model, sum(requests.values()), output, tokens, error)

    def worktrees():
        return [Path(row.removeprefix("worktree ")) for row in
                git(source, "worktree", "list", "--porcelain").splitlines() if row.startswith("worktree ")]

    install_sdk_transport(monkeypatch, "openai", respond)
    app = OpenCollab(
        source, model="lead-demo", provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        config={"llm_max_retries": 1, "wire_protocol": "responses", "max_output_tokens": 256},
    )
    team_run = asyncio.create_task(app.team(
        "Return an inventory report.", config=team, artifacts=artifacts, trace=True,
        use_worktrees=True, isolation="worktree", budget=100_000,
        timeout=7 if scene == "team-deadline" else None,
        cleanup_timeout=0.15 if interrupted else 2,
    ))
    try:
        await asyncio.wait_for(retry_started.wait(), 8)
        assert checkouts.keys() == {"lead", "reviewer", "inventory"}
        assert set(worktrees()) == {source, *checkouts.values()}
        assert not team_run.done()
        if scene == "caller-cancellation":
            team_run.cancel()
        if interrupted:
            await asyncio.wait_for(retry_cancelled.wait(), 8)
        else:
            release_retry.set()
        if scene == "caller-cancellation":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(team_run), 8)
        else:
            result = await asyncio.wait_for(asyncio.shield(team_run), 8)
            outcome = (result.status, result.reason, result.output, result.tokens)
            if interrupted:
                assert outcome == ("stopped", "timeout", None, 89)
                assert result.metrics["session_quiesced"] is False
                assert any("execution tasks did not quiesce" in note for note in getattr(result.error, "__notes__", ()))
            else:
                assert outcome == ("completed", None, "Combined report delivered.", 216)
                assert result.metrics["session_quiesced"] is True

        if interrupted:
            assert {checkouts["lead"], checkouts["reviewer"]}.issubset(worktrees())
        release_retry.set()

        async def wait_for_release():
            while worktrees() != [source]:
                await asyncio.sleep(0.025)

        await asyncio.wait_for(wait_for_release(), 6)
        assert all(not checkout.exists() for checkout in checkouts.values())
        expected_requests = ("delegate", "review", "run_workflow", "count", "units_error", "units_retry")
        if not interrupted:
            expected_requests += ("inventory_final", "lead_final")
        assert requests == dict.fromkeys(expected_requests, 1)
        states = {path.stem.split("_")[1]: app.read_session_snapshot(path)["session_state"]
                  for path in artifacts.glob("agent_*.json")}
        lead = states["0"]
        phase = "stopped" if interrupted else "done"
        assert lead["phase"] == phase
        if interrupted:
            review, inventory = lead["pending_events"]
            assert (review["status"], review["result"]) == ("done", "Totals reviewed independently.")
            assert (inventory["status"], inventory["error"]) == (
                "failed", "Error: scheduler cleanup cancelled delegated work",
            )
        else:
            assert lead["pending_events"] == []
        manifest = json.loads((artifacts / "team.json").read_text(encoding="utf-8"))
        assert {row["role"]: row["phase"] for row in manifest["agents"]} == {
            "lead": phase, "reviewer": "done", "inventory": phase,
        }
        usage = [json.loads(line)["usage"]["total_tokens"] for line in ledger.read_text(encoding="utf-8").splitlines()]
        assert sum(usage) == sum(state["used_tokens"] for state in states.values()) == (120 if interrupted else 216)
    finally:
        release_retry.set()
        if not team_run.done():
            team_run.cancel()
        await asyncio.gather(team_run, return_exceptions=True)
