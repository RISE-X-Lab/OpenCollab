"""Characterization tests for Scheduler event emission.

Locks the event sequence emitted by Scheduler.spawn and
Scheduler.spawn_with_review. After refactoring the spawn/review lifecycle
flows through SchedulerEvent rather than synthetic SessionEvent tool_* events.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.autosave import AutoSaveSubscriber
from opencollab.application.event_bus import EventBus
from opencollab.application.scheduler import Scheduler
from opencollab.application.session_run import GenerationTimeoutError
from opencollab.bootstrap.session_factory import build_session
from opencollab.domain.agent import Agent
from opencollab.domain.events import SchedulerEvent, SessionRuntimeEvent
from opencollab.domain.scheduler import ReviewVerdict
from opencollab.domain.session import SessionPhase
from tests.support.team_event_test_support import (
    _build_scheduler,
    _FakeLeadSession,
    _FakeSessionFactory,
    _scheduler_events,
    _spawn_and_settle,
    run,
)


class _LeadWithAutosave(_FakeLeadSession):
    def __init__(self, path, subscriber):
        super().__init__()
        self.auto_save_path = path
        self.event_bus = EventBus(subscriber)
        self._subscriber = subscriber

    @property
    def pending_cleanup_tasks(self):
        return self.event_bus.pending_tasks

    @property
    def persistence_errors(self):
        return (self._subscriber.last_error,) if self._subscriber.last_error else ()


def test_cleanup_closes_session_resources_once():
    class ClosableLead(_FakeLeadSession):
        def __init__(self):
            super().__init__()
            self.close_calls = 0

        async def aclose(self):
            self.close_calls += 1

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    lead = ClosableLead()
    scheduler.register_lead(lead)

    run(scheduler.cleanup())

    assert lead.close_calls == 1

def test_cleanup_drains_queued_autosaves_before_final_snapshot(tmp_path):
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    save_path = str(tmp_path / "agent_0_lead.json")
    call_count = 0

    def stale_autosave() -> None:
        nonlocal call_count
        call_count += 1
        current = call_count
        if current == 1:
            first_started.set()
            assert release_first.wait(timeout=2.0)
        else:
            second_started.set()
            assert release_second.wait(timeout=2.0)
        with open(save_path, "w", encoding="utf-8") as handle:
            json.dump({"messages": [{"role": "assistant", "content": f"old-{current}"}]}, handle)

    subscriber = AutoSaveSubscriber(stale_autosave)

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    lead = _LeadWithAutosave(save_path, subscriber)
    scheduler.register_lead(lead)
    lead.state.append_message({"role": "assistant", "content": "latest state"})

    async def scenario():
        first_waiter = asyncio.create_task(
            lead.event_bus.emit(SessionRuntimeEvent(type="step_end"))
        )
        assert await asyncio.to_thread(first_started.wait, 1.0)
        second_waiter = asyncio.create_task(
            lead.event_bus.emit(SessionRuntimeEvent(type="step_end"))
        )
        await asyncio.gather(first_waiter, second_waiter)
        assert len(subscriber.pending_tasks) == 1

        cleanup = asyncio.create_task(scheduler.cleanup(cleanup_timeout=1.0))
        await asyncio.sleep(0.02)
        assert cleanup.done() is False
        release_first.set()
        assert await asyncio.to_thread(second_started.wait, 0.5)
        assert cleanup.done() is False
        release_second.set()
        await cleanup

    run(scenario())
    with open(save_path, encoding="utf-8") as handle:
        saved = json.load(handle)
    assert saved["messages"][-1]["content"] == "latest state"

def test_cleanup_surfaces_final_session_snapshot_failure(tmp_path):
    error = OSError("final snapshot failed")

    class FailingLead(_FakeLeadSession):
        def __init__(self):
            super().__init__()
            self.auto_save_path = str(tmp_path / "agent_0_lead.json")

        def save(self, path: str) -> None:
            raise error

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    scheduler.register_lead(FailingLead())

    with pytest.raises(
        RuntimeError,
        match="technical scheduler cleanup failed: session persistence failed",
    ) as caught:
        run(scheduler.cleanup())
    assert caught.value.__cause__ is error

def test_cleanup_reports_nonquiescent_autosave_before_late_release(tmp_path):
    started = threading.Event()
    release = threading.Event()
    save_path = str(tmp_path / "agent_0_lead.json")
    with open(save_path, "w", encoding="utf-8") as handle:
        json.dump({"messages": [{"role": "assistant", "content": "previous"}]}, handle)

    def late_autosave() -> None:
        started.set()
        assert release.wait(timeout=2.0)
        with open(save_path, "w", encoding="utf-8") as handle:
            json.dump({"messages": [{"role": "assistant", "content": "late-old"}]}, handle)

    subscriber = AutoSaveSubscriber(late_autosave)

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    lead = _LeadWithAutosave(save_path, subscriber)
    scheduler.register_lead(lead)
    lead.state.append_message({"role": "assistant", "content": "latest"})

    async def scenario():
        waiter = asyncio.create_task(
            lead.event_bus.emit(SessionRuntimeEvent(type="step_end"))
        )
        assert await asyncio.to_thread(started.wait, 1.0)
        await waiter

        with pytest.raises(
            RuntimeError,
            match="technical scheduler cleanup failed: session-owned tasks did not quiesce",
        ):
            await scheduler.cleanup(cleanup_timeout=0.01)
        with open(save_path, encoding="utf-8") as handle:
            assert json.load(handle)["messages"][-1]["content"] == "previous"

        pending = subscriber.pending_tasks
        assert pending
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        deferred = scheduler._deferred_worktree_release
        assert deferred is not None
        await asyncio.wait_for(asyncio.shield(deferred), 1)

    run(scenario())
    with open(save_path, encoding="utf-8") as handle:
        assert json.load(handle)["messages"][-1]["content"] == "latest"

def test_cleanup_surfaces_sticky_subscriber_persistence_error(tmp_path):
    error = OSError("background snapshot failed")

    def failed_autosave() -> None:
        raise error

    subscriber = AutoSaveSubscriber(failed_autosave)

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    lead = _LeadWithAutosave(str(tmp_path / "agent_0_lead.json"), subscriber)
    scheduler.register_lead(lead)

    async def scenario():
        await lead.event_bus.emit(SessionRuntimeEvent(type="step_end"))
        with pytest.raises(
            RuntimeError,
            match="technical scheduler cleanup failed: session persistence failed",
        ) as caught:
            await scheduler.cleanup()
        assert caught.value.__cause__ is error

    run(scenario())

def test_cleanup_bounds_blocking_final_snapshot_and_keeps_owner_visible(tmp_path):
    started = threading.Event()
    release = threading.Event()
    save_path = str(tmp_path / "agent_0_lead.json")

    class BlockingFinalLead(_FakeLeadSession):
        def __init__(self):
            super().__init__()
            self.auto_save_path = save_path

        def save(self, path: str) -> None:
            started.set()
            assert release.wait(timeout=2.0)
            super().save(path)

    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    lead = BlockingFinalLead()
    scheduler.register_lead(lead)
    lead.state.append_message({"role": "assistant", "content": "latest"})

    async def scenario():
        cleanup = asyncio.create_task(scheduler.cleanup(cleanup_timeout=0.01))
        assert await asyncio.to_thread(started.wait, 1.0)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.02)
        assert cleanup.done() is False
        with pytest.raises(
            RuntimeError,
            match="technical scheduler cleanup failed: session-owned tasks did not quiesce",
        ):
            await cleanup
        pending = scheduler._fallback_autosavers[0].pending_tasks
        assert pending
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)

    run(scenario())
    with open(save_path, encoding="utf-8") as handle:
        assert json.load(handle)["messages"][-1]["content"] == "latest"

def test_cleanup_surfaces_sticky_manifest_failure_after_later_success():
    scheduler, _ = _build_scheduler(None, {})
    error = OSError("first manifest failed")
    calls = 0

    def flaky_manifest() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error

    scheduler.set_manifest_writer(flaky_manifest)
    assert scheduler._write_manifest() is error
    assert scheduler._write_manifest() is None

    with pytest.raises(
        RuntimeError,
        match="technical scheduler cleanup failed: session persistence failed",
    ) as caught:
        run(scheduler.cleanup())
    assert caught.value.__cause__ is error

def test_cleanup_surfaces_final_manifest_failure():
    scheduler, _ = _build_scheduler(None, {})
    error = OSError("final manifest failed")

    def failed_manifest() -> None:
        raise error

    scheduler.set_manifest_writer(failed_manifest)
    with pytest.raises(
        RuntimeError,
        match="technical scheduler cleanup failed: session persistence failed",
    ) as caught:
        run(scheduler.cleanup())
    assert caught.value.__cause__ is error

def test_cleanup_bounds_blocking_final_manifest_and_keeps_owner_visible():
    scheduler, _ = _build_scheduler(None, {})
    started = threading.Event()
    release = threading.Event()

    def blocking_manifest() -> None:
        started.set()
        assert release.wait(timeout=2.0)

    scheduler.set_manifest_writer(blocking_manifest)

    async def scenario():
        cleanup = asyncio.create_task(scheduler.cleanup(cleanup_timeout=0.01))
        assert await asyncio.to_thread(started.wait, 1.0)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.02)
        with pytest.raises(
            RuntimeError,
            match="technical scheduler cleanup failed: session-owned tasks did not quiesce",
        ):
            await cleanup
        assert scheduler._manifest_subscriber is not None
        pending = scheduler._manifest_subscriber.pending_tasks
        assert pending
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)

    run(scenario())

def test_team_cleanup_tracks_abandoned_provider_task_until_exit():
    class CancellationResistantLLM:
        def __init__(self):
            self.cancel_seen = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(self, messages, tools=None, temperature=0.0, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancel_seen.set()
                while not self.release.is_set():
                    try:
                        await self.release.wait()
                    except asyncio.CancelledError:
                        continue
                raise

    llm = CancellationResistantLLM()
    session = build_session(
        agent=Agent(
            name="lead",
            system_prompt="sys",
            tools=[],
            model="test-model",
            provider="test",
        ),
        llm=llm,
        llm_timeout=0.01,
    )
    scheduler = Scheduler(
        session_factory=_FakeSessionFactory({}),
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(),
    )
    scheduler.register_lead(session)

    async def scenario():
        await session.add_user_message("trigger provider timeout")
        with pytest.raises(GenerationTimeoutError):
            await session.run_loop()
        await asyncio.wait_for(llm.cancel_seen.wait(), timeout=0.5)
        assert session.pending_cleanup_tasks
        terminal_reason = session.state.terminal_reason

        pending = session.pending_cleanup_tasks
        try:
            with pytest.raises(
                RuntimeError,
                match="technical scheduler cleanup failed: session-owned tasks did not quiesce",
            ):
                await scheduler.cleanup(cleanup_timeout=0.01)
            assert pending
            assert session.state.phase is SessionPhase.ERROR
            assert session.state.terminal_reason == terminal_reason
        finally:
            llm.release.set()
            await asyncio.gather(*pending, return_exceptions=True)
        assert session.pending_cleanup_tasks == ()
        assert session.state.phase is SessionPhase.ERROR
        assert session.state.terminal_reason == terminal_reason

    run(scenario())

def test_spawn_with_review_emits_review_lifecycle_around_spawns(monkeypatch):
    scheduler, events = _build_scheduler(
        monkeypatch,
        {
            "coder": ["implemented X"],
            "reviewer": ["Looks good.\nVERDICT: PASS"],
        },
    )

    result = run(scheduler.spawn_with_review(0, "write a function", max_iterations=3))

    assert "PASSED after 1 iteration" in result
    assert "implemented X" in result

    seq = _scheduler_events(events)
    types = [e.type for e in seq]
    assert "review_started" in types
    assert "review_completed" in types
    assert "agent_spawned" in types
    assert "agent_completed" in types

def test_spawn_with_review_iterates_when_reviewer_fails(monkeypatch):
    scheduler, events = _build_scheduler(
        monkeypatch,
        {
            "coder": ["v1 impl", "v2 impl"],
            "reviewer": [
                "Issues found.\nVERDICT: FAIL",
                "All good.\nVERDICT: PASS",
            ],
        },
    )

    result = run(scheduler.spawn_with_review(0, "write fn", max_iterations=3))

    assert "PASSED after 2 iteration" in result
    assert "v2 impl" in result

    seq = _scheduler_events(events)
    review_loops = [e for e in seq if e.type in ("review_started", "review_completed")]
    assert [e.type for e in review_loops] == [
        "review_started",
        "review_completed",
        "review_started",
        "review_completed",
    ]
    assert review_loops[0].data["iteration"] == 1
    assert review_loops[1].data["verdict"] == "FAIL"
    assert review_loops[2].data["iteration"] == 2
    assert review_loops[3].data["verdict"] == "PASS"

    factory = scheduler._session_factory
    second_coder_task = [task for role, task in factory.built_tasks if role == "coder"][1]
    assert "v1 impl" in second_coder_task
    assert "Reapply the previous implementation" in second_coder_task

def test_spawn_with_review_retains_final_reviewer_feedback(monkeypatch):
    scheduler, _ = _build_scheduler(
        monkeypatch,
        {
            "coder": ["final implementation"],
            "reviewer": ["Critical race remains.\nVERDICT: FAIL"],
        },
    )

    result = run(scheduler.spawn_with_review(0, "write fn", max_iterations=1))

    assert "final implementation" in result
    assert "Last reviewer feedback:\nCritical race remains.\nVERDICT: FAIL" in result

def test_spawn_with_review_returns_artifact_when_reviewer_spawn_fails(monkeypatch):
    scheduler, events = _build_scheduler(
        monkeypatch,
        {"coder": ["recoverable implementation"]},
    )
    real_spawn = scheduler.spawn

    async def fail_reviewer(parent_aid, role, task, context="", **kwargs):
        if role == "reviewer":
            raise RuntimeError("reviewer infrastructure unavailable")
        return await real_spawn(parent_aid, role, task, context, **kwargs)

    monkeypatch.setattr(scheduler, "spawn", fail_reviewer)

    result = run(scheduler.spawn_with_review(0, "write fn", max_iterations=1))

    assert "recoverable implementation" in result
    assert "Failure stage: reviewer_spawn" in result
    assert "reviewer infrastructure unavailable" in result
    review_events = [
        event.type
        for event in _scheduler_events(events)
        if event.type.startswith("review_")
    ]
    assert review_events == ["review_started", "review_completed"]

@pytest.mark.parametrize("failure_mode", ["wait", "terminal"])
def test_spawn_with_review_retains_prior_artifact_when_next_coder_is_empty(
    monkeypatch,
    failure_mode,
):
    scheduler, _ = _build_scheduler(
        monkeypatch,
        {
            "coder": ["best first implementation", ""],
            "reviewer": ["Needs another fix.\nVERDICT: FAIL"],
        },
    )
    real_wait = scheduler.wait_until_terminal
    coder_waits = 0

    async def fail_empty_second_coder(aid):
        nonlocal coder_waits
        scb = scheduler.table.get(aid)
        is_coder = scb is not None and scb.agent.name == "coder"
        if is_coder:
            coder_waits += 1
        await real_wait(aid)
        if not is_coder or coder_waits != 2:
            return
        assert scb is not None
        scb.result = ""
        if failure_mode == "wait":
            raise RuntimeError("second coder wait failed")
        scb.state.fail("second coder terminal failed")

    monkeypatch.setattr(scheduler, "wait_until_terminal", fail_empty_second_coder)

    result = run(scheduler.spawn_with_review(0, "write fn", max_iterations=2))

    assert f"Failure stage: coder_{failure_mode}" in result
    assert "Last implementation:\nbest first implementation" in result
    assert "Last reviewer feedback:\nNeeds another fix.\nVERDICT: FAIL" in result

def test_spawn_with_review_passes_context_and_constraints_to_reviewer(monkeypatch):
    scheduler, _ = _build_scheduler(
        monkeypatch,
        {"coder": ["implemented parser"], "reviewer": ["VERDICT: PASS"]},
    )
    context = 'Preserve comments.\nSupport "Python 3.10" syntax.'

    result = run(
        scheduler.spawn_with_review(
            0,
            "implement parser",
            context=context,
            max_iterations=1,
        )
    )

    assert "PASSED after 1 iteration" in result
    factory = scheduler._session_factory
    assert factory.built_contexts == [("coder", context), ("reviewer", context)]
    reviewer_task = [task for role, task in factory.built_tasks if role == "reviewer"][0]
    assert "Original task:\nimplement parser" in reviewer_task
    assert f"Required context:\n{context}" in reviewer_task
    assert "Artifact to review:\nimplemented parser" in reviewer_task

def test_review_verdict_uses_only_the_final_nonempty_line():
    quoted_then_failed = (
        "The prompt mentioned VERDICT: PASS.\n"
        "The implementation still has a race.\n"
        "VERDICT: FAIL\n\n"
    )
    assert ReviewVerdict.parse(quoted_then_failed).passed is False
    assert ReviewVerdict.parse("Looks good.\nVERDICT: PASS\n").passed is True
    assert ReviewVerdict.parse("Looks good.\nVERDICT: PASS.\n").passed is True
    assert ReviewVerdict.parse("Looks good.\nVERDICT: PASS！\n").passed is True
    assert ReviewVerdict.parse("Looks good.\nVERDICT: PASS?\n").passed is False
    assert ReviewVerdict.parse("Looks good.\nVERDICT: PASS...\n").passed is False
    assert ReviewVerdict.parse("VERDICT: PASS\nTrailing prose").passed is False

def test_spawn_with_review_ignores_review_event_sink_failures(monkeypatch):
    factory = _FakeSessionFactory(
        {"coder": ["implemented"], "reviewer": ["VERDICT: PASS"]}
    )

    async def sink(event):
        if isinstance(event, SchedulerEvent) and event.type.startswith("review_"):
            raise RuntimeError("observer failed")

    scheduler = Scheduler(
        session_factory=factory,
        worktree_pool=WorktreePool(".", use_worktrees=False),
        event_sink=EventBus(sink),
    )
    scheduler.register_lead(_FakeLeadSession())

    result = run(scheduler.spawn_with_review(0, "write fn"))

    assert "PASSED after 1 iteration" in result

def test_spawn_with_review_restores_parent_turn_budget(monkeypatch):
    scheduler, _ = _build_scheduler(
        monkeypatch,
        {"coder": ["implemented"], "reviewer": ["VERDICT: PASS"]},
    )

    async def scenario() -> str:
        parent = scheduler.table.get(0)
        assert parent is not None
        parent.state.set_phase(SessionPhase.EXECUTING_TOOLS)
        scheduler._tasks[0] = asyncio.current_task()
        try:
            result = await scheduler.spawn_with_review(0, "write fn")
            assert 0 in scheduler._turn_lease
            assert scheduler.allocated_tokens <= scheduler._max_budget_tokens
            return result
        finally:
            scheduler._tasks.pop(0, None)

    assert "PASSED after 1 iteration" in run(scenario())

def test_external_spawn_with_review_preserves_seed_for_later_spawn(monkeypatch):
    scheduler, _ = _build_scheduler(
        monkeypatch,
        {
            "coder": ["implemented", "follow-up complete"],
            "reviewer": ["VERDICT: PASS"],
        },
    )

    async def scenario() -> None:
        result = await scheduler.spawn_with_review(0, "write fn")
        assert "PASSED after 1 iteration" in result
        aid = await scheduler.spawn(0, "coder", "later independent task")
        assert scheduler._session_factory.built[-1][1] > 0
        await scheduler._tasks[aid]

    run(scenario())

def test_spawn_does_not_emit_session_tool_events(monkeypatch):
    """Scheduler.spawn must not re-use session_runtime tool_start/tool_end semantics."""
    scheduler, events = _build_scheduler(monkeypatch, {"coder": ["ok"]})

    run(_spawn_and_settle(scheduler, 0, "coder", "x"))

    types = [getattr(e, "type", None) for e in events]
    assert "tool_start" not in types
    assert "tool_end" not in types

@pytest.mark.parametrize("stage", ["coder_spawn", "coder_wait", "reviewer_spawn", "reviewer_wait"])
@pytest.mark.parametrize("partial", ["", "partial recovery evidence"])
def test_second_review_iteration_preserves_failure_stage_and_available_evidence(
    monkeypatch, stage, partial,
):
    scheduler, events = _build_scheduler(
        monkeypatch,
        {
            "coder": ["first implementation", "second implementation"],
            "reviewer": ["first feedback\nVERDICT: FAIL", "VERDICT: PASS"],
        },
    )
    real_spawn = scheduler.spawn
    real_wait = scheduler.wait_until_terminal
    calls = {"coder": 0, "reviewer": 0}
    failed_role, failed_operation = stage.split("_")

    async def spawn(parent_aid, role, task, context="", **kwargs):
        calls[role] += 1
        if role == failed_role and calls[role] == 2 and failed_operation == "spawn":
            raise RuntimeError("role unavailable")
        return await real_spawn(parent_aid, role, task, context, **kwargs)

    async def wait(aid):
        await real_wait(aid)
        scb = scheduler.table.get(aid)
        role = scb.agent.name
        if role == failed_role and calls[role] == 2 and failed_operation == "wait":
            scb.result = partial
            raise RuntimeError("role unavailable")

    monkeypatch.setattr(scheduler, "spawn", spawn)
    monkeypatch.setattr(scheduler, "wait_until_terminal", wait)

    result = run(scheduler.spawn_with_review(0, "write fn", max_iterations=2))

    artifact = "second implementation" if failed_role == "reviewer" else "first implementation"
    feedback = "first feedback\nVERDICT: FAIL"
    if failed_operation == "wait" and partial:
        if failed_role == "coder":
            artifact = partial
        else:
            feedback = partial
    assert result == (
        "[Self-Collaboration: FAILED after 2 iteration(s)]\n\n"
        f"Failure stage: {stage}\n\n"
        "Failure reason: RuntimeError: role unavailable\n\n"
        f"Last implementation:\n{artifact}\n\n"
        f"Last reviewer feedback:\n{feedback}"
    )
    review_events = [
        (event.type, event.data)
        for event in _scheduler_events(events)
        if event.type.startswith("review_")
    ]
    assert review_events == [
        ("review_started", {"tool": "review_loop", "iteration": 1, "max": 2}),
        ("review_completed", {"tool": "review_loop", "iteration": 1, "verdict": "FAIL"}),
        ("review_started", {"tool": "review_loop", "iteration": 2, "max": 2}),
        ("review_completed", {"tool": "review_loop", "iteration": 2, "verdict": "FAIL"}),
    ]
