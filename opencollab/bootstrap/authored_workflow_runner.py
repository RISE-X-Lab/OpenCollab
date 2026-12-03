"""Execute member-authored source in the member's Python environment."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import signal
import sys
import sysconfig
from contextlib import suppress
from dataclasses import replace
from functools import partial
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from pathlib import Path
from types import CodeType
from typing import Any

from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.safe_files import read_regular_text
from opencollab.adapters.storage import MAX_SESSION_SNAPSHOT_BYTES
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.run_control import RunControl, RunEvent
from opencollab.application.structured_output import StructuredOutputTool
from opencollab.application.submit_findings import SubmitFindingsTool
from opencollab.bootstrap._workflow_runtime_discovery import _workflow_package_spec
from opencollab.bootstrap._workflow_runtime_manifest import _settle_workflow_manifest
from opencollab.bootstrap.authored_workflow_bridge import _CLEANUP_STARTED, BridgeClient, BridgeLLM
from opencollab.bootstrap.session_factory import WORKFLOW_MANIFEST_FILENAME, build_session
from opencollab.bootstrap.workflow_runtime import WorkflowRuntimeResult, run_workflow


class _WorkflowOutputError(ValueError):
    runtime_result: WorkflowRuntimeResult


class _CurrentSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        # A same-size edit in the same second can still match the existing pyc.
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _WorkflowPathFinder:
    _PACKAGE_INSTALL_DIRS = {"site-packages", "dist-packages"}

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        paths = sysconfig.get_paths()
        self.install_roots = {
            Path(paths[name]).resolve() for name in ("stdlib", "platstdlib", "purelib", "platlib")
        }

    @staticmethod
    def invalidate_caches() -> None:
        PathFinder.invalidate_caches()

    def _uses_current_source(self, path: str) -> bool:
        origin = Path(path)
        if self._PACKAGE_INSTALL_DIRS.intersection(origin.parent.parts):
            return False
        try:
            resolved = origin.resolve()
        except (OSError, RuntimeError):
            return False
        return (
            resolved.is_relative_to(self.workspace)
            and self._PACKAGE_INSTALL_DIRS.isdisjoint(resolved.parent.parts)
            and not any(resolved.is_relative_to(root) for root in self.install_roots)
        )

    def find_spec(self, fullname: str, path=None, target=None) -> ModuleSpec | None:
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is not None and type(spec.loader) is SourceFileLoader and self._uses_current_source(spec.loader.path):
            spec.loader = _CurrentSourceLoader(spec.name, spec.loader.path)
        return spec


def _format_workflow_output(output: Any) -> Any:
    try:
        # Validate the output inside the UTF-8 envelope written to result.json.
        payload = json.dumps({"output": output}, ensure_ascii=False, allow_nan=False)
        return json.loads(payload.encode("utf-8"))["output"]
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise _WorkflowOutputError(f"workflow output is not JSON serializable: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


async def _run(request: dict[str, Any]) -> dict[str, Any]:
    artifacts = Path(request["artifacts"])
    artifacts.mkdir(parents=True, exist_ok=True)
    tokens = 0
    artifact_files = ["workflow.json"]
    _write_json(artifacts / "artifact_files.json", artifact_files)
    bridge = BridgeClient(artifacts, request["bridge"]) if "bridge" in request else None

    def build_child(**kwargs: Any) -> Any:
        forbidden = {
            tool.name for tool in kwargs["agent"].tools
            if not isinstance(tool, (StructuredOutputTool, SubmitFindingsTool))
        } - set(request["allowed_tools"])
        if forbidden:
            raise PermissionError(f"workflow requests tools unavailable to its Team member: {sorted(forbidden)}")
        for tool in kwargs["agent"].tools:
            for name, ceiling in request["tool_limits"].get(tool.name, {}).items():
                if hasattr(tool, name):
                    if name == "require_process_isolation":
                        value = bool(getattr(tool, name) or ceiling)
                    elif name == "allow_create":
                        value = bool(getattr(tool, name) and ceiling)
                    else:
                        value = min(getattr(tool, name), ceiling)
                    setattr(tool, name, value)
        control = kwargs.get("run_control") or RunControl()

        def on_event(event: RunEvent) -> None:
            nonlocal tokens
            if event.type == "usage":
                tokens += event.data["total_tokens"]
                _write_json(artifacts / "usage.json", {"tokens": tokens})
            if control.on_event is not None:
                control.on_event(event)

        kwargs["run_control"] = replace(control, on_event=on_event)
        if bridge is not None:
            kwargs["llm"] = BridgeLLM(bridge, kwargs["env"])
        session = build_session(**kwargs)
        if session.auto_save_path is not None:
            name = Path(session.auto_save_path).name
            artifact_files.extend((name, name + ".journal", name + ".journal.lock"))
            _write_json(artifacts / "artifact_files.json", artifact_files)
        return session

    cancelled_notes: tuple[str, ...] = ()
    runtime_result: WorkflowRuntimeResult | None = None
    workflow_failure: BaseException | None = None
    environment_failure: BaseException | None = None
    cleanup_cancellation: asyncio.CancelledError | None = None

    async def execute() -> WorkflowRuntimeResult:
        nonlocal cancelled_notes, runtime_result, workflow_failure, cleanup_cancellation
        workspace = Path.cwd().resolve()
        source = (workspace / request["source"]).resolve(strict=True)
        source.relative_to(workspace)
        if source.suffix != ".py":
            raise ValueError("workflow source must be a Python file")
        sys.dont_write_bytecode = True
        package_name = f"_oc_child_{request['id'].replace('-', '_')}"
        source_directory = str(source.parent)
        package_spec = _workflow_package_spec(package_name, source_directory)
        package_spec.submodule_search_locations = [source_directory]
        sys.modules[package_name] = importlib.util.module_from_spec(package_spec)
        entry_name = source.stem if source.stem.isidentifier() else "_entry"
        module_name = f"{package_name}.{entry_name}"
        loader = _CurrentSourceLoader(module_name, str(source))
        spec = importlib.util.spec_from_file_location(module_name, source, loader=loader)
        if spec is None or spec.loader is None:
            raise ValueError("workflow source cannot be loaded")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        sys.path.insert(0, source_directory)
        local_finder = _WorkflowPathFinder(workspace)
        sys.meta_path[:] = [local_finder if finder is PathFinder else finder for finder in sys.meta_path]
        spec.loader.exec_module(module)
        flow = getattr(module, request["entry"])
        if not callable(flow) and not callable(getattr(flow, "fn", None)):
            raise TypeError("workflow entry must be callable")
        environment = LocalEnvironment(str(workspace))
        environment.process_isolated = request["process_isolated"]
        cleanup_timeout = request.get("cleanup_timeout", 2.0)
        cleanup_owner = None

        async def clean_environment() -> None:
            nonlocal environment_failure
            try:
                await environment.cleanup()
            except BaseException as failure:
                environment_failure = failure
                raise

        def mark_cleanup_started() -> None:
            with suppress(OSError):
                (artifacts / _CLEANUP_STARTED).touch()

        try:
            runtime_result = await run_workflow(
                flow, request["args"], cfg=request["config"], workspace=str(workspace),
                env=environment, cleanup_environment=True, budget=request["budget"],
                max_steps=request["max_steps"], max_concurrency=request["concurrency"],
                save_dir=str(artifacts), trace=False, run_id=request["id"],
                session_builder=build_child, return_details=True, limit_mode="explicit",
                format_output=_format_workflow_output,
                defer_manifest_completion=True,
                cleanup_timeout=cleanup_timeout,
                on_cleanup_started=mark_cleanup_started,
                **({"isolation": request["bridge"]["isolation"],
                    "environment_providers": {name: partial(bridge.provider, name)
                                              for name in request["bridge"]["strategies"]}}
                   if bridge is not None else {}),
            )
            return runtime_result
        except BaseException as failure:
            workflow_failure = failure
            if isinstance(failure, asyncio.CancelledError):
                # Python 3.10 can drop exception attributes at a Task boundary.
                cancelled_notes = tuple(getattr(failure, "__notes__", ()))
            runtime_result = getattr(failure, "runtime_result", None)
            cleanup_owner = getattr(runtime_result, "environment_cleanup_owner", None)
            raise
        finally:
            if cleanup_owner is None:
                try:
                    await await_owned_operation(clean_environment(), propagate_cancellation=True)
                except asyncio.CancelledError as failure:
                    cleanup_cancellation = failure
                    budget_stopped = runtime_result is not None and runtime_result.stop_reason is not None
                    if environment_failure is not None or (workflow_failure is None and not budget_stopped):
                        raise
            else:
                # asyncio.run cancels pending work when the runner exits.
                await await_owned_operation(asyncio.wait({cleanup_owner}, timeout=cleanup_timeout))

    owner = asyncio.create_task(execute())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, owner.cancel)

    async def watch_stop() -> None:
        while not owner.done():
            if (artifacts / "stop").exists():
                owner.cancel()
                return
            await asyncio.sleep(0.05)

    watcher = asyncio.create_task(watch_stop())
    result: dict[str, Any] = {"tokens": tokens}
    try:
        details = await owner
        result.update(
            status="stopped" if details.stop_reason else "completed",
            output=details.output, reason=details.stop_reason,
            agent_failures=details.agent_failures,
        )
    except asyncio.CancelledError as exc:
        notes = cancelled_notes or tuple(getattr(exc, "__notes__", ()))
        if cleanup_cancellation is not None:
            notes = (*cancelled_notes, *getattr(cleanup_cancellation, "__notes__", ()))
        result.update(status="failed" if notes else "stopped", output=None,
                      reason="cancelled", cleanup_errors=notes)
    except _WorkflowOutputError as exc:
        result.update(status="failed", output=None, reason=str(exc), agent_failures=exc.runtime_result.agent_failures)
    except Exception as exc:
        result.update(status="failed", output=None, reason=f"{type(exc).__name__}: {exc}")
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    if environment_failure is not None:
        if cleanup_cancellation is not None:
            result.update(
                status="failed",
                reason=f"{type(environment_failure).__name__}: {environment_failure}. "
                "Workflow was cancelled during environment cleanup",
            )
        if workflow_failure is not None:
            if isinstance(workflow_failure, asyncio.CancelledError):
                if cleanup_cancellation is None:
                    result["reason"] += ". Workflow execution was cancelled"
            else:
                diagnosis = f"{type(workflow_failure).__name__}: {workflow_failure}"
                result["reason"] += f". Workflow execution also reported {diagnosis}"
        elif runtime_result is not None and runtime_result.stop_reason is not None:
            result["reason"] += f". Workflow execution stopped with {runtime_result.stop_reason}"
        if runtime_result is not None:
            result["agent_failures"] = runtime_result.agent_failures
    result["tokens"] = tokens

    def publish_result() -> None:
        result["artifact_files"] = [item.name for item in artifacts.iterdir() if item.is_file() and re.fullmatch(
            r"(?:workflow\.json|\d+(?:_[^/\n]+)?\.json)(?:\.journal(?:\.lock)?)?", item.name,
        )]
        _write_json(artifacts / "result.json", result)

    try:
        publish_result()
    except (TypeError, ValueError) as exc:
        result.update(status="failed", output=None, reason=f"workflow output is not JSON serializable: {exc}")
        publish_result()
        return result
    if runtime_result is not None and runtime_result.evidence_complete:
        cleanup_error = environment_failure or cleanup_cancellation
        manifest_path = artifacts / WORKFLOW_MANIFEST_FILENAME
        try:
            manifest = json.loads(read_regular_text(manifest_path, max_bytes=MAX_SESSION_SNAPSHOT_BYTES))
            _settle_workflow_manifest(
                manifest_path,
                manifest,
                cleanup_succeeded=environment_failure is None,
                cleanup_failure_type=None if cleanup_error is None else type(cleanup_error).__name__,
                cleanup_status=result["status"] if cleanup_error is not None else None,
            )
        except Exception as exc:
            note = f"workflow manifest finalization failed: {type(exc).__name__}: {exc}"
            reason = f"{result['reason']}. {note}" if result.get("reason") else note
            result.update(status="failed", output=None, reason=reason)
            publish_result()
    return result


def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    asyncio.run(_run(request))


if __name__ == "__main__":
    main()
