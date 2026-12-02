"""Keep an accepted deferred submission in order across user admission."""

from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.tools.spawn import SpawnAgentTool
from opencollab.adapters.tools.submit import SubmitTool
from opencollab.application.event_bus import EventBus
from opencollab.application.scheduler import Scheduler
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.domain.session import SessionPhase
from opencollab.environments import local_environment
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


def _tool_response(request, *tools):
    body = completion_http_response(request).json()
    choice, = body["choices"]
    choice["finish_reason"] = "tool_calls"
    choice["message"].update(content=None, tool_calls=[
        {"id": key, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for key, name, arguments in tools
    ])
    return http_response(request, 200, json=body)


@pytest.mark.parametrize("scene", ["live", "reopened", "admission", "later-input", "no-submit"])
async def test_queued_user_turn_preserves_deferred_submission(tmp_path, monkeypatch, scene):
    reopened = scene in {"reopened", "admission"}
    queued = scene != "later-input"
    summary = None if scene == "no-submit" else "Audit complete with 42 intake records."
    followup = "Record the audited count from the previous report."
    source = tmp_path / "lead.json"
    output = tmp_path / "audit.txt"
    usage = tmp_path / "usage.jsonl"
    child_started, tool_recorded, finish_child, release_observer = (asyncio.Event() for _ in range(4))
    lead_requests, child_requests, handoff_snapshots = [], [], []
    active = turn = restored = None
    environment = local_environment(tmp_path)
    reopened_environment = local_environment(tmp_path) if reopened else None

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if messages[0]["content"] == "ROLE_CHILD":
            child_requests.append(messages)
            child_started.set()
            await finish_child.wait()
            return completion_http_response(request, text="Child reconciled the inventory.")
        lead_requests.append(messages)
        if len(lead_requests) == 1:
            tools = [("child-review", "spawn_agent", {"role": "auditor", "task": "Confirm the count."})]
            if summary is not None:
                tools.append(("submit-audit", "submit", {"summary": summary}))
            return _tool_response(request, *tools)
        if len(lead_requests) == 2:
            handoff_snapshots.append(OpenCollab.read_session_snapshot(active.auto_save_path))
            prior_report = summary is not None and any(
                row["role"] == "assistant" and row.get("content") == summary and not row.get("tool_calls")
                for row in messages
            )
            return _tool_response(request, ("write-count", "file_write", {
                "mode": "create", "path": output.name, "content": "42\n" if prior_report else "no prior report\n",
            }))
        return completion_http_response(request, text=output.read_text().strip())

    async def observe(event):
        target = "spawn_agent" if summary is None else "submit"
        if event.type == "tool_end" and event.data.get("tool") == target:
            tool_recorded.set()
            await release_observer.wait()

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    async with LLMClient(
        model="gpt-4o", provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1", max_retries=0,
    ) as client:
        class Factory:
            def build_spawn_session(self, *, role, aid, budget, task, **_options):
                return build_session(
                    agent=Agent(name=role, system_prompt="ROLE_CHILD", tools=[]),
                    llm=client, aid=aid, env=environment, max_budget_tokens=budget,
                    seed_user_messages=[{"role": "user", "content": task}],
                )

        class Pool:
            async def acquire(self, _role):
                return environment

            async def release(self):
                pass

        scheduler = Scheduler(session_factory=Factory(), worktree_pool=Pool(), event_sink=EventBus(),
                              max_budget_tokens=100_000)

        def lead_agent():
            return Agent(name="lead", system_prompt="ROLE_LEAD",
                         tools=[SpawnAgentTool(scheduler), SubmitTool(), *builtin_tools("file_write")])

        lead = build_session(
            agent=lead_agent(), llm=client, env=environment, event_sink=EventBus(observe),
            auto_save_path=str(source), max_budget_tokens=30_000,
        )
        active = lead
        scheduler.register_lead(lead)
        try:
            await lead.add_user_message("Audit the intake records.")
            turn = asyncio.create_task(lead.run_loop())
            await asyncio.wait_for(tool_recorded.wait(), 5)
            await asyncio.wait_for(child_started.wait(), 5)
            assert lead.state.submitted_summary == summary
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turn, 5)
            assert lead.phase is SessionPhase.STOPPED
            if queued:
                await lead.add_user_message(followup)
            if scene == "admission":
                await asyncio.gather(*lead.pending_cleanup_tasks)
                admitted = OpenCollab.read_session_snapshot(source)
                assert admitted["session_state"]["phase"] == "awaiting_events"
                assert admitted["session_state"]["submitted_summary"] == summary
            else:
                await lead.run_loop()
                assert lead.phase is SessionPhase.AWAITING_EVENTS
            snapshot = tmp_path / "suspended.json"
            lead.save(str(snapshot))
            saved = OpenCollab.read_session_snapshot(snapshot)
            assert saved["session_state"]["submitted_summary"] == summary
            assert saved["session_state"]["used_tokens"] == 4
            assert bool(saved["session_state"]["pending_external_user_turn"]) is queued
            if reopened:
                await scheduler.cleanup()
                restored = load_session(
                    str(snapshot), agent=lead_agent(), llm=client, env=reopened_environment,
                    auto_save_path=str(tmp_path / "restored.json"), max_budget_tokens=30_000,
                )
                active = restored
                answer = await asyncio.wait_for(restored.run_loop(), 5)
            else:
                finish_child.set()
                await asyncio.wait_for(scheduler.wait_until_terminal(0), 5)
                answer = scheduler.table.get(0).answer
            if not queued:
                assert answer == summary and len(lead_requests) == 1
                await active.add_user_message(followup)
                answer = await asyncio.wait_for(active.run_loop(), 5)

            assert len(child_requests) == 1 and len(lead_requests) == 3
            sent = lead_requests[1]
            tool_rows = [row for row in sent if row["role"] == "tool"]
            tool_ids = [row["tool_call_id"] for row in tool_rows]
            assert tool_ids == (["child-review", "submit-audit"] if summary else ["child-review"])
            assert tool_rows[0]["content"] == (
                "deferred child interrupted by session restore" if reopened else "Child reconciled the inventory."
            )
            assert sent[-1] == {"role": "user", "content": followup}
            if summary is not None:
                assert sent[-2] == {"role": "assistant", "content": summary}
                assert sent[-3]["tool_call_id"] == "submit-audit"
            else:
                assert sent[-2]["tool_call_id"] == "child-review"
            before_followup, = handoff_snapshots
            assert [row["tool_call_id"] for row in before_followup["messages"] if row["role"] == "tool"] == tool_ids
            finalized = OpenCollab.read_session_snapshot(active.auto_save_path)
            for checkpoint in (before_followup, finalized):
                answers = [row for row in checkpoint["messages"] if
                           row["role"] == "assistant" and row.get("content") == summary and not row.get("tool_calls")]
                assert len(answers) == int(summary is not None)
            assert before_followup["session_state"]["used_tokens"] == 4
            assert finalized["session_state"]["used_tokens"] == 12
            ledger = [json.loads(line) for line in usage.read_text().splitlines()]
            assert sum((row.get("usage") or {}).get("total_tokens", 0) for row in ledger) == (12 if reopened else 16)
            assert answer == ("42" if summary else "no prior report")
            assert output.read_text() == answer + "\n"
        finally:
            release_observer.set()
            finish_child.set()
            if turn is not None and not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
            if restored is not None:
                await restored.aclose()
            await scheduler.cleanup()
            await environment.cleanup()
            if reopened_environment is not None:
                await reopened_environment.cleanup()
