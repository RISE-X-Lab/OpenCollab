"""Workflow manifest snapshotting and persistence."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from opencollab.adapters.safe_files import _fsync_directory, read_regular_text
from opencollab.adapters.storage import MAX_SESSION_SNAPSHOT_BYTES, SessionStore
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import TracePort, _checkpoint_publication, _CheckpointPublication
from opencollab.application.workflow import WorkflowContext
from opencollab.bootstrap.session_factory import WORKFLOW_MANIFEST_FILENAME


def _snapshot_workflow_args(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(args, allow_nan=False))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError(
            "workflow inputs must be JSON-serializable when artifacts are enabled"
        ) from exc


def _workflow_manifest_payload(
    *,
    name: str,
    args: dict[str, Any],
    ctx: WorkflowContext,
    tracer: TracePort | None,
    tracer_failure: BaseException | None,
    tracer_write_error: str | None,
    tracer_dropped_steps: int,
    status: Literal["completed", "stopped", "failed"],
    reason: str | None,
    failure_type: str | None,
    evidence_complete: bool,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Combine the detached input snapshot with terminal execution evidence."""
    return {
        "workflow": name,
        # Runtime identity survives when optional trajectory output is off.
        "run_id": run_id if run_id is not None else getattr(tracer, "run_id", None),
        "args": args,
        "sessions": len(ctx.sessions),
        "tokens_spent": ctx.budget.spent(),
        "budget_total": ctx.budget.total,
        "status": status,
        "reason": reason,
        "failure_type": failure_type,
        "evidence_complete": evidence_complete,
        "trace_enabled": tracer is not None,
        "tracer_write_error": tracer_write_error,
        "tracer_dropped_steps": tracer_dropped_steps,
        "tracer_failure": (
            f"{type(tracer_failure).__name__}: {tracer_failure}" if tracer_failure is not None else None
        ),
    }

def _retain_unconfirmed_workflow_manifest(filename: str, manifest: dict[str, Any], failure: BaseException) -> None:
    path = Path(filename)
    retained = path.with_name(f".{path.name}.unconfirmed-{uuid.uuid4().hex}")
    try:
        published = json.loads(read_regular_text(path, max_bytes=MAX_SESSION_SNAPSHOT_BYTES))
        if published != manifest:
            raise OSError("workflow manifest changed before it could be set aside")
        os.replace(path, retained)
        add_exception_note(failure, f"unconfirmed workflow manifest retained at {retained}")
        _fsync_directory(path.parent)
    except BaseException as retain_error:
        add_exception_note(
            failure,
            f"could not set aside the unconfirmed workflow manifest: {type(retain_error).__name__}: {retain_error}",
        )

def _restore_incomplete_workflow_manifest(
    store: SessionStore, filename: str, manifest: dict[str, Any], failure: BaseException,
) -> None:
    restoration = _CheckpointPublication(filename)
    token = _checkpoint_publication.set(restoration)
    try:
        store.save_manifest(filename, {**manifest, "evidence_complete": False})
    except BaseException as restore_error:
        add_exception_note(
            failure,
            f"incomplete workflow manifest restoration failed: {type(restore_error).__name__}: {restore_error}",
        )
        if not restoration.visible:
            _retain_unconfirmed_workflow_manifest(filename, manifest, failure)
    finally:
        _checkpoint_publication.reset(token)

def _save_workflow_manifest(path: str | os.PathLike[str], manifest: dict[str, Any]) -> None:
    store = SessionStore()
    filename = os.fspath(path)
    if manifest.get("evidence_complete") is not True:
        store.save_manifest(filename, manifest)
        return
    publication = _CheckpointPublication(filename)
    token = _checkpoint_publication.set(publication)
    try:
        store.save_manifest(filename, manifest)
    except BaseException as failure:
        if publication.visible:
            # Directory sync can fail after the complete manifest becomes visible.
            _restore_incomplete_workflow_manifest(store, filename, manifest, failure)
        raise
    finally:
        _checkpoint_publication.reset(token)

def _write_workflow_timeout_manifest(path: str | os.PathLike[str], published: dict[str, Any]) -> None:
    stopped = {**published, "status": "stopped", "reason": "timeout", "failure_type": None}
    try:
        _save_workflow_manifest(path, stopped)
    except Exception as failure:
        if published.get("evidence_complete") is True:
            _restore_incomplete_workflow_manifest(SessionStore(), os.fspath(path), published, failure)
        raise

def _settle_workflow_manifest(
    path: Path,
    manifest: dict[str, Any],
    *,
    cleanup_succeeded: bool,
    cleanup_failure_type: str | None,
    cleanup_status: Literal["failed", "stopped"] | None = None,
    check_deadline: Callable[[], bool] | None = None,
) -> None:
    if not isinstance(manifest, dict):
        raise OSError("workflow manifest is not a JSON object")
    current_status = manifest.get("status")
    if not cleanup_succeeded and cleanup_status is None and current_status not in {"failed", "stopped"}:
        cleanup_status = "failed"
    if cleanup_status is not None and cleanup_status != current_status:
        manifest.update(
            status=cleanup_status,
            reason="cancelled" if cleanup_status == "stopped" else "environment_cleanup_failed",
            failure_type=cleanup_failure_type,
        )
    manifest["evidence_complete"] = cleanup_succeeded
    _save_workflow_manifest(path, manifest)
    if check_deadline is not None and check_deadline():
        _write_workflow_timeout_manifest(path, manifest)

def _write_workflow_manifest(
    save_dir: str,
    *,
    name: str,
    args: dict[str, Any],
    ctx: WorkflowContext,
    tracer: TracePort | None,
    tracer_failure: BaseException | None,
    tracer_write_error: str | None,
    tracer_dropped_steps: int,
    status: Literal["completed", "stopped", "failed"],
    reason: str | None,
    failure_type: str | None,
    evidence_complete: bool,
    manifest: dict[str, Any] | None = None,
) -> None:
    """Write ``<save_dir>/workflow.json`` summarising the run.

    Ties the run folder's per-role ``<seq>_<role>.json`` transcripts to the
    workflow that produced them, mirroring the chat ``team.json`` manifest.
    """
    if manifest is None:
        manifest = _workflow_manifest_payload(
            name=name,
            args=args,
            ctx=ctx,
            tracer=tracer,
            tracer_failure=tracer_failure,
            tracer_write_error=tracer_write_error,
            tracer_dropped_steps=tracer_dropped_steps,
            status=status,
            reason=reason,
            failure_type=failure_type,
            evidence_complete=evidence_complete,
        )
    _save_workflow_manifest(os.path.join(save_dir, WORKFLOW_MANIFEST_FILENAME), manifest)
