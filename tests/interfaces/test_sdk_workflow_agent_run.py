"""Public workflow sessions preserve profiles, ownership and execution results."""

from __future__ import annotations

import asyncio
import copy
import json
import subprocess

import pytest

from opencollab import OpenCollab, RunError
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.application.workflow import WorkflowBudgetExceeded
from opencollab.bootstrap import _workflow_runtime_session as wiring
from opencollab.bootstrap import container
from opencollab.bootstrap.single2_prompt import SINGLE2_SYSTEM_PROMPT
from opencollab.sdk import BudgetDecision, RunControl
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


class ReplyLLM:
    def __init__(self):
        self.calls = []
        self.closed = 0

    async def complete(self, messages, tools=None, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(tools), kwargs))
        return LLMResponse(content="finished", usage=Usage(4, 2), finish_reason="stop")

    def close(self):
        self.closed += 1

def client(path):
    path.mkdir(parents=True, exist_ok=True)
    return OpenCollab(path, model="test-model", config={"max_output_tokens": 128})

@pytest.mark.asyncio
async def test_real_workflow_creates_fresh_single2_sessions_and_uses_borrowed_llm(tmp_path, monkeypatch):
    llm = ReplyLLM()
    sessions = []
    build = wiring.build_session

    def capture(**kwargs):
        session = build(**kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(wiring, "build_session", capture)

    async def flow(ctx, _args):
        first = await ctx.agent_run("first group", tools=[], system_prompt="R6 exact prompt", max_steps=3)
        second = await ctx.agent_run("second group", tools=[], system_prompt="R6 exact prompt", max_steps=7)
        return first, second

    result = await client(tmp_path).workflow(
        flow, llm=llm, budget=10_000, concurrency=1, agent_profile="single2", trace=False,
    )
    assert result.ok
    first, second = result.output
    assert first.status == second.status == "completed"
    assert first.tokens == second.tokens == 6
    assert first.cleanup_complete and second.workspace_ready
    assert result.tokens == 12
    assert first.session_id != second.session_id
    assert [s.max_steps for s in sessions] == [3, 7]
    assert all(s.agent.system_prompt == "R6 exact prompt" for s in sessions)
    assert all(SINGLE2_SYSTEM_PROMPT not in c[0][0]["content"] for c in llm.calls)
    assert not any(m.get("content") == "first group" for m in llm.calls[1][0])
    assert llm.closed == 0

@pytest.mark.asyncio
async def test_shared_application_survives_between_real_tool_sessions(tmp_path):
    class EditingLLM(ReplyLLM):
        async def complete(self, messages, tools=None, **kwargs):
            response = await super().complete(messages, tools, **kwargs)
            if len(self.calls) == 1:
                return LLMResponse(tool_calls=[{
                    "id": "write-1", "type": "function", "function": {
                        "name": "file_write", "arguments": json.dumps({
                            "path": "shared.txt", "mode": "create", "content": "first group edit",
                        }),
                    },
                }], usage=Usage(4, 2), finish_reason="tool_calls")
            return response

    llm = EditingLLM()

    async def flow(ctx, _args):
        first = await ctx.agent_run("write the marker", tools=list(builtin_tools("file_write", headless=False)))
        assert (tmp_path / "shared.txt").read_text() == "first group edit"
        second = await ctx.agent_run("use the existing marker", tools=[])
        return first, second

    result = await client(tmp_path).workflow(flow, llm=llm, budget=10_000, agent_profile="single2")
    assert result.ok
    assert result.tokens == 18
    assert all(row.workspace_ready for row in result.output)

@pytest.mark.asyncio
async def test_explicit_finite_mode_survives_global_unbounded_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", "true")
    llm = ReplyLLM()

    async def finite(ctx, _args):
        assert ctx.budget.total == 5_000
        row = await ctx.agent_run("finish", budget=2_000, max_steps=2, tools=[])
        assert row.hard_budget_tokens == 2_000
        return row

    async def unlimited(ctx, _args):
        assert ctx.budget.total is None
        return await ctx.agent_run("finish", budget=2_000, tools=[])

    limited, ordinary = await asyncio.gather(
        client(tmp_path / "finite").workflow(
            finite, llm=llm, budget=5_000, limit_mode="explicit", agent_profile="single2",
        ),
        client(tmp_path / "unlimited").workflow(unlimited, llm=ReplyLLM(), budget=5_000),
    )
    assert limited.output.tokens == 6
    assert ordinary.output.hard_budget_tokens is None

@pytest.mark.asyncio
async def test_actual_grants_bound_competing_agent_runs(tmp_path):
    entered = 0
    ready = asyncio.Event()
    release = asyncio.Event()

    class HoldingLLM(ReplyLLM):
        async def complete(self, *args, **kwargs):
            nonlocal entered
            entered += 1
            if entered == 2:
                ready.set()
            await release.wait()
            return await super().complete(*args, **kwargs)

    async def flow(ctx, _args):
        calls = [asyncio.create_task(ctx.agent_run("work", tools=[], budget=2_000)) for _ in range(2)]
        await asyncio.wait_for(ready.wait(), 2)
        with pytest.raises(WorkflowBudgetExceeded):
            await ctx.agent_run("third", budget=100)
        release.set()
        return await asyncio.gather(*calls)

    result = await client(tmp_path).workflow(flow, llm=HoldingLLM(), budget=3_000, limit_mode="explicit")
    assert sorted(r.hard_budget_tokens for r in result.output) == [1_000, 2_000]
    assert result.tokens == 12

@pytest.mark.asyncio
async def test_stage_timeout_waits_for_late_usage_before_next_stage(tmp_path):
    class SlowFirstLLM(ReplyLLM):
        async def complete(self, messages, tools=None, **kwargs):
            if not self.calls:
                self.calls.append(([], [], {}))
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    await asyncio.sleep(.03)
                    return LLMResponse(content="late", usage=Usage(40, 20), finish_reason="stop")
            return await super().complete(messages, tools, **kwargs)

    async def flow(ctx, _args):
        first = await ctx.agent_run("first", tools=[], timeout=1, cleanup_timeout=1)
        assert first.cleanup_complete and first.workspace_ready
        assert first.tokens == 60
        second = await ctx.agent_run("second", tools=[])
        return first, second

    result = await client(tmp_path).workflow(flow, llm=SlowFirstLLM(), budget=10_000)
    assert result.ok
    assert result.output[0].reason == "timeout"
    assert result.tokens == 66


@pytest.mark.parametrize("mode", ["overrun", "fits", "cancel"])
async def test_agent_run_uses_one_cleanup_deadline(tmp_path, monkeypatch, mode):
    phase_delay = 0.06 if mode == "fits" else 0.4
    close_started = asyncio.Event()
    close_finished = asyncio.Event()
    requests = []
    events = []
    close = LLMClient.close

    async def respond(request):
        requests.append(request.url.path)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await asyncio.sleep(phase_delay)
            return completion_http_response(request, text="Inventory receipt.", output_tokens=5)

    async def close_slowly(model):
        close_started.set()
        await asyncio.sleep(phase_delay)
        await close(model)
        close_finished.set()

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setattr(LLMClient, "close", close_slowly)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    control = RunControl(on_event=events.append)

    async def flow(ctx, _inputs):
        call = asyncio.create_task(ctx.agent_run(
            "Record the inventory.", tools=[], timeout=0.8, cleanup_timeout=0.6, run_control=control,
        ))
        try:
            if mode == "cancel":
                await asyncio.wait_for(close_started.wait(), timeout=5)
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
                result = "cancelled"
            else:
                result = await call
                assert result.tokens == 7
                assert result.cleanup_complete is (mode == "fits")
                assert result.workspace_ready is (mode == "fits")
                expected = "timeout" if mode == "fits" else "cleanup incomplete"
                assert result.reason == expected
            assert close_started.is_set() and close_finished.is_set() is (mode == "fits")
            assert any(e.type == "cleanup_completed" for e in events) is (mode == "fits")
            await ctx.wait_for_pending_cleanup()
            return result
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

    api = OpenCollab(
        tmp_path, model="offline-model", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    result = await api.workflow(flow, budget=20_000, trace=False, timeout=7)
    assert result.ok and result.tokens == 7 and len(requests) == 1
    assert close_finished.is_set() and [event.type for event in events].count("cleanup_completed") == 1


@pytest.mark.asyncio
async def test_step_limit_is_reported_instead_of_success(tmp_path):
    class CallingLLM(ReplyLLM):
        async def complete(self, messages, tools=None, **kwargs):
            return LLMResponse(tool_calls=[{
                "id": "write", "type": "function", "function": {
                    "name": "file_write",
                    "arguments": json.dumps({"path": "one.txt", "mode": "create", "content": "edit"}),
                },
            }], usage=Usage(4, 2), finish_reason="tool_calls")

    async def flow(ctx, _args):
        return await ctx.agent_run(
            "edit then stop", tools=list(builtin_tools("file_write", headless=False)), max_steps=1,
        )

    result = await client(tmp_path).workflow(flow, llm=CallingLLM(), budget=10_000, agent_profile="single2")
    assert result.output.status == "stopped"
    assert "step limit" in result.output.reason
    assert result.output.steps == 1
    assert (tmp_path / "one.txt").exists()

@pytest.mark.asyncio
async def test_run_control_receives_actual_grant_and_matches_usage_events(tmp_path):
    seen = []
    events = []
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class Hold(ReplyLLM):
        async def complete(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
            await release.wait()
            return await super().complete(*args, **kwargs)

    def decide(snapshot):
        seen.append(snapshot)
        return BudgetDecision(snapshot.hard_budget_tokens)

    control = RunControl(initial_soft_budget_tokens=10, decide_budget=decide, on_event=events.append)

    async def flow(ctx, _args):
        pending = [asyncio.create_task(ctx.agent_run(
            "finish", tools=[], budget=2_000, system_prompt="brief", run_control=control,
        )) for _ in range(2)]
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        return await asyncio.gather(*pending)

    result = await client(tmp_path).workflow(flow, llm=Hold(), budget=3_000, limit_mode="explicit")
    assert result.ok
    assert {r.hard_budget_tokens for r in result.output} == {1_000, 2_000}
    assert {s.hard_budget_tokens for s in seen} == {1_000, 2_000}
    assert all(s.soft_budget_tokens <= s.hard_budget_tokens for s in seen)
    assert sum(e.data["total_tokens"] for e in events if e.type == "usage") == result.tokens == 12
    assert {e.session_id for e in events} == {r.session_id for r in result.output}

@pytest.mark.asyncio
async def test_explicit_mode_and_injected_llm_reach_candidate_child(tmp_path, monkeypatch):
    (tmp_path / "source.txt").write_text("initial\n")
    for args in (("init", "-q"), ("add", "source.txt"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "initial")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", "true")
    llm = ReplyLLM()

    async def flow(ctx, _args):
        async def nested(child, _inputs):
            assert child.budget.total == 2_000
            assert child.run_id == ctx.run_id
            return await child.agent_run("finish", tools=[], budget=1_000, system_prompt="brief")
        return await ctx.candidate_workflow(nested, {}, label="nested", budget=2_000)

    result = await client(tmp_path).workflow(
        flow, llm=llm, budget=5_000, limit_mode="explicit", agent_profile="single2",
    )
    assert result.ok
    assert result.output.output.hard_budget_tokens == 1_000
    assert result.tokens == 6
    assert llm.closed == 0

@pytest.mark.asyncio
async def test_incomplete_cleanup_stops_later_generation_and_verification(tmp_path):
    from opencollab.application.workflow import WorkflowEnvironmentRevoked

    class Late(ReplyLLM):
        async def complete(self, *args, **kwargs):
            try:
                await asyncio.sleep(.5)
            except asyncio.CancelledError:
                await asyncio.sleep(.1)
            return await super().complete(*args, **kwargs)

    async def flow(ctx, _args):
        first = await ctx.agent_run("first", tools=[], timeout=.01, cleanup_timeout=.01)
        assert not first.cleanup_complete and not first.workspace_ready
        with pytest.raises(WorkflowEnvironmentRevoked):
            await ctx.agent_run("second")
        with pytest.raises(WorkflowEnvironmentRevoked):
            await ctx.execute_verification(object(), {})
        return first

    result = await client(tmp_path).workflow(flow, llm=Late(), budget=10_000)
    assert result.ok
    assert result.output.reason == "cleanup incomplete"
    assert result.tokens == 6

@pytest.mark.asyncio
async def test_call_result_includes_cleanup_observer_failure_and_finishes_receiver(tmp_path):
    received = []

    def observer(event):
        received.append(event.type)
        if event.type == "cleanup_completed":
            raise RuntimeError("controlled receiver failure")

    async def flow(ctx, _args):
        result = await ctx.agent_run("finish", tools=[], run_control=RunControl(on_event=observer))
        assert received[-1] == "cleanup_completed"
        assert result.observation_errors and "controlled receiver failure" in result.observation_errors[0]
        return result

    llm = ReplyLLM()
    result = await client(tmp_path).workflow(flow, llm=llm, budget=10_000, agent_profile="single2")
    assert result.ok and result.output.cleanup_complete
    assert received.count("cleanup_completed") == 1
    assert llm.closed == 0

@pytest.mark.asyncio
@pytest.mark.parametrize("wait_boundary", ["stage", "observer", "workflow"])
async def test_cleanup_wait_deadline_leaves_owned_model_close_pending(tmp_path, monkeypatch, wait_boundary):
    started = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()
    receipt = tmp_path / "close-receipt.txt"
    events = []

    class LateClose(ReplyLLM):
        async def close(self):
            started.set()
            await release.wait()
            receipt.write_text("closed", encoding="utf-8")
            super().close()

    llm = LateClose()
    monkeypatch.setattr(container, "LLMClient", lambda **_kwargs: llm)

    def observe(event):
        events.append(event.type)
        if event.type == "cleanup_completed":
            completed.set()

    control = RunControl(on_event=observe)

    async def flow(ctx, _args):
        try:
            stage = await ctx.agent_run("finish", tools=[], run_control=control, cleanup_timeout=0.03)
            assert started.is_set()
            assert not stage.cleanup_complete and not stage.workspace_ready
            assert ctx.pending_cleanup_tasks
            assert not receipt.exists() and "cleanup_completed" not in events
            if wait_boundary == "observer":
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(ctx.wait_for_pending_cleanup(), 0.03)
            if wait_boundary == "workflow":
                return stage
        finally:
            if wait_boundary != "workflow":
                release.set()
        await ctx.wait_for_pending_cleanup()
        return stage

    workflow = client(tmp_path).workflow(
        flow, budget=10_000, trace=False, cleanup_timeout=0.04 if wait_boundary == "workflow" else 2,
    )
    try:
        if wait_boundary == "workflow":
            with pytest.raises(RunError, match="without finalized execution evidence"):
                await asyncio.wait_for(workflow, 5)
            assert not completed.is_set()
        else:
            result = await asyncio.wait_for(workflow, 5)
            assert result.ok and result.tokens == 6
            assert result.output.output == "finished"
            assert result.output.status == "failed" and result.output.reason == "cleanup incomplete"
    finally:
        release.set()
    await asyncio.wait_for(completed.wait(), 2)
    assert receipt.read_text(encoding="utf-8") == "closed"
    assert llm.closed == len(llm.calls) == events.count("cleanup_completed") == 1

@pytest.mark.asyncio
async def test_named_tools_work_without_a_workflow_profile(tmp_path):
    llm = ReplyLLM()

    async def flow(ctx, _args):
        return await ctx.agent_run("finish", tools="coding")

    result = await client(tmp_path).workflow(flow, llm=llm, budget=100_000)
    assert result.ok and result.output.status == "completed"
    assert "file_write" in {tool["function"]["name"] for tool in llm.calls[0][1]}

@pytest.mark.asyncio
async def test_cancelled_writer_cannot_race_a_later_verification(tmp_path):
    from opencollab.application.workflow import WorkflowEnvironmentRevoked

    started, release = asyncio.Event(), asyncio.Event()

    class LateWrite:
        name, description = "late_write", "write after controlled cleanup"
        parameters = {"type": "object", "properties": {}}

        def to_openai_schema(self):
            return {"type": "function", "function": {
                "name": self.name, "description": self.description, "parameters": self.parameters,
            }}

        async def execute_with_runtime(self, params, runtime):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                (tmp_path / "late.txt").write_text("settled")
                return "written"

    class WritingLLM(ReplyLLM):
        async def complete(self, messages, tools=None, **kwargs):
            return LLMResponse(tool_calls=[{
                "id": "write", "type": "function", "function": {"name": "late_write", "arguments": "{}"},
            }], usage=Usage(4, 2), finish_reason="tool_calls")

    async def flow(ctx, _args):
        owner = asyncio.create_task(ctx.agent_run("write", tools=[LateWrite()], cleanup_timeout=.02))
        try:
            await asyncio.wait_for(started.wait(), 2)
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            with pytest.raises(WorkflowEnvironmentRevoked):
                await ctx.execute_verification(object(), {})
        finally:
            release.set()
            await ctx.wait_for_pending_cleanup()
        return (tmp_path / "late.txt").read_text()

    result = await client(tmp_path).workflow(flow, llm=WritingLLM(), budget=10_000)
    assert result.ok and result.output == "settled"

@pytest.mark.asyncio
@pytest.mark.parametrize("late_write", [False, True])
async def test_concurrent_result_reports_shared_workspace_readiness(tmp_path, late_write):
    from opencollab.application.workflow import WorkflowEnvironmentRevoked

    slow_started, fast_started = asyncio.Event(), asyncio.Event()
    release_slow, release_fast = asyncio.Event(), asyncio.Event()
    marker = tmp_path / "marker.txt"
    marker.write_text("before")

    class LateWrite:
        name, description = "late_write", "write during controlled cancellation cleanup"
        parameters = {"type": "object", "properties": {}}

        def to_openai_schema(self):
            return {"type": "function", "function": {
                "name": self.name, "description": self.description, "parameters": self.parameters,
            }}

        async def execute_with_runtime(self, params, runtime):
            slow_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release_slow.wait()
                marker.write_text("after")
                return "written"

    class ConcurrentLLM(ReplyLLM):
        async def complete(self, messages, tools=None, **kwargs):
            if "slow" in str(messages[-1]["content"]):
                if late_write:
                    return LLMResponse(tool_calls=[{
                        "id": "late-write", "type": "function", "function": {
                            "name": "late_write", "arguments": "{}",
                        },
                    }], usage=Usage(4, 2), finish_reason="tool_calls")
                slow_started.set()
                await release_slow.wait()
            else:
                fast_started.set()
                await release_fast.wait()
            return await super().complete(messages, tools, **kwargs)

    async def flow(ctx, _args):
        calls = [
            asyncio.create_task(ctx.agent_run(
                "slow", tools=[LateWrite()] if late_write else [], budget=2_000,
                timeout=.1 if late_write else None, cleanup_timeout=.02,
                system_prompt="brief",
            )),
            asyncio.create_task(ctx.agent_run(
                "fast", tools=[], budget=2_000, system_prompt="brief",
            )),
        ]
        try:
            await asyncio.wait_for(slow_started.wait(), 2)
            await asyncio.wait_for(fast_started.wait(), 2)
            if not late_write:
                release_slow.set()
            first = await calls[0]
            release_fast.set()
            second = await calls[1]
            assert second.status == "completed"
            assert second.cleanup_complete
            assert second.workspace_ready is (not late_write)
            if late_write:
                assert first.reason == "cleanup incomplete"
                assert not first.cleanup_complete
                assert ctx.pending_cleanup_tasks
                assert marker.read_text() == "before"
                with pytest.raises(WorkflowEnvironmentRevoked):
                    await ctx.agent_run("next", tools=[], budget=100)
            else:
                assert first.status == "completed"
                assert first.cleanup_complete and first.workspace_ready
                assert not ctx.pending_cleanup_tasks
            return first, second
        finally:
            release_slow.set()
            release_fast.set()
            await asyncio.gather(*calls, return_exceptions=True)
            await ctx.wait_for_pending_cleanup()

    result = await client(tmp_path).workflow(
        flow, llm=ConcurrentLLM(), budget=5_000, concurrency=2,
        limit_mode="explicit", agent_profile="single2",
    )
    assert result.ok
    assert marker.read_text() == ("after" if late_write else "before")

@pytest.mark.asyncio
async def test_isolated_build_failure_reports_shared_workspace_readiness(tmp_path, monkeypatch):
    (tmp_path / "source.txt").write_text("initial\n")
    for args in (("init", "-q"), ("add", "source.txt"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "initial")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    acquired, release_build, release_provider = asyncio.Event(), asyncio.Event(), asyncio.Event()
    acquire = wiring.WorkflowSessionFactory.acquire_isolated_env

    async def hold_acquire(self, **kwargs):
        environment = await acquire(self, **kwargs)
        acquired.set()
        await release_build.wait()
        return environment

    monkeypatch.setattr(wiring.WorkflowSessionFactory, "acquire_isolated_env", hold_acquire)

    class LateLLM(ReplyLLM):
        async def complete(self, *args, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release_provider.wait()
                return await super().complete(*args, **kwargs)

    async def flow(ctx, _args):
        building = asyncio.create_task(ctx.agent_run(
            "invalid tools", tools="unknown-preset", isolation=True, budget=2_000,
        ))
        try:
            await asyncio.wait_for(acquired.wait(), 2)
            first = await ctx.agent_run("slow", tools=[], budget=2_000, timeout=.01, cleanup_timeout=.01)
            assert first.reason == "cleanup incomplete"
            release_build.set()
            failed = await building
            assert failed.status == "failed" and failed.reason == "build failed: ValueError"
            assert failed.cleanup_complete
            assert not failed.workspace_ready
            assert ctx.pending_cleanup_tasks
            return failed
        finally:
            release_build.set()
            release_provider.set()
            await asyncio.gather(building, return_exceptions=True)
            await ctx.wait_for_pending_cleanup()

    result = await client(tmp_path).workflow(
        flow, llm=LateLLM(), budget=5_000, concurrency=2, limit_mode="explicit",
    )
    assert result.ok
