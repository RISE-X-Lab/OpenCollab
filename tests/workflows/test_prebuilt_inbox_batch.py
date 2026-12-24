"""Prebuilt teammates see messages queued while waiting for execution."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

from opencollab.application._scheduler_constants import MAX_TEAMMATE_DELIVERY_BYTES
from opencollab.bootstrap import load_session
from tests.support.paths import REPO_ROOT
from tests.support.prebuilt_team_test_support import _scheduler
from tests.support.session_characterization_test_support import FakeLLMClient, llm_response

TEAM = REPO_ROOT / "tests" / "fixtures" / "teams" / "team.handoff.experiment.yaml"


@pytest.fixture
async def team(tmp_path):
    scheduler, tracer = _scheduler(
        tmp_path, prebuild_team=True, serialize_turns=True, team_config_path=str(TEAM)
    )
    try:
        await scheduler.ensure_team_prebuilt()
        provider = FakeLLMClient([llm_response("acknowledged"), llm_response("next batch")])
        scheduler.lead_session.runner.llm = provider
        yield scheduler, provider
    finally:
        await scheduler.cleanup()
        tracer.close()


async def _wait_for_analyst(scheduler):
    while 0 not in scheduler._turn_waiters:
        await asyncio.sleep(0)


async def test_analyst_sees_both_handoff_and_verdict_after_waiting_for_turn(team, monkeypatch):
    scheduler, provider = team
    reserve = Mock(wraps=scheduler._reserve_message_budget)
    monkeypatch.setattr(scheduler, "_reserve_message_budget", reserve)
    delivered = []
    emit = scheduler.emit_scheduler_event

    async def record(event):
        if event.type == "agent_message_delivered":
            delivered.append((event.data["summary"], scheduler._locks[0].locked()))
        await emit(event)

    monkeypatch.setattr(scheduler, "emit_scheduler_event", record)
    async with scheduler._turn_gate(2):
        assert "queued" in await scheduler.send_message(1, 0, "handoff", "CODE_READY")
        turn = scheduler._tasks[0]
        await asyncio.wait_for(_wait_for_analyst(scheduler), 5)
        assert "queued" in await scheduler.send_message(2, 0, "verdict", "TESTS_PASS")
        assert scheduler._message_inbox[0][-1].content == "TESTS_PASS"
        assert not provider.calls

    await asyncio.wait_for(turn, 5)
    first = provider.calls[0]["messages"][-1]["content"]
    assert first.count("CODE_READY") == first.count("TESTS_PASS") == 1
    assert first.index("CODE_READY") < first.index("TESTS_PASS")
    assert len(provider.calls) == 1
    assert delivered == [("handoff", False), ("verdict", False)]
    assert not scheduler._message_inbox[0]
    assert not scheduler.lead_session.state.pending_user_messages
    reserve.assert_called_once_with(0)
    assert scheduler._current_turn_lease(0) is None


async def test_waiting_turn_respects_combined_delivery_limit(team):
    scheduler, provider = team
    body = "x" * (MAX_TEAMMATE_DELIVERY_BYTES // 2 - 1024)
    async with scheduler._turn_gate(2):
        for summary in ("first", "second", "third"):
            assert "queued" in await scheduler.send_message(1, 0, summary, body)
        first_turn = scheduler._tasks[0]
    await asyncio.wait_for(first_turn, 5)
    follow_up = scheduler._tasks.get(0)
    if follow_up is not None:
        await asyncio.wait_for(follow_up, 5)
    first, second = [call["messages"][-1]["content"] for call in provider.calls]
    assert 'count="2"' in first and 'summary="second"' in first
    assert 'summary="third"' not in first
    assert 'summary="third"' in second and 'summary="second"' not in second
    assert not scheduler.lead_session.state.pending_user_messages


async def test_extended_batch_survives_restore_before_session_claim(team, tmp_path, monkeypatch):
    scheduler, provider = team
    analyst = scheduler.lead_session
    path = str(tmp_path / "queued.json")
    run = analyst.run_loop

    async def checkpoint(*args):
        analyst.save(path)
        return await run(*args)

    monkeypatch.setattr(analyst, "run_loop", checkpoint)
    async with scheduler._turn_gate(2):
        await scheduler.send_message(1, 0, "handoff", "CODE_READY")
        await scheduler.send_message(2, 0, "verdict", "TESTS_PASS")
        turn = scheduler._tasks[0]
    await asyncio.wait_for(turn, 5)
    restored = load_session(path, agent=analyst.agent, llm=provider, env=analyst.env)
    queued = restored.state.pending_external_user_turn
    assert queued is not None
    assert queued["content"] == restored.state.messages[-1]["content"]
    assert "CODE_READY" in queued["content"] and "TESTS_PASS" in queued["content"]
    assert not restored.state.pending_user_messages


async def test_waiting_turn_rechecks_stop_notice_after_sender_restarts(team):
    scheduler, provider = team
    tester = scheduler._sessions[2]
    tester.runner.llm = FakeLLMClient([llm_response("restarted")])
    async with scheduler._turn_gate(1):
        await scheduler.send_message(1, 0, "handoff", "CODE_READY")
        tester.state.cancel("budget exhausted")
        scheduler._unanswered[2] = {0: "request"}
        await scheduler.notify_unanswered_senders(2, "budget exhausted")
        assert scheduler._message_inbox[0][0].kind == "stop_notice"
        await scheduler.send_message(1, 2, "retry", "try again")
        turns = list(scheduler._tasks.values())

    await asyncio.wait_for(asyncio.gather(*turns), 5)
    first = provider.calls[0]["messages"][-1]["content"]
    assert "CODE_READY" in first
    assert "budget exhausted" not in first
    assert scheduler.lead_session.state.pending_user_messages[0]["delivery_status"] == "rejected"
