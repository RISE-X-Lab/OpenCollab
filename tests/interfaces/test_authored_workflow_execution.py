from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencollab import OpenCollab
from opencollab.adapters._env_process import ProcessCleanupError
from opencollab.adapters._team_candidate_environment import _TeamCandidateEnvironment
from opencollab.adapters.env import LocalEnvironment, WorktreeEnvironment
from tests.interfaces.test_member_authored_workflow import _launch, _manager
from tests.support.paths import REPO_ROOT
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


@pytest.fixture(autouse=True)
def _child_import_path(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", os.devnull)


@pytest.mark.parametrize("kind", ["local", "copy-worktree", "git-worktree", "team-candidate"])
@pytest.mark.parametrize("size", [1024, 4 * 1024 * 1024 + 1024])
async def test_authored_result_and_native_artifacts_cross_file_read_limit(tmp_path, kind, size):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "authored.py").write_text(
        "async def main(ctx, args):\n    return {'payload': args['payload']}\n"
    )
    (workspace / ".gitignore").write_text(".opencollab/\n")
    if kind == "git-worktree":
        for args in (("init", "-q"), ("add", "."), (
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "test: prepare workflow fixture",
        )):
            subprocess.run(["git", "-C", str(workspace), *args], check=True, capture_output=True)
    environment = (LocalEnvironment if kind in {"local", "team-candidate"} else WorktreeEnvironment)(str(workspace))
    if kind == "team-candidate":
        environment = _TeamCandidateEnvironment(
            SimpleNamespace(environment=environment, cleanup=environment.cleanup), str(workspace),
        )
    await environment.setup()
    parent, tool, runtime = _manager(environment)
    saved = tmp_path / "saved"
    saved.mkdir()
    tool._save_dir = str(saved)
    payload = "x" * size
    try:
        child = await _launch(tool, runtime, args={"payload": payload})
        result = json.loads(await tool.execute_with_runtime({"action": "wait", "id": child["id"]}, runtime))
        native_path = Path(child["artifacts"]) / "result.json"
        assert json.loads(native_path.read_text())["status"] == "completed"
        assert result["status"] == "completed", result
        assert result["result"]["output"] == {"payload": payload}
        assert tool._reserved_tokens() == 0
        persisted = Path(result["artifacts"])
        assert json.loads((persisted / "result.json").read_text())["result"]["output"] == {"payload": payload}
        assert json.loads((persisted / "workflow.json").read_text())["args"] == {"payload": payload}
        if size > 4 * 1024 * 1024:
            assert native_path.stat().st_size > 4 * 1024 * 1024
            assert (persisted / "workflow.json").stat().st_size > 4 * 1024 * 1024
            with pytest.raises(ValueError, match="read target exceeds"):
                await environment.read_file(str(native_path))
    finally:
        try:
            await parent.aclose()
        finally:
            if isinstance(environment, WorktreeEnvironment):
                await environment.get_diff()
            await environment.cleanup()


@pytest.mark.parametrize(("kind", "error"), [
    ("normal", None),
    ("nonfinite", "Out of range float values"),
    ("circular", "Circular reference detected"),
    ("invalid_unicode", "surrogates not allowed"),
])
async def test_authored_result_and_manifest_agree_on_output_format(tmp_path, kind, error):
    (tmp_path / "authored.py").write_text('''
from pathlib import Path

async def main(ctx, args):
    kind = args["kind"]
    Path("measurement.txt").write_text(kind)
    if kind == "nonfinite":
        return {"mean": float("nan")}
    if kind == "circular":
        output = []
        output.append(output)
        return output
    if kind == "invalid_unicode":
        return {"label": chr(0xD800)}
    return {"mean": 21.0, "unit": "µg"}
''', encoding="utf-8")
    environment = LocalEnvironment(str(tmp_path))
    parent, tool, runtime = _manager(environment)
    saved = tmp_path / "saved"
    saved.mkdir()
    tool._save_dir = str(saved)
    try:
        child = await _launch(tool, runtime, args={"kind": kind})
        collected = await tool.execute_with_runtime({"action": "wait", "id": child["id"]}, runtime)
        result = json.loads(collected)
        assert (tmp_path / "measurement.txt").read_text() == kind
        native = Path(child["artifacts"])
        persisted = Path(result["artifacts"])
        assert json.loads((persisted / "process.json").read_text())["returncode"] == 0
        assert json.loads((persisted / "result.json").read_text(encoding="utf-8")) == result
        assert json.loads((native / "result.json").read_text(encoding="utf-8")) == result["result"]
        manifest = json.loads((persisted / "workflow.json").read_text())
        assert json.loads((native / "workflow.json").read_text()) == manifest
        assert manifest["args"] == {"kind": kind}
        assert manifest["tokens_spent"] == result["tokens"] == 0
        assert manifest["evidence_complete"] is True
        if error is None:
            assert manifest["status"] == result["status"] == result["result"]["status"] == "completed"
            assert manifest["reason"] is None
            assert result["result"]["output"] == {"mean": 21.0, "unit": "µg"}
        else:
            assert result["status"] == result["result"]["status"] == "failed"
            assert result["result"]["output"] is None
            assert "workflow output is not JSON serializable" in result["result"]["reason"]
            assert error in result["result"]["reason"]
            assert (manifest["status"], manifest["reason"]) == ("failed", "output_format_failed")
    finally:
        try:
            await parent.aclose()
        finally:
            await environment.cleanup()


