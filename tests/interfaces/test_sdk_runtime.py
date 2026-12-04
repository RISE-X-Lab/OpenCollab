"""Integration tests for the thin SDK-to-bootstrap delegation layer."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
from enum import Enum
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunError, workflow
from opencollab.adapters import _env_local, _env_vm
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.adapters.storage import SessionStore
from opencollab.adapters.tools.bash import BashTool
from opencollab.application.workflow import WorkflowBudgetExceeded
from opencollab.bootstrap import (
    _workflow_runtime_execution as workflow_execution,
)
from opencollab.bootstrap import (
    programmatic,
)
from opencollab.bootstrap.programmatic import ProgrammaticLifecycleError, ProgrammaticResult
from opencollab.environments import VMConnection, VMEnvironment, local_environment
from opencollab.sdk import client as sdk_client
from tests.support.environment_test_support import local_environment_factory as local_environment_factory


class ReplyLLM:
    async def complete(self, messages, tools=None, temperature=0.0, **kwargs):
        return LLMResponse(
            content="finished",
            usage=Usage(input_tokens=4, output_tokens=2),
            finish_reason="stop",
        )

@pytest.mark.skipif(os.name != "posix", reason="POSIX shell required")
@pytest.mark.parametrize("stage", ["model", "command"])
async def test_agent_deadline_reports_timeout_after_owned_cleanup(tmp_path, stage):
    pid_file = tmp_path / "command.pid"

    class DeadlineLLM:
        async def complete(self, messages, **kwargs):
            if stage == "model":
                await asyncio.sleep(60)
                raise AssertionError("the run deadline should end the model wait")
            program = (
                "import os,time; from pathlib import Path; "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(60)"
            )
            return LLMResponse(
                tool_calls=[{
                    "id": "waiting-command", "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps({
                        "command": f"exec {shlex.quote(sys.executable)} -c {shlex.quote(program)}",
                        "timeout": 30,
                    })},
                }],
                usage=Usage(input_tokens=4, output_tokens=2),
                finish_reason="tool_calls",
            )

    result = await OpenCollab(tmp_path, model="fixture-model").agent(
        "Wait for the local operation.", tools=[BashTool()], llm=DeadlineLLM(),
        timeout=2, trace=False,
    )

    assert result.status == "stopped"
    assert result.reason == "timeout"
    assert isinstance(result.error, TimeoutError)
    assert result.metrics["outcome"] == "timed_out"
    assert result.metrics["execution_quiesced"] is True
    if stage == "command":
        pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

async def test_agent_uses_real_hardened_runtime_and_persists_evidence(
    tmp_path: Path,
) -> None:
    artifacts = tmp_path / "agent-run"
    result = await OpenCollab(tmp_path, model="model", provider="openai").agent(
        "finish once",
        tools=(),
        llm=ReplyLLM(),
        artifacts=artifacts,
        trace=False,
    )

    assert result.ok
    assert result.output == "finished"
    assert result.reason is None
    assert result.tokens == 6
    metrics = dict(result.metrics)
    assert re.fullmatch(r"agent-[0-9a-f]{32}", metrics.pop("run_id"))
    assert metrics == _completed_agent_metrics()
    assert result.artifacts == artifacts.resolve()
    assert (artifacts / ".opencollab-run").read_text() == "claimed\n"
    transcript = json.loads((artifacts / "agent.json").read_text())
    assert transcript["messages"][-1]["content"] == "finished"


async def test_agent_checkpoint_preserves_surrogate_escaped_filename(tmp_path: Path, monkeypatch) -> None:
    artifacts = tmp_path / "agent-run"
    snapshot = artifacts / "agent.json"
    filename = os.fsdecode(b"inventory-\xff.csv")
    prompt = f"Read {filename}."
    observed = []
    prompt_saved = asyncio.Event()
    loop = asyncio.get_running_loop()
    append = SessionStore.append_snapshot_delta

    def record_checkpoint(store, path, *, messages, **kwargs):
        append(store, path, messages=messages, **kwargs)
        if Path(path) == snapshot and any(
            row["role"] == "user" and row["content"] == prompt for row in messages
        ):
            loop.call_soon_threadsafe(prompt_saved.set)

    monkeypatch.setattr(SessionStore, "append_snapshot_delta", record_checkpoint)

    class InventoryLLM(ReplyLLM):
        async def complete(self, messages, **kwargs):
            await asyncio.wait_for(prompt_saved.wait(), 5)
            before_reply = OpenCollab.read_session_snapshot(snapshot)
            recorded = [row["content"] for row in before_reply["messages"] if row["role"] == "user"]
            observed.append((recorded, before_reply["session_state"]["used_tokens"]))
            assert next(row["content"] for row in messages if row["role"] == "user").startswith(prompt)
            return await super().complete(messages, **kwargs)

    result = await OpenCollab(tmp_path, model="inventory").agent(
        prompt, tools=[], llm=InventoryLLM(), artifacts=artifacts, trace=False,
    )

    assert result.ok and result.output == "finished" and result.tokens == 6
    assert observed == [([prompt], 0)]
    saved = OpenCollab.read_session_snapshot(snapshot)
    saved_prompt, = [row["content"] for row in saved["messages"] if row["role"] == "user"]
    assert saved_prompt.startswith(prompt)
    assert saved["session_state"]["used_tokens"] == 6
    assert b"\\udcff" in snapshot.read_bytes()


async def test_agent2_persists_string_enum_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Prompt(str, Enum):
        FINISH = "finish once"

    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    artifacts = tmp_path / "agent2-run"
    result = await OpenCollab(tmp_path, model="model", provider="openai").agent2(
        Prompt.FINISH, tools=(), llm=ReplyLLM(), artifacts=artifacts, trace=False,
    )

    assert result.status == "completed"
    assert result.output == "finished"
    path = artifacts / "agent.json"
    snapshot = OpenCollab.read_session_snapshot(path)
    assert any(row["content"] == Prompt.FINISH.value for row in snapshot["messages"] if row["role"] == "user")
    assert snapshot["messages"][-1]["content"] == "finished"
    assert path.with_suffix(".json.journal").read_bytes() == b""


async def test_client_resolves_config_once_and_delegates_plain_arguments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured = {}

    async def fake_run_agent(**kwargs):
        captured.update(kwargs)
        return ProgrammaticResult(
            output="done",
            status="completed",
            reason=None,
            tokens=7,
            artifacts=kwargs["artifacts"],
            metrics={"steps": 2},
        )

    monkeypatch.setattr(sdk_client, "run_agent", fake_run_agent)
    client = OpenCollab(
        tmp_path,
        model="unit-model",
        provider="openai",
        api_key="private-key",
        config={"budget": 123, "temperature": 0.7},
    )
    result = await client.agent(
        "do it",
        tools="read",
        max_steps=3,
        cleanup_timeout=4.0,
        artifacts=tmp_path / "evidence",
        trace=False,
    )

    assert result.output == "done"
    assert result.metrics == {"steps": 2}
    assert captured["workspace"] == str(tmp_path.resolve())
    assert captured["config"]["model"] == "unit-model"
    assert captured["config"]["api_key"] == "private-key"
    assert captured["max_tokens"] == 123
    assert captured["max_steps"] == 3
    assert captured["cleanup_timeout"] == 4.0
    assert captured["tools"] == "read"
    assert captured["artifacts"] == (tmp_path / "evidence").resolve()
    assert "private-key" not in repr(client)

    await client.agent("legacy", steps=4)
    assert captured["max_steps"] == 4

async def test_agent_forwards_all_llm_configuration_to_runtime_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured = {}

    async def fake_runtime(**kwargs):
        captured["agent"] = kwargs["agent"]
        raise RuntimeError("stop after composition")

    monkeypatch.setattr(programmatic, "_run_agent", fake_runtime)
    client = OpenCollab(
        tmp_path,
        config={
            "model": "unit-model",
            "provider": "openai",
            "wire_protocol": "responses",
            "context_window": 12_345,
            "max_output_tokens": 777,
            "temperature": 0.4,
            "top_p": 0.6,
            "thinking": True,
            "thinking_params": {"budget_tokens": 256},
            "reasoning_effort": "high",
            "llm_max_retries": 0,
            "llm_connect_timeout": 1.25,
            "llm_first_event_timeout": 2.5,
            "llm_stream_idle_timeout": 3.75,
            "provider_error_time_budget": 9.0,
            "llm_stream_chat": True,
        },
        environment=object(),
    )

    with pytest.raises(RuntimeError, match="stop after composition"):
        await client.agent("compose only", tools=(), trace=False)

    agent = captured["agent"]
    assert agent.wire_protocol == "responses"
    assert agent.context_window == 12_345
    assert agent.max_tokens_per_step == 777
    assert agent.temperature == 0.4
    assert agent.top_p == 0.6
    assert agent.thinking is True
    assert agent.thinking_params == {"budget_tokens": 256}
    assert agent.reasoning_effort == "high"
    assert agent.llm_max_retries == 0
    assert agent.llm_connect_timeout == 1.25
    assert agent.llm_first_event_timeout == 2.5
    assert agent.llm_stream_idle_timeout == 3.75
    assert agent.provider_error_time_budget == 9.0
    assert agent.llm_stream_chat is True

def _completed_agent_metrics() -> dict[str, object]:
    return {
        "steps": 1,
        "outcome": "completed",
        "phase": "done",
        "terminal_reason": "completed",
        "markup_recovered": 0,
        "session_quiesced": True,
        "environment_owned": True,
        "environment_cleanup_quiesced": True,
        "environment_quiesced": True,
        "cleanup_quiesced": True,
        "execution_quiesced": True,
        "agent_profile": "single2",
        "agent_tool_names": [],
    }

async def test_agent_does_not_claim_caller_owned_environment_quiescence(local_environment_factory,
    tmp_path: Path,
) -> None:
    environment = local_environment_factory(str(tmp_path))
    result = await OpenCollab(
        tmp_path,
        model="model",
        provider="openai",
        environment=environment,
    ).agent(
        "finish once",
        tools=(),
        llm=ReplyLLM(),
        trace=False,
    )

    assert result.status == "completed"
    assert result.metrics["session_quiesced"] is True
    assert result.metrics["environment_owned"] is False
    assert result.metrics["environment_cleanup_quiesced"] is None
    assert result.metrics["environment_quiesced"] is None
    assert result.metrics["cleanup_quiesced"] is None
    assert result.metrics["execution_quiesced"] is None
    assert environment.revoked is False

async def test_agent_validates_controls_before_delegating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    called = False

    async def should_not_run(**_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(sdk_client, "run_agent", should_not_run)
    client = OpenCollab(tmp_path)
    with pytest.raises(ValueError, match="prompt"):
        await client.agent(" ")
    with pytest.raises(ValueError, match="budget"):
        await client.agent("run", budget=True)
    with pytest.raises(ValueError, match="timeout"):
        await client.agent("run", timeout=float("inf"))
    with pytest.raises(ValueError, match="cleanup_timeout"):
        await client.agent("run", cleanup_timeout=0)
    with pytest.raises(ValueError, match="cannot both"):
        await client.agent("run", max_steps=3, steps=3)
    assert not called

async def test_workflow_delegates_evaluation_controls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured = {}

    async def fake_run_workflow(**kwargs):
        captured.update(kwargs)
        return ProgrammaticResult(
            output="done",
            status="completed",
            reason=None,
            tokens=9,
            artifacts=None,
            metrics={
                "steps": 3,
                "sessions": 2,
                "markup_recovered": 1,
                "execution_quiesced": True,
            },
        )

    monkeypatch.setattr(sdk_client, "run_workflow", fake_run_workflow)

    async def plain(_ctx, _inputs):
        return None

    result = await OpenCollab(tmp_path).workflow(
        plain,
        concurrency=2,
        task_concurrency=5,
        max_steps=60,
        system_prompt="Evaluation system prompt",
        cleanup_timeout=10.0,
    )

    assert result.output == "done"
    assert captured["max_concurrency"] == 2
    assert captured["task_concurrency"] == 5
    assert captured["max_steps"] == 60
    assert captured["system_prompt"] == "Evaluation system prompt"
    assert captured["cleanup_timeout"] == 10.0

async def test_workflow_unbounded_env_forwards_none_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured = {}

    async def fake_run_workflow(**kwargs):
        captured.update(kwargs)
        return ProgrammaticResult(
            status="completed",
            output={"status": "done"},
            reason=None,
            tokens=123,
            metrics={"steps": 7},
            artifacts=None,
        )

    monkeypatch.setattr(sdk_client, "run_workflow", fake_run_workflow)
    monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", "true")

    async def plain(_ctx, _inputs):
        return None

    result = await OpenCollab(tmp_path).workflow(
        plain,
        budget=123,
        max_steps=9,
    )

    assert result.ok
    assert captured["max_tokens"] is None
    assert captured["max_steps"] is None

async def test_workflow_exposes_sanitized_agent_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def fake_run_workflow(**_kwargs):
        return ProgrammaticResult(
            output="partial",
            status="completed",
            reason=None,
            tokens=9,
            artifacts=None,
            agent_failures=(
                {
                    "label": "reviewer",
                    "exception_type": "ProviderFailure",
                    "status_code": 403,
                    "provider_error_type": "access_terminated_error",
                    "message": "private provider detail",
                },
            ),
        )

    monkeypatch.setattr(sdk_client, "run_workflow", fake_run_workflow)

    async def plain(_ctx, _inputs):
        return None

    result = await OpenCollab(tmp_path).workflow(plain)

    assert result.agent_failures == (
        {
            "label": "reviewer",
            "exception_type": "ProviderFailure",
            "status_code": 403,
            "provider_error_type": "access_terminated_error",
        },
    )
    assert "message" not in result.agent_failures[0]
    assert "private provider detail" not in repr(result)

async def test_workflow_rejects_invalid_evaluation_controls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    called = False

    async def should_not_run(**_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(sdk_client, "run_workflow", should_not_run)

    async def plain(_ctx, _inputs):
        return None

    client = OpenCollab(tmp_path)
    with pytest.raises(ValueError, match="max_steps"):
        await client.workflow(plain, max_steps=0)
    with pytest.raises(ValueError, match="task_concurrency"):
        await client.workflow(plain, task_concurrency=0)
    with pytest.raises(ValueError, match="task_concurrency"):
        await client.workflow(plain, task_concurrency=True)
    with pytest.raises(ValueError, match="system_prompt"):
        await client.workflow(plain, system_prompt=" ")
    with pytest.raises(ValueError, match="cleanup_timeout"):
        await client.workflow(plain, cleanup_timeout=float("nan"))
    assert not called

async def test_workflow_threads_concurrency_caps_end_to_end(tmp_path: Path) -> None:
    async def plain(ctx, _inputs):
        return {
            "agent": ctx._max_concurrency,
            "task": ctx._task_concurrency,
        }

    result = await OpenCollab(tmp_path).workflow(
        plain,
        concurrency=2,
        task_concurrency=5,
        trace=False,
    )

    assert result.output == {"agent": 2, "task": 5}

async def test_workflow_uses_real_runtime_and_returns_live_metrics(
    tmp_path: Path,
) -> None:
    @workflow(name="echo-flow", description="Echo one value")
    async def echo(_ctx, inputs):
        return {"answer": inputs["value"] + 1}

    artifacts = tmp_path / "workflow-run"
    result = await OpenCollab(tmp_path).workflow(
        echo,
        {"value": 3},
        artifacts=artifacts,
        trace=False,
    )

    assert result.ok
    assert result.output == {"answer": 4}
    assert result.tokens == 0
    metrics = dict(result.metrics)
    assert re.fullmatch(r"workflow-[0-9a-f]{32}", metrics.pop("run_id"))
    assert metrics == {
        "steps": 0,
        "sessions": 0,
        "markup_recovered": 0,
        "session_quiesced": True,
        "environment_owned": True,
        "environment_cleanup_quiesced": True,
        "environment_quiesced": True,
        "cleanup_quiesced": True,
        "execution_quiesced": True,
    }
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["workflow"] == "echo-flow"
    assert manifest["args"] == {"value": 3}
    assert manifest["status"] == "completed"
    assert manifest["reason"] is None
    assert manifest["failure_type"] is None
    assert manifest["evidence_complete"] is True

async def test_workflow_manifest_stays_incomplete_until_owned_environment_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    artifacts = tmp_path / "workflow-cleanup-failure"
    observed_during_cleanup = {}

    class CleanupFailingEnvironment:
        def __init__(self, workspace: str) -> None:
            self.workspace = workspace
            self.source_workspace = workspace
            self.revoked = False

        async def cleanup(self) -> None:
            observed_during_cleanup.update(
                json.loads((artifacts / "workflow.json").read_text())
            )
            raise OSError("cleanup-secondary")

    monkeypatch.setattr(
        programmatic,
        "LocalEnvironment",
        CleanupFailingEnvironment,
    )

    async def plain(_ctx, _inputs):
        return {"ok": True}

    with pytest.raises(
        ProgrammaticLifecycleError,
        match="workflow-owned environment cleanup failed",
    ):
        await programmatic.run_workflow(
            workflow=plain,
            inputs={},
            config={"model": "model", "provider": "openai", "budget": 50},
            workspace=str(tmp_path),
            max_tokens=50,
            max_concurrency=1,
            timeout=None,
            max_steps=1,
            system_prompt=None,
            cleanup_timeout=0.1,
            artifacts=artifacts,
            trace=False,
        )

    assert observed_during_cleanup["evidence_complete"] is False
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["status"] == "failed"
    assert manifest["reason"] == "environment_cleanup_failed"
    assert manifest["evidence_complete"] is False

@pytest.mark.parametrize("inputs", [
    {"path": Path("not-json-serializable")},
    {"report": {"samples": [float("nan")]}},
    {"report": {"samples": [float("inf")]}},
    {"report": {"samples": [float("-inf")]}},
])
async def test_workflow_rejects_non_json_inputs_before_claiming_artifacts(
    tmp_path: Path, inputs,
) -> None:
    invoked = False

    async def plain(_ctx, _inputs):
        nonlocal invoked
        invoked = True
        return "completed before the old late manifest failure"

    result = await OpenCollab(tmp_path).workflow(plain, inputs, trace=False)
    assert result.output == "completed before the old late manifest failure"
    assert invoked is True

    invoked = False
    artifacts = tmp_path / "workflow-run"
    with pytest.raises(ValueError, match="JSON-serializable"):
        await OpenCollab(tmp_path).workflow(
            plain,
            inputs,
            artifacts=artifacts,
            trace=False,
        )

    assert invoked is False
    assert not artifacts.exists()

async def test_workflow_execution_failure_is_a_result(tmp_path: Path) -> None:
    @workflow
    async def broken(_ctx, _inputs):
        raise ValueError("bad workflow")

    artifacts = tmp_path / "failed-workflow"
    result = await OpenCollab(tmp_path).workflow(
        broken,
        artifacts=artifacts,
        trace=False,
    )
    assert result.status == "failed"
    assert result.reason == "bad workflow"
    assert result.tokens == 0
    assert result.metrics["execution_quiesced"] is True
    assert isinstance(result.error, ValueError)
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["status"] == "failed"
    assert manifest["reason"] == "workflow_exception"
    assert manifest["failure_type"] == "ValueError"
    assert manifest["evidence_complete"] is True
    with pytest.raises(RunError, match="bad workflow"):
        result.raise_for_status()

@pytest.mark.parametrize(("backend", "content", "error_type", "message"), [
    pytest.param("local-directory", "report\n", OSError, "atomic output target is not a regular file: report",
                 id="local-directory"),
    pytest.param(
        "local", "\u754c" * 23, OSError, "local file exceeds write limit of 64 bytes: report", id="local-limit",
    ),
    pytest.param("vm", "\u754c" * 23, ValueError, "VM file exceeds write limit", id="vm-limit"),
])
async def test_workflow_write_rejection_preserves_public_error(
    tmp_path, monkeypatch, backend, content, error_type, message,
):
    report = tmp_path / "report"
    if backend == "vm":
        environment = VMEnvironment(
            VMConnection("guest", "worker"), str(tmp_path), state_directory="/var/tmp/oc-test",
            run_id="rejected-workflow-write",
        )
        monkeypatch.setattr(_env_vm, "ENV_FILE_WRITE_LIMIT_BYTES", 64)

        async def unexpected_rpc(payload):
            pytest.fail(f"unexpected VM call {payload['method']}")

        monkeypatch.setattr(environment, "_rpc", unexpected_rpc)
    else:
        environment = local_environment(tmp_path)
        monkeypatch.setattr(_env_local, "LOCAL_FILE_WRITE_LIMIT_BYTES", 64)
        if backend == "local-directory":
            report.mkdir()

    async def export_report(_ctx, _inputs):
        await environment.write_file("report", content)

    artifacts = tmp_path / "failed-workflow"
    try:
        result = await OpenCollab(tmp_path, environment=environment).workflow(
            export_report, artifacts=artifacts, trace=False,
        )
    finally:
        await environment.cleanup()
    assert result.status == "failed"
    assert result.reason == message
    assert type(result.error) is error_type
    assert result.error.__cause__ is None
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["status"] == "failed"
    assert manifest["failure_type"] == error_type.__name__
    assert manifest["evidence_complete"] is True
    if backend == "local-directory":
        assert list(report.iterdir()) == []
    else:
        assert not report.exists()

async def test_workflow_timeout_is_a_stopped_result(tmp_path: Path) -> None:
    @workflow
    async def blocked(_ctx, _inputs):
        await asyncio.Event().wait()

    artifacts = tmp_path / "timed-out-workflow"
    result = await OpenCollab(tmp_path).workflow(
        blocked,
        timeout=0.01,
        artifacts=artifacts,
        trace=False,
    )
    assert result.status == "stopped"
    assert result.reason == "timeout"
    assert result.tokens == 0
    metrics = dict(result.metrics)
    assert re.fullmatch(r"workflow-[0-9a-f]{32}", metrics.pop("run_id"))
    assert metrics == {
        "steps": 0,
        "sessions": 0,
        "markup_recovered": 0,
        "session_quiesced": True,
        "environment_owned": True,
        "environment_cleanup_quiesced": True,
        "environment_quiesced": True,
        "cleanup_quiesced": True,
        "execution_quiesced": True,
    }
    assert isinstance(result.error, TimeoutError)
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["status"] == "stopped"
    assert manifest["reason"] == result.reason
    assert manifest["failure_type"] == "CancelledError"
    assert manifest["evidence_complete"] is True

async def test_workflow_budget_stop_persists_terminal_manifest(
    tmp_path: Path,
) -> None:
    async def exhausted(_ctx, _inputs):
        raise WorkflowBudgetExceeded("budget exhausted")

    artifacts = tmp_path / "budget-workflow"
    result = await OpenCollab(tmp_path).workflow(
        exhausted,
        artifacts=artifacts,
        trace=False,
    )

    assert result.status == "stopped"
    assert result.reason == "budget_exceeded"
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["status"] == "stopped"
    assert manifest["reason"] == "budget_exceeded"
    assert manifest["failure_type"] is None
    assert manifest["evidence_complete"] is True

async def test_user_workflow_status_payload_does_not_fake_a_budget_stop(
    tmp_path: Path,
) -> None:
    @workflow
    async def ordinary(_ctx, _inputs):
        return {"status": "budget_exceeded", "source": "user"}

    result = await OpenCollab(tmp_path).workflow(ordinary, trace=False)

    assert result.status == "completed"
    assert result.reason is None
    assert result.output == {"status": "budget_exceeded", "source": "user"}

async def test_workflow_does_not_claim_caller_owned_environment_quiescence(local_environment_factory,
    tmp_path: Path,
) -> None:
    environment = local_environment_factory(str(tmp_path))

    async def plain(_ctx, _inputs):
        return "done"

    result = await OpenCollab(tmp_path, environment=environment).workflow(
        plain,
        trace=False,
    )

    assert result.status == "completed"
    assert result.metrics["session_quiesced"] is True
    assert result.metrics["environment_owned"] is False
    assert result.metrics["environment_cleanup_quiesced"] is None
    assert result.metrics["environment_quiesced"] is None
    assert result.metrics["cleanup_quiesced"] is None
    assert result.metrics["execution_quiesced"] is None
    assert environment.revoked is False

@pytest.mark.parametrize(
    "failure_point",
    ("cleanup", "manifest", "trace"),
)
async def test_real_workflow_technical_failures_raise_public_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_point: str,
) -> None:
    async def plain(_ctx, _inputs):
        return "done"

    artifacts = tmp_path / failure_point
    if failure_point == "cleanup":

        async def fail_cleanup(*_args, **_kwargs):
            raise RuntimeError("cleanup evidence failed")

        monkeypatch.setattr(
            workflow_execution,
            "_quiesce_and_finalize_workflow_context",
            fail_cleanup,
        )
    elif failure_point == "manifest":
        monkeypatch.setattr(
            workflow_execution,
            "_persist_workflow_manifest",
            lambda *_args, **_kwargs: RuntimeError("manifest evidence failed"),
        )
    else:
        monkeypatch.setattr(
            workflow_execution,
            "_close_tracer_capture",
            lambda _tracer: RuntimeError("trace evidence failed"),
        )

    with pytest.raises(RunError, match="finalized execution evidence"):
        await OpenCollab(tmp_path).workflow(
            plain,
            artifacts=artifacts,
            trace=failure_point == "trace",
        )

async def test_incomplete_trace_upgrades_workflow_error_to_public_lifecycle_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def broken(_ctx, _inputs):
        raise ValueError("workflow failed first")

    monkeypatch.setattr(
        workflow_execution,
        "_close_tracer_capture",
        lambda _tracer: RuntimeError("trace evidence failed"),
    )

    with pytest.raises(RunError, match="finalized execution evidence") as caught:
        await OpenCollab(tmp_path).workflow(
            broken,
            artifacts=tmp_path / "combined-failure",
            trace=True,
        )

    assert isinstance(caught.value.__cause__.__cause__, ValueError)

async def test_artifact_directory_must_be_new_or_empty(tmp_path: Path) -> None:
    artifacts = tmp_path / "existing"
    artifacts.mkdir()
    (artifacts / "keep.txt").write_text("user data")

    async def plain(_ctx, _inputs):
        return None

    with pytest.raises(ValueError, match="new or empty"):
        await OpenCollab(tmp_path).workflow(plain, artifacts=artifacts, trace=False)
    assert (artifacts / "keep.txt").read_text() == "user data"
