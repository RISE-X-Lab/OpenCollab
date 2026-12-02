"""Workflow manifest snapshotting and persistence."""

from __future__ import annotations

import json
import os
from typing import Any, Literal

from opencollab.adapters.storage import SessionStore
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
            try:
                store.save_manifest(filename, {**manifest, "evidence_complete": False})
            except BaseException as restore_error:
                add_exception_note(
                    failure,
                    f"incomplete workflow manifest restoration failed: {type(restore_error).__name__}: {restore_error}",
                )
        raise
    finally:
        _checkpoint_publication.reset(token)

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
