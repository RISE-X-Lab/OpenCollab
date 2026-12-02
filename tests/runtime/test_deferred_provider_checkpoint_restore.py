"""Recover a claimed follow-up at its provider handoff before starting a new turn."""

from __future__ import annotations

import asyncio
import json
import shutil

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
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("submitted", [False, True], ids=["ordinary-tools", "deferred-submit"])
@pytest.mark.parametrize("checkpoint", ["autosaving", "calling_llm", "done"])
async def test_provider_checkpoint_finishes_claimed_turn_before_new_input(tmp_path, monkeypatch, submitted, checkpoint):
    initial, queued, next_input = "Audit intake records.", "Record the count.", "Verify the final total."
    summary, queued_answer, next_answer = "Audit finished with 42 entries.", "Count recorded.", "Final total verified."
    source = tmp_path / "lead.json"
    handoff = tmp_path / "handoff.json"
    resumed_path = tmp_path / "resumed.json"
    usage = tmp_path / "usage.jsonl"
    child_entered, tool_accepted, finish_child, release_observer = (asyncio.Event() for _ in range(4))
    original_requests, resumed_requests = [], []
    resuming = False
    lead = first_turn = original = reopened = None
    environment = local_environment(tmp_path)

    def copy_snapshot():
        shutil.copyfile(source, handoff)
        journal = source.with_suffix(".json.journal")
        if journal.exists():
            shutil.copyfile(journal, handoff.with_suffix(".json.journal"))

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if messages[0]["content"] == "ROLE_CHILD":
            child_entered.set()
            await finish_child.wait()
            return completion_http_response(request, text="Child reconciled the inventory.")
        if not original_requests:
            original_requests.append(messages)
            calls = [("child-review", "spawn_agent", {"role": "auditor", "task": "Confirm the count."})]
            if submitted:
                calls.append(("submit-audit", "submit", {"summary": summary}))
            body = completion_http_response(request).json()
            choice, = body["choices"]
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=None, tool_calls=[{
                "id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
            } for identity, name, args in calls])
            return http_response(request, 200, json=body)
        if resuming:
            resumed_requests.append(messages)
        else:
            original_requests.append(messages)
            if checkpoint == "autosaving":
                copy_snapshot()
            elif checkpoint == "calling_llm":
                lead.save(str(handoff))
        answer = queued_answer if messages[-1]["content"] == queued else next_answer
        return completion_http_response(request, text=answer)

    async def observe(event):
        if event.type == "tool_end" and event.data.get("tool") == ("submit" if submitted else "spawn_agent"):
            tool_accepted.set()
            await release_observer.wait()

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    try:
        async with LLMClient(
            model="gpt-4o", provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
            max_retries=0,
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

            def scheduler():
                return Scheduler(
                    session_factory=Factory(), worktree_pool=Pool(), event_sink=EventBus(), max_budget_tokens=100_000,
                )

            original = scheduler()
            lead = build_session(
                agent=Agent(name="lead", system_prompt="ROLE_LEAD", tools=[SpawnAgentTool(original), SubmitTool()]),
                llm=client, env=environment, event_sink=EventBus(observe),
                auto_save_path=str(source), max_budget_tokens=30_000,
            )
            original.register_lead(lead)
            await lead.add_user_message(initial)
            first_turn = asyncio.create_task(lead.run_loop())
            await asyncio.wait_for(tool_accepted.wait(), 5)
            await asyncio.wait_for(child_entered.wait(), 5)
            first_turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first_turn, 5)
            await lead.add_user_message(queued)
            await lead.run_loop()
            assert lead.phase is SessionPhase.AWAITING_EVENTS
            finish_child.set()
            await asyncio.wait_for(original.wait_until_terminal(0), 5)
            assert [rows[-1]["content"] for rows in original_requests] == [initial, queued]
            if checkpoint == "done":
                lead.save(str(source))
                copy_snapshot()

            stored = OpenCollab.read_session_snapshot(handoff)
            raw = stored["session_state"]
            assert raw["phase"] == checkpoint
            assert raw["pending_external_user_turn"] is None
            assert raw["pending_events"] == []
            assert raw["step_count"] >= 1
            assert raw["used_tokens"] == (8 if checkpoint == "done" else 4)
            assert raw["active_turn_start_message_index"] == (
                None if checkpoint == "done" else len(stored["messages"])
            )
            resuming = True
            restored = load_session(
                str(handoff), agent=Agent(name="lead", system_prompt="ROLE_LEAD", tools=[]),
                llm=client, env=environment, auto_save_path=str(resumed_path), max_budget_tokens=30_000,
            )
            assert restored.state.active_turn_start_message_index == raw["active_turn_start_message_index"]
            reopened = scheduler()
            reopened.register_lead(restored)
            assert await asyncio.wait_for(reopened.run(next_input), 5) == next_answer
            expected_requests = [next_input] if checkpoint == "done" else [queued, next_input]
            assert [rows[-1]["content"] for rows in resumed_requests] == expected_requests
            expected_tools = ["child-review", "submit-audit"] if submitted else ["child-review"]
            assert [r["tool_call_id"] for r in resumed_requests[0] if r["role"] == "tool"] == expected_tools

            saved = OpenCollab.read_session_snapshot(resumed_path)
            answers = [row["content"] for row in saved["messages"]
                       if row["role"] == "assistant" and row.get("content") and not row.get("tool_calls")]
            assert answers == ([summary] if submitted else []) + [queued_answer, next_answer]
            assert saved["session_state"]["used_tokens"] == 12
            ledger = [json.loads(line)["usage"]["total_tokens"] for line in usage.read_text().splitlines()]
            assert ledger == [4] * (4 if checkpoint == "done" else 5)
    finally:
        release_observer.set()
        finish_child.set()
        if first_turn is not None and not first_turn.done():
            first_turn.cancel()
            await asyncio.gather(first_turn, return_exceptions=True)
        if original is not None:
            await original.cleanup()
        if reopened is not None:
            await reopened.cleanup()
        await environment.cleanup()