@pytest.mark.parametrize(("outcome", "cleanup_fails", "publication_fails"), [
    pytest.param(outcome, cleanup_fails, False, id=f"{outcome}-{cleanup_fails}")
    for outcome in ("completed", "failed", "stopped", "cancelled", "cancelled_while_cleaning")
    for cleanup_fails in (False, True)
] + [
    pytest.param(outcome, False, True, id=f"{outcome}-disk-full")
    for outcome in ("completed", "failed", "stopped")
] + [
    pytest.param(outcome, False, False, id=outcome)
    for outcome in ("cancelled_while_cleaning_after_budget", "cancelled_while_cleaning_after_error")
])
async def test_authored_result_and_manifest_agree_after_environment_cleanup(
    tmp_path, monkeypatch, outcome, cleanup_fails, publication_fails,
):
    (tmp_path / "authored.py").write_text('''
import asyncio
import errno
from pathlib import Path

from opencollab.application.workflow import WorkflowBudgetExceeded

async def main(ctx, args):
    reading = await ctx.agent("Count the inventory.", label="counter", tools=[])
    Path("inventory.txt").write_text(reading)
    environment = ctx._factory._env
    scratch = Path(await environment.write_temp_file(reading, prefix="inventory-"))
    Path("scratch-path.txt").write_text(str(scratch))
    if args["cleanup_fails"]:
        scratch.unlink()
        scratch.mkdir()
    if args["publication_fails"]:
        replace_file = Path.replace

        def replace_result(path, target):
            if Path(target).name == "result.json":
                raise OSError(errno.ENOSPC, "Native result publication ran out of space.")
            return replace_file(path, target)

        Path.replace = replace_result
    if args["outcome"] == "cancelled":
        Path("ready-to-stop").touch()
        await asyncio.Future()
    if args["outcome"].startswith("cancelled_while_cleaning"):
        cleanup_files = environment._cleanup_files

        async def pause_cleanup():
            Path("ready-to-stop").touch()
            while not Path("cleanup-release").exists():
                await asyncio.sleep(0.01)
            await cleanup_files()

        environment._cleanup_files = pause_cleanup
    if args["outcome"] in {"failed", "cancelled_while_cleaning_after_error"}:
        raise ValueError("Inventory count must match the supplier record.")
    if args["outcome"] in {"stopped", "cancelled_while_cleaning_after_budget"}:
        raise WorkflowBudgetExceeded("No budget for another measurement.")
    return {"shelves": [{"reading": int(reading)}]}
''')
    requests = []

    def respond(request):
        requests.append(request)
        return completion_http_response(request, text="17", output_tokens=5)

    install_sdk_transport(monkeypatch, "openai", respond)
    environment = LocalEnvironment(str(tmp_path))
    parent, tool, runtime = _manager(environment, budget=20_000)
    parent.agent.api_key = __name__
    parent.agent.base_url = "https://fixture.invalid/v1"
    parent.agent.llm_max_retries = 0
    saved = tmp_path / "saved"
    saved.mkdir()
    tool._save_dir = str(saved)
    try:
        child = await _launch(tool, runtime, args={
            "cleanup_fails": cleanup_fails, "publication_fails": publication_fails, "outcome": outcome,
        })
        native = Path(child["artifacts"])

        async def wait_for_file(path):
            while not path.is_file():
                await asyncio.sleep(0.01)

        if outcome.startswith("cancelled"):
            await asyncio.wait_for(wait_for_file(tmp_path / "ready-to-stop"), 10)
            if outcome.startswith("cancelled_while_cleaning"):
                async def release_cleanup():
                    await asyncio.wait_for(wait_for_file(native / "stop"), 5)
                    await asyncio.sleep(0.15)
                    (tmp_path / "cleanup-release").touch()

                collected, _ = await asyncio.gather(
                    tool.execute_with_runtime({"action": "stop", "id": child["id"]}, runtime),
                    release_cleanup(),
                )
            else:
                collected = await tool.execute_with_runtime({"action": "stop", "id": child["id"]}, runtime)
        else:
            collected = await tool.execute_with_runtime({"action": "wait", "id": child["id"]}, runtime)
        result = json.loads(collected)
        exported = Path(result["artifacts"])
        manifest = json.loads((exported / "workflow.json").read_text())
        assert json.loads((exported / "result.json").read_text()) == result
        assert json.loads((native / "workflow.json").read_text()) == manifest
        assert (tmp_path / "inventory.txt").read_text() == "17"
        assert len(requests) == 1
        assert result["tokens"] == result["result"]["tokens"] == manifest["tokens_spent"] == 7
        transcript, = exported.glob("*_counter.json")
        assert transcript.with_suffix(".json.journal").is_file()
        snapshot = OpenCollab.read_session_snapshot(transcript)
        assert snapshot["session_state"]["used_tokens"] == 7
        assert snapshot["messages"][-1]["content"] == "17"
        scratch = Path((tmp_path / "scratch-path.txt").read_text())
        assert scratch.exists() is cleanup_fails
        child_result = result["result"]
        if publication_fails:
            assert result["status"] == child_result["status"] == "failed"
            assert "Native result publication ran out of space" in child_result["reason"]
            assert json.loads((exported / "process.json").read_text())["returncode"] != 0
            assert (native / "result.json").exists() is False
            assert manifest["status"] == outcome and manifest["evidence_complete"] is False
            return
        assert json.loads((native / "result.json").read_text()) == child_result
        body_outcome = {
            "cancelled_while_cleaning_after_budget": "stopped",
            "cancelled_while_cleaning_after_error": "failed",
        }.get(outcome, outcome)
        expected = "failed" if cleanup_fails else ("stopped" if body_outcome.startswith("cancelled") else body_outcome)
        assert result["status"] == result["result"]["status"] == manifest["status"] == expected
        assert manifest["evidence_complete"] is (not cleanup_fails)
        if cleanup_fails:
            assert "OSError: failed to remove one or more environment temporary files" in child_result["reason"]
            assert child_result["output"] is None
        if body_outcome == "failed":
            assert "ValueError: Inventory count must match the supplier record." in child_result["reason"]
            assert manifest["reason"] == "workflow_exception"
            assert manifest["failure_type"] == "ValueError"
        elif cleanup_fails:
            assert (manifest["reason"], manifest["failure_type"]) == ("environment_cleanup_failed", "OSError")
            if body_outcome == "stopped":
                assert "budget_exceeded" in child_result["reason"]
            if outcome.startswith("cancelled"):
                assert "cancelled" in child_result["reason"]
        elif body_outcome == "stopped":
            assert child_result["reason"] == manifest["reason"] == "budget_exceeded"
            assert child_result["output"]["error"] == "No budget for another measurement."
            assert child_result["output"]["tokens_spent"] == 7
        elif outcome.startswith("cancelled"):
            assert child_result["reason"] == manifest["reason"] == "cancelled"
        else:
            assert child_result["output"] == {"shelves": [{"reading": 17}]}
            assert manifest["reason"] is None
    finally:
        (tmp_path / "cleanup-release").touch()
        try:
            await parent.aclose()
        finally:
            await environment.cleanup()


