"""SDK workflow evidence retains its original outcome when owned cleanup fails."""

from __future__ import annotations

import asyncio
import errno
import json
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunError
from opencollab.adapters import _env_local, safe_files
from opencollab.adapters.llm.client import LLMClient
from opencollab.application.session import Session
from opencollab.bootstrap._workflow_runtime_session import WorkflowSessionFactory
from opencollab.bootstrap.workflow_runtime import WorkflowDeadlineExceeded
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo


def _causes(error):
    found = []
    pending = [error]
    while pending:
        candidate = pending.pop()
        if candidate is None or any(candidate is seen for seen in found):
            continue
        found.append(candidate)
        pending.extend((candidate.__cause__, candidate.__context__))
    return found


@pytest.mark.parametrize(("fail_checkpoint", "fail_body", "hold_close"), [
    pytest.param(False, False, False, id="saved"),
    pytest.param(False, True, False, id="saved-body-error"),
    pytest.param(True, False, False, id="disk-full"),
    pytest.param(True, True, False, id="disk-full-body-error"),
    pytest.param(True, False, True, id="disk-full-close-pending"),
])
async def test_workflow_keeps_the_terminal_checkpoint_error(
    tmp_path, monkeypatch, fail_checkpoint, fail_body, hold_close,
):
    artifacts = tmp_path / "artifacts"
    failure = OSError(errno.ENOSPC, "terminal snapshot disk full")
    body_error = ValueError("inventory formatting failed")
    save = Session.save
    close = LLMClient.close
    closing, release, closed = (asyncio.Event() for _ in range(3))
    failed_paths = []
    requests = []
    agent_results = []

    def save_snapshot(session, path):
        if fail_checkpoint and not failed_paths and session.phase.value == "done":
            failed_paths.append(Path(path))
            raise failure
        return save(session, path)

    def respond(request):
        requests.append(request)
        return completion_http_response(request, text="Inventory verified.", output_tokens=5)

    async def close_client(client):
        closing.set()
        await release.wait()
        try:
            await close(client)
        finally:
            closed.set()

    if hold_close:
        monkeypatch.setattr(LLMClient, "close", close_client)
    monkeypatch.setattr(Session, "save", save_snapshot)
    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", "")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")

    async def flow(ctx, _inputs):
        result = await ctx.agent("Verify inventory.", tools=[])
        session, = ctx.sessions
        agent_results.append((session.used_tokens, session.persistence_errors))
        if fail_body:
            raise body_error
        return result

    client = OpenCollab(
        tmp_path, model="offline-verifier", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False},
    )
    run = client.workflow(flow, artifacts=artifacts, budget=20_000, cleanup_timeout=0.5 if hold_close else 5)
    manifest = artifacts / "workflow.json"
    if fail_checkpoint:
        try:
            with pytest.raises(RunError) as caught:
                await run
            if hold_close:
                assert closing.is_set() and not closed.is_set()
        finally:
            release.set()
            if closing.is_set():
                await asyncio.wait_for(closed.wait(), 5)
        [failed_path] = failed_paths
        assert failed_path.parent == artifacts
        assert len(requests) == 1 and agent_results == [(7, (failure,))]
        assert not manifest.exists()
        causes = _causes(caught.value)
        assert failure in causes
        assert (body_error in causes) is fail_body
    else:
        result = await run
        if fail_body:
            assert result.status == "failed" and result.error is body_error and result.output is None
        else:
            assert result.ok and result.output == "Inventory verified."
        assert len(requests) == 1 and agent_results == [(7, ())] and result.tokens == 7
        assert json.loads(manifest.read_text())["evidence_complete"] is True


