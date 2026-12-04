"""Scheduler answers belong to the latest completed turn."""

from __future__ import annotations

import asyncio
import errno
import time
from types import SimpleNamespace

import pytest

from opencollab.domain.pending import RowStatus
from opencollab.domain.session import SessionPhase
from tests.support.scheduler_awaiting_test_support import (
    ScriptedSession,
    build_scheduler,
    resume_done,
    suspend_spawning,
    terminal,
)


@pytest.mark.asyncio
async def test_suspended_followup_clears_the_previous_turn_answer():
    started, release = asyncio.Event(), asyncio.Event()

    async def complete_child(session):
        started.set()
        await release.wait()
        return await terminal("child answer")(session)

    lead = ScriptedSession("lead", [
        terminal("first answer"),
        suspend_spawning([("coder", "continue", "spawn-1")]),
        resume_done(lambda results: "followup " + results[0]),
    ])
    child = ScriptedSession("coder", [complete_child])
    scheduler, _events = build_scheduler(lead, [child])
    assert await scheduler.run("first task") == "first answer"
    scb = scheduler.table.get(0)
    assert scb.answer == "first answer"

    task = asyncio.create_task(scheduler.run("followup task"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert scb.state.phase is SessionPhase.AWAITING_EVENTS
        assert scb.answer is None
    finally:
        release.set()
        result = await asyncio.wait_for(task, 2)

    assert result == "followup child answer"
    assert scb.answer == result
    assert scheduler.table.get(1).answer == "child answer"


@pytest.mark.asyncio
async def test_child_checkpoint_failure_does_not_deliver_a_previous_turn_answer():
    checkpoint_error = OSError(errno.ENOSPC, "report checkpoint failed")

    async def fail_save(session):
        session.state.set_phase(SessionPhase.DONE)
        raise checkpoint_error

    async def read_failed_child(session):
        row = session.state.pending_events.rows["spawn-1"]
        assert row.status is RowStatus.FAILED
        assert row.result == row.error == f"Error: OSError: {checkpoint_error}"
        return await resume_done(lambda _results: "handled failure")(session)

    lead = ScriptedSession("lead", [
        suspend_spawning([("coder", "review again", "spawn-1")]),
        read_failed_child,
    ])
    child = ScriptedSession("coder", [fail_save])
    child.state.append_message({"role": "assistant", "content": "Prior turn report."})
    child.runner = SimpleNamespace(_completed_turn_output=(time.monotonic() - 1, "Prior turn report."))
    child.persistence_errors = (checkpoint_error,)
    scheduler, _events = build_scheduler(lead, [child])

    assert await scheduler.run("review the new report") == "handled failure"