@pytest.mark.parametrize("failure", ["signature", "async-start"])
async def test_executor_start_failure_finishes_child_and_releases_budget(tmp_path, monkeypatch, failure):
    (tmp_path / "authored.py").write_text("async def main(ctx, args):\n    return 1\n")
    environment = LocalEnvironment(str(tmp_path))
    parent, tool, runtime = _manager(environment)
    native_exec = environment.exec_cmd

    if failure == "signature":
        def fail_to_start(command, timeout=120):
            raise AssertionError("the input_bytes argument must fail during binding")
    else:
        async def fail_to_start(command, timeout=120, *, input_bytes=None):
            raise OSError("executor startup failed")

    monkeypatch.setattr(environment, "exec_cmd", fail_to_start)
    try:
        child = await _launch(tool, runtime)
        assert tool._reserved_tokens() == 500
        result = json.loads(await tool.execute_with_runtime({"action": "wait", "id": child["id"]}, runtime))
        assert result["status"] == "failed"
        assert ("TypeError" if failure == "signature" else "executor startup failed") in result["result"]["reason"]
        assert tool._reserved_tokens() == 0
        owned = tool._children[child["id"]]
        assert owned.task.done() and owned.task.exception() is None
        assert owned.bridge._pool._closed
        assert owned.cleanup_error is None
        assert not environment._processes._processes
    finally:
        monkeypatch.setattr(environment, "exec_cmd", native_exec)
        try:
            await parent.aclose()
        finally:
            await environment.cleanup()


async def test_executor_cleanup_failure_retains_recovery_error(tmp_path, monkeypatch):
    (tmp_path / "authored.py").write_text("async def main(ctx, args):\n    return 1\n")
    environment = LocalEnvironment(str(tmp_path))
    parent, tool, runtime = _manager(environment)
    native_exec = environment.exec_cmd

    async def cleanup_failed(command, timeout=120, *, input_bytes=None):
        raise ProcessCleanupError("process group still alive")

    monkeypatch.setattr(environment, "exec_cmd", cleanup_failed)
    try:
        child = await _launch(tool, runtime)
        result = json.loads(await tool.execute_with_runtime({"action": "wait", "id": child["id"]}, runtime))
        assert result["status"] == "failed"
        assert "process group still alive" in result["result"]["reason"]
        owned = tool._children[child["id"]]
        assert isinstance(owned.cleanup_error, ProcessCleanupError)
        assert tool._reserved_tokens() == 0
        with pytest.raises(RuntimeError, match="process group still alive"):
            await parent.aclose()
        assert not owned.artifacts_removed
    finally:
        monkeypatch.setattr(environment, "exec_cmd", native_exec)
        await environment.cleanup()