@pytest.mark.parametrize("phase", ["session_close", "workspace_release", "pending_workspace_release"])
@pytest.mark.parametrize("cancel_runner", [False, True], ids=["finish", "cancel"])
async def test_workflow_teardown_keeps_the_native_error(tmp_path, monkeypatch, phase, cancel_runner):
    workspace = make_repo(tmp_path / "workspace")
    artifacts = tmp_path / "artifacts"
    failure = OSError(errno.EIO, f"inventory {phase} failed")
    release = WorkflowSessionFactory.release_isolated_envs
    close = LLMClient.close
    completed = []
    requests = []
    checkouts = []
    ready, release_started, release_allowed, release_finished = (asyncio.Event() for _ in range(4))
    delayed_release = phase == "pending_workspace_release"

    def respond(request):
        requests.append(request)
        return completion_http_response(request, text="Inventory verified.", output_tokens=5)

    async def close_client(client):
        await close(client)
        if phase != "workspace_release" and completed:
            raise failure

    async def release_workspaces(factory, *, environment=None):
        hold_release = delayed_release and bool(completed) and environment is None
        if hold_release:
            release_started.set()
            await release_allowed.wait()
        await release(factory, environment=environment)
        if hold_release:
            release_finished.set()
        if phase == "workspace_release" and completed and environment is None:
            raise failure

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setattr(LLMClient, "close", close_client)
    monkeypatch.setattr(WorkflowSessionFactory, "release_isolated_envs", release_workspaces)

    async def flow(ctx, _inputs):
        answer = await ctx.agent("Verify inventory.", label="verifier", isolation="worktree", tools=[])
        assert answer == "Inventory verified."
        checkouts.append(Path(ctx.sessions[0].env.workspace))
        (workspace / "inventory-report.txt").write_text(answer, encoding="utf-8")
        completed.append(answer)
        if cancel_runner:
            ready.set()
            await asyncio.Future()
        return {"report": answer}

    client = OpenCollab(
        workspace, model="offline-verifier", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False},
    )
    async def run():
        return await client.workflow(
            flow, artifacts=artifacts, trace=False, budget=80_000,
            cleanup_timeout=0.5 if delayed_release else 5,
        )

    async def cancel_and_check():
        observed = []

        async def capture_cancellation():
            try:
                await run()
            except asyncio.CancelledError as error:
                observed.append(error)
                raise

        task = asyncio.create_task(capture_cancellation())
        try:
            await asyncio.wait_for(ready.wait(), 8)
            task.cancel("stop inventory workflow")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 8)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        error, = observed
        assert error.args == ("stop inventory workflow",)
        assert any(str(failure) in note for note in getattr(error, "__notes__", ()))

    try:
        if cancel_runner:
            await cancel_and_check()
        else:
            with pytest.raises(RunError) as caught:
                await run()
            assert failure in _causes(caught.value)
        if delayed_release:
            assert release_started.is_set() and not release_finished.is_set()
            assert checkouts[0].is_dir()
    finally:
        release_allowed.set()
        if release_started.is_set():
            await asyncio.wait_for(release_finished.wait(), 8)
    assert len(requests) == 1
    assert completed == ["Inventory verified."]
    assert (workspace / "inventory-report.txt").read_text() == completed[0]
    checkout, = checkouts
    assert checkout != workspace and not checkout.exists()
    assert any(completed[0] in path.read_text(encoding="utf-8") for path in artifacts.glob("*.json"))
    assert not (artifacts / "workflow.json").exists()


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "workflow_exception", "deadline"])
async def test_workflow_cleanup_preserves_outcome_and_errors(tmp_path, monkeypatch, outcome, cleanup_fails):
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inventory.txt").write_text("Inventory subtotal 42\n", encoding="utf-8")
    invalid = "missing-column-value"
    (workspace / "calibration.txt").write_text(
        invalid if outcome == "workflow_exception" else "3", encoding="utf-8",
    )

    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        tool_results = [row["content"] for row in body["messages"] if row["role"] == "tool"]
        if tool_results:
            assert "Inventory subtotal 42" in tool_results[-1]
            return completion_http_response(request, text="Verified subtotal 42.", output_tokens=3)
        return http_response(request, 200, json={
            "id": "inventory-completion", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "inventory-read", "type": "function", "function": {
                        "name": "file_read", "arguments": json.dumps({"path": "inventory.txt"}),
                    },
                }],
            }}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        })

    install_sdk_transport(monkeypatch, "openai", respond)
    artifacts = tmp_path / "artifacts"
    path = artifacts / "workflow.json"
    owned_files = []
    before_cleanup = []
    cleanup_error = OSError(errno.EIO, "verifier scratch cleanup I/O error")
    fault_armed = cleanup_fails
    unlink_file = _env_local.unlink_regular_file_durable_at

    def unlink(root_fd, base, relative_path, **kwargs):
        if fault_armed and str(relative_path).startswith("verification-"):
            before_cleanup.append(json.loads(path.read_text()))
            raise cleanup_error
        return unlink_file(root_fd, base, relative_path, **kwargs)

    monkeypatch.setattr(_env_local, "unlink_regular_file_durable_at", unlink)

    async def flow(ctx, _inputs):
        report = await ctx.agent("Read the inventory subtotal.", tools="read", label="verifier")
        assert report == "Verified subtotal 42."
        environment = ctx.sessions[0].env
        scratch = Path(await environment.write_temp_file(report, prefix="verification-"))
        owned_files.append((environment, scratch))
        assert scratch.read_text() == report
        if outcome == "deadline":
            await asyncio.Future()
        return {"report": report, "calibration": int((workspace / "calibration.txt").read_text())}

    app = OpenCollab(
        workspace, model="offline-verifier", provider="openai",
        api_key="fixture-unused",  # pragma: allowlist secret
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    expected = {
        "workflow_exception": ("failed", "workflow_exception", "ValueError"),
        "deadline": ("stopped", "timeout", "CancelledError"),
        "completed": ("completed", None, None),
    }[outcome]
    operation = app.workflow(
        flow, artifacts=artifacts, trace=False, budget=80_000, cleanup_timeout=1,
        timeout=2 if outcome == "deadline" else None, run_id="inventory-audit",
    )
    try:
        if cleanup_fails:
            with pytest.raises(RunError) as caught:
                await operation
            causes = _causes(caught.value)
            assert cleanup_error in causes
            assert all(not item["evidence_complete"] for item in before_cleanup)
            assert before_cleanup
            if outcome == "workflow_exception":
                assert any(isinstance(exc, ValueError) and invalid in str(exc) for exc in causes)
            elif outcome == "deadline":
                deadline, = [exc for exc in causes if isinstance(exc, WorkflowDeadlineExceeded)]
                assert str(deadline) == "workflow wall-clock deadline expired"
                assert deadline.result is not None and deadline.result.tokens == 10
            else:
                expected = ("failed", "environment_cleanup_failed", "ProgrammaticLifecycleError")
            assert owned_files[0][1].is_file()
        else:
            result = await operation
            assert result.tokens == 10 and result.metrics["execution_quiesced"] is True
            if outcome == "workflow_exception":
                assert result.status == "failed" and invalid in result.reason
                assert isinstance(result.error, ValueError)
            elif outcome == "deadline":
                assert result.status == "stopped" and result.reason == "timeout"
                assert isinstance(result.error, WorkflowDeadlineExceeded)
            else:
                assert result.ok and result.output == {"report": "Verified subtotal 42.", "calibration": 3}
            assert not owned_files[0][1].exists()

        assert len(requests) == 2
        manifest = json.loads(path.read_text())
        assert manifest["run_id"] == "inventory-audit"
        assert manifest["tokens_spent"] == 10
        assert (manifest["status"], manifest["reason"], manifest["failure_type"]) == expected
        assert manifest["evidence_complete"] is (not cleanup_fails)
    finally:
        fault_armed = False
        for environment, scratch in owned_files:
            if scratch.exists():
                await environment.cleanup()


@pytest.mark.parametrize("fault, outcome", [
    pytest.param("none", "completed", id="normal"),
    pytest.param("before-rename", "completed", id="before-rename"),
    pytest.param("directory-sync", "completed", id="directory-sync"),
    pytest.param("both-syncs", "completed", id="both-syncs"),
    pytest.param("before-restoration-rename", "completed", id="before-restoration-rename"),
    pytest.param("directory-sync", "failed", id="body-then-directory-sync"),
    pytest.param("directory-sync", "stopped", id="deadline-then-directory-sync"),
])
@pytest.mark.parametrize("owned", [False, True], ids=["caller-environment", "owned-environment"])
async def test_workflow_evidence_agrees_with_final_manifest_publication(
    tmp_path, monkeypatch, fault, outcome, owned,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    artifacts = tmp_path / "artifacts"
    manifest = artifacts / "workflow.json"
    publish_error = OSError(errno.EIO, "manifest metadata write interrupted")
    restore_error = OSError(errno.EIO, "incomplete manifest directory sync interrupted")
    restore_space = OSError(errno.ENOSPC, "incomplete manifest publication unavailable")
    body_error = ArithmeticError("inventory subtotal does not reconcile")
    observed, calls = [], []
    sync = safe_files._fsync_directory
    replace = safe_files.os.replace

    def sync_directory(path):
        sync_fault = fault in {"directory-sync", "both-syncs", "before-restoration-rename"}
        if sync_fault and path == artifacts and manifest.is_file():
            checkpoint = json.loads(manifest.read_text())
            if checkpoint["evidence_complete"] and not observed:
                observed.append(checkpoint)
                raise publish_error
            if fault == "both-syncs" and observed and not checkpoint["evidence_complete"]:
                raise restore_error
        sync(path)

    def replace_file(source, destination, **kwargs):
        if Path(destination) == manifest and fault in {"before-rename", "before-restoration-rename"}:
            checkpoint = json.loads(Path(source).read_text())
            if fault == "before-rename" and checkpoint["evidence_complete"]:
                observed.append(checkpoint)
                raise publish_error
            if fault == "before-restoration-rename" and observed and not checkpoint["evidence_complete"]:
                raise restore_space
        return replace(source, destination, **kwargs)

    def respond(request):
        calls.append(json.loads(request.content)["model"])
        return completion_http_response(request, text="Verified inventory subtotal 42.", output_tokens=5)

    monkeypatch.setattr(safe_files, "_fsync_directory", sync_directory)
    monkeypatch.setattr(safe_files.os, "replace", replace_file)
    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    environment = None if owned else local_environment(workspace)
    client = OpenCollab(
        workspace, model="fixture-model", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        environment=environment,
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def flow(ctx, _):
        subtotal = await ctx.agent("Verify the inventory subtotal.", tools=[])
        (workspace / "subtotal.txt").write_text(subtotal + "\n")
        if outcome == "failed":
            raise body_error
        if outcome == "stopped":
            await asyncio.Future()
        return subtotal

    task = client.workflow(
        flow, artifacts=artifacts, trace=False, run_id="subtotal", budget=20_000,
        timeout=2 if outcome == "stopped" else 8,
    )
    try:
        if fault == "none":
            result = await task
            assert result.ok and result.output == "Verified inventory subtotal 42."
            assert result.tokens == 7
        else:
            with pytest.raises(RunError) as error:
                await task
            causes = _causes(error.value)
            if owned or outcome == "completed":
                assert publish_error in causes
            else:
                assert any(str(publish_error) in note for exc in causes for note in getattr(exc, "__notes__", ()))
            assert (body_error in causes) is (outcome == "failed")
            if outcome == "stopped":
                expected = WorkflowDeadlineExceeded if owned else asyncio.CancelledError
                assert any(isinstance(exc, expected) and "deadline expired" in str(exc) for exc in causes)
            if fault == "both-syncs":
                assert any(str(restore_error) in note for note in publish_error.__notes__)
            if fault == "before-restoration-rename":
                assert any(str(restore_space) in note for note in publish_error.__notes__)
            assert len(observed) == 1 and observed[0]["tokens_spent"] == 7
    finally:
        if environment is not None:
            await environment.cleanup()
    saved = json.loads(manifest.read_text()) if manifest.exists() else None
    assert calls == ["fixture-model"]
    assert (workspace / "subtotal.txt").read_text() == "Verified inventory subtotal 42.\n"
    if fault == "before-restoration-rename":
        retained, = artifacts.glob(".workflow.json.unconfirmed-*")
        assert json.loads(retained.read_text()) == observed[0]
        assert any(str(retained) in note for note in publish_error.__notes__)
        assert saved is None
    elif fault == "before-rename" and not owned:
        assert saved is None
    else:
        assert saved["run_id"] == "subtotal" and saved["tokens_spent"] == 7
        assert saved["evidence_complete"] is (fault == "none")
        expected = {
            "completed": (None, None),
            "failed": ("workflow_exception", "ArithmeticError"),
            "stopped": ("timeout", "CancelledError"),
        }[outcome]
        assert saved["status"] == outcome
        assert (saved["reason"], saved["failure_type"]) == expected
