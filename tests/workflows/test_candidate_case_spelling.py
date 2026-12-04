from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path
from unicodedata import normalize

import pytest

from opencollab import OpenCollab
from opencollab.adapters.env import LocalEnvironment, WorktreeEnvironment
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.scheduler import Scheduler
from opencollab.application.workflow_candidates import CandidateAdoptionRecoveryError, CandidateWorkspaceTrackingError
from opencollab.patches import patch_paths
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.workflows.test_workflow_candidate_workspace import _git

_TEXT = "original value\n" + "".join(f"unchanged line {index}\n" for index in range(10)) + "original tail\n"


def _exact(repo: Path, path: str) -> bool:
    for part in Path(path).parts:
        if not repo.is_dir() or part not in {entry.name for entry in repo.iterdir()}:
            return False
        repo /= part
    return True


def _repository(
    tmp_path: Path, name: str, content: bytes, *, ignored: str = "", symlink: bool = False, crlf: bool = False,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    source = repo / name
    source.parent.mkdir(exist_ok=True, parents=True)
    if symlink:
        source.symlink_to("missing.txt")
    else:
        source.write_bytes(content)
    (repo / ".gitignore").write_text(f"/{ignored}\n" if ignored else "")
    if crlf:
        (repo / ".gitattributes").write_text("*.data text eol=crlf\n")
    (repo / "inventory.txt").write_text("7\n")
    (repo / "notes.txt").write_text("original notes\n")
    _git(repo, "add", ".")
    _git(repo, "add", "--force", "--", name)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "Prepare case spelling fixture")
    return repo


@pytest.mark.parametrize("old,new,form", [
    ("Record.txt", "record.txt", "pure"),
    ("record.txt", "Record.txt", "pure"),
    ("Record.txt", "record.txt", "edited"),
    ("record.txt", "Record.txt", "edited"),
    ("Record.txt", "record.txt", "ignored"),
    ("record.txt", "Record.txt", "binary"),
    ("Record.txt", "record.txt", "symlink"),
    ("Inventory/Inner/Record.txt", "inventory/inner/RECORD.txt", "directory"),
    ("Inventory/Inner/Record.txt", "inventory/inner/RECORD.txt", "preserved"),
    ("Inventory.data", "inventory.data", "crlf"),
    ("État.txt", "état.txt", "unicode"),
    ("E\u0301tat.txt", "e\u0301tat.txt", "decomposed"),
    ("Record.txt", "record.txt", "ignorecase-disabled"),
])
async def test_candidate_adopts_exact_case_spelling(tmp_path, old, new, form):
    original = bytes(range(256)) if form == "binary" else _TEXT.encode()
    if form == "crlf":
        original = original.replace(b"\n", b"\r\n")
    repo = _repository(tmp_path, old, original, ignored=new if form == "ignored" else "",
                       symlink=form == "symlink", crlf=form == "crlf")
    case_insensitive = (repo / new).exists()
    if form == "ignorecase-disabled":
        _git(repo, "config", "core.ignorecase", "false")
    original_worktrees = _git(repo, "worktree", "list", "--porcelain")
    (repo / "notes.txt").write_text("staged notes\n")
    _git(repo, "add", "notes.txt")
    (repo / "notes.txt").write_text("unstaged notes\n")
    index = (repo / ".git/index").read_bytes()
    nested = form in {"directory", "preserved"}
    late_directory_file = str(Path(old).with_name("user draft.txt")) if nested else None
    expected = (
        original.replace(b"original value", b"candidate value") if nested or form in {"edited", "crlf"}
        else original[::-1] if form == "binary" else original
    )

    async def edit(child, _inputs):
        workspace = Path(child.workspace_root)
        if nested:
            (workspace / "Inventory").rename(workspace / "inventory")
            (workspace / "inventory/Inner").rename(workspace / "inventory/inner")
            (workspace / "inventory/inner/Record.txt").rename(workspace / new)
        elif form in {"unicode", "decomposed", "ignorecase-disabled"} or (form == "ignored" and case_insensitive):
            (workspace / old).rename(workspace / new)
        else:
            _git(workspace, "mv", "--", old, new)
        if form != "symlink":
            (workspace / new).write_bytes(expected)
        (workspace / "inventory.txt").write_text("42\n")
        return "candidate verified"

    async def run(ctx, inputs):
        candidate = await ctx.candidate_workflow(edit, inputs, label="case spelling")
        assert candidate.output == "candidate verified", candidate.lifecycle_errors
        paths = set(patch_paths(candidate.effective_diff))
        if form == "decomposed":
            assert {normalize("NFC", old), normalize("NFC", new)} <= {normalize("NFC", path) for path in paths}
        else:
            assert {old, new} <= paths
        if form == "edited":
            (repo / old).write_text(_TEXT.replace("original tail", "user tail"))
        if late_directory_file:
            (repo / late_directory_file).write_text("late user file\n")
        await ctx.adopt_candidate(candidate, preserve_paths=[late_directory_file] if form == "preserved" else ())
        return candidate.output

    result = await OpenCollab(repo, model="offline").workflow(
        run, trace=False, limit_mode="explicit", budget=10_000, timeout=120,
    )
    if form == "preserved" and case_insensitive:
        assert isinstance(result.error, ValueError)
        assert "overlaps a preserved path" in str(result.error)
        assert _exact(repo, old) and not _exact(repo, new)
        assert (repo / old).read_bytes() == original
        assert (repo / "inventory.txt").read_text() == "7\n"
        assert (repo / late_directory_file).read_text() == "late user file\n"
        assert (repo / ".git/index").read_bytes() == index
        assert _git(repo, "worktree", "list", "--porcelain") == original_worktrees
        return
    assert result.ok, (result.error, getattr(result.error, "__cause__", None))
    if form == "decomposed" and not case_insensitive:
        names = {normalize("NFC", path.name) for path in repo.iterdir()}
        assert normalize("NFC", new) in names and normalize("NFC", old) not in names
    else:
        assert _exact(repo, new) and not _exact(repo, old)
    assert (repo / "inventory.txt").read_text() == "42\n"
    assert (repo / "notes.txt").read_text() == "unstaged notes\n"
    assert _git(repo, "show", ":notes.txt") == "staged notes\n"
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "worktree", "list", "--porcelain") == original_worktrees
    if form == "symlink":
        assert (repo / new).readlink() == Path("missing.txt")
    elif form == "edited":
        assert (repo / new).read_bytes() == expected.replace(b"original tail", b"user tail")
    else:
        assert (repo / new).read_bytes() == expected
    if late_directory_file:
        user_file = (repo / new).with_name("user draft.txt") if case_insensitive else repo / late_directory_file
        assert user_file.read_text() == "late user file\n"


class _SwitchAfterRename(LocalEnvironment):
    def __init__(self, repo: Path, destination: str, edit: bool):
        super().__init__(str(repo))
        self.repo = repo
        self.destination = destination
        self.edit = edit
        self.switched = False
        self.caller_index: bytes | None = None

    async def exec_cmd(self, command, timeout=120.0, **kwargs):
        read_revision = f"git -C {shlex.quote(str(self.repo))} rev-parse --verify HEAD"
        if command == read_revision and not self.switched and _exact(self.repo, self.destination):
            _git(self.repo, "switch", "-q", "other")
            (self.repo / "independent.txt").write_text("keep user work\n")
            if self.edit:
                (self.repo / self.destination).write_text("late independent edit\n")
            self.switched = True
            self.caller_index = (self.repo / ".git/index").read_bytes()
        return await super().exec_cmd(command, timeout, **kwargs)


@pytest.mark.parametrize("old,new,edit", [
    ("Record.txt", "record.txt", False),
    ("record.txt", "Record.txt", False),
    ("Inventory/Record.txt", "inventory/RECORD.txt", False),
    ("Record.txt", "record.txt", True),
    ("E\u0301tat.txt", "e\u0301tat.txt", False),
])
async def test_case_rename_recovery_after_source_revision_change(tmp_path, old, new, edit):
    repo = _repository(tmp_path, old, _TEXT.encode())
    if not (repo / new).exists():
        pytest.skip("case-insensitive directory entries are required")
    _git(repo, "switch", "-qc", "other")
    (repo / "market.txt").write_text("11\n")
    _git(repo, "add", "market.txt")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "Change market")
    _git(repo, "switch", "-q", "main")
    owner = _SwitchAfterRename(repo, new, edit)
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    inode = (repo / old).stat().st_ino

    async def modify(child, _inputs):
        worktree = Path(child.workspace_root)
        if "/" in old:
            (worktree / "Inventory").rename(worktree / "inventory")
            (worktree / "inventory/Record.txt").rename(worktree / new)
        elif not old.isascii():
            (worktree / old).rename(worktree / new)
        else:
            _git(worktree, "mv", "--", old, new)
        (worktree / "inventory.txt").write_text("42\n")
        return "candidate verified"

    async def run(ctx, inputs):
        candidate = await ctx.candidate_workflow(modify, inputs, label="case spelling")
        assert candidate.output == "candidate verified", candidate.lifecycle_errors
        await ctx.adopt_candidate(candidate)

    try:
        with (repo / old).open("a") as original_handle:
            result = await OpenCollab(repo, model="offline", environment=owner).workflow(
                run, trace=False, limit_mode="explicit", budget=10_000, timeout=120,
            )
            assert owner.switched
            assert _git(repo, "worktree", "list", "--porcelain").splitlines()[0] == worktrees.splitlines()[0]
            assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
            assert (repo / ".git/index").read_bytes() == owner.caller_index
            assert (repo / "inventory.txt").read_text() == "7\n"
            assert (repo / "independent.txt").read_text() == "keep user work\n"
            assert _git(repo, "branch", "--show-current").strip() == "other"
            if edit:
                assert isinstance(result.error, CandidateAdoptionRecoveryError)
                assert (repo / new).read_text() == "late independent edit\n"
            else:
                assert isinstance(result.error, CandidateWorkspaceTrackingError), result.error
                assert _exact(repo, old) and not _exact(repo, new)
                assert (repo / old).stat().st_ino == inode
                original_handle.write("write after rollback\n")
                original_handle.flush()
                assert (repo / old).read_text() == _TEXT + "write after rollback\n"
    finally:
        await owner.cleanup()


class _LostCaseResult(LocalEnvironment):
    def __init__(self, repo: Path, destination: str, operation: str):
        super().__init__(str(repo))
        self.repo = repo
        self.destination = destination
        self.operation = operation
        self.lost_result = False

    async def exec_cmd(self, command, timeout=120.0, **kwargs):
        result = await super().exec_cmd(command, timeout, **kwargs)
        if self.operation == "rename":
            matches = 'mv -f -- "$source" "$target"' in command
        else:
            matches = command.startswith("rm -rf -- ") and ".candidate-case-publication-" in command
        if (
            matches and result.returncode == 0 and not self.lost_result and _exact(self.repo, self.destination)
        ):
            self.lost_result = True
            raise RuntimeError(f"{self.operation} response lost")
        return result


@pytest.mark.parametrize("operation", ["rename", "cleanup"])
async def test_case_rename_reports_actual_result_when_a_response_is_lost(tmp_path, operation):
    old, new = "Record.txt", "record.txt"
    repo = _repository(tmp_path, old, _TEXT.encode())
    if not (repo / new).exists():
        pytest.skip("case-insensitive directory entries are required")
    owner = _LostCaseResult(repo, new, operation)
    index = (repo / ".git/index").read_bytes()
    original_worktrees = _git(repo, "worktree", "list", "--porcelain")
    inode = (repo / old).stat().st_ino

    async def edit(child, _inputs):
        worktree = Path(child.workspace_root)
        _git(worktree, "mv", "--", old, new)
        (worktree / "inventory.txt").write_text("42\n")
        return "candidate verified"

    async def run(ctx, inputs):
        candidate = await ctx.candidate_workflow(edit, inputs, label="case spelling")
        assert candidate.output == "candidate verified", candidate.lifecycle_errors
        await ctx.adopt_candidate(candidate)

    try:
        result = await OpenCollab(repo, model="offline", environment=owner).workflow(
            run, trace=False, limit_mode="explicit", budget=10_000, timeout=120,
        )
        assert owner.lost_result
        if operation == "rename":
            assert (result.status, str(result.error)) == ("failed", "rename response lost")
            expected, removed, inventory = old, new, "7\n"
        else:
            assert result.ok, result.error
            expected, removed, inventory = new, old, "42\n"
        assert _exact(repo, expected) and not _exact(repo, removed)
        assert (repo / expected).stat().st_ino == inode
        assert (repo / expected).read_text() == _TEXT
        assert (repo / "inventory.txt").read_text() == inventory
        assert (repo / ".git/index").read_bytes() == index
        assert _git(repo, "worktree", "list", "--porcelain") == original_worktrees
    finally:
        await owner.cleanup()


async def test_worktree_captures_physical_case_rename(tmp_path):
    old, new = "Record.data", "record.data"
    original = _TEXT.encode().replace(b"\n", b"\r\n")
    repo = _repository(tmp_path, old, original, crlf=True)
    index = (repo / ".git/index").read_bytes()
    environment = WorktreeEnvironment(str(repo), branch_name="case-spelling-capture")
    await environment.setup()
    try:
        worktree = Path(environment.workspace)
        _git(worktree, "mv", "--", old, new)
        (worktree / new).write_bytes(original.replace(b"original value", b"candidate value"))
        patch = await environment.get_diff()
        assert {old, new} <= set(patch_paths(patch))
        assert "+candidate value\r\n" in patch
        assert _exact(worktree, new) and not _exact(worktree, old)
        assert _exact(repo, old) and (repo / old).read_bytes() == original
        assert (repo / ".git/index").read_bytes() == index
    finally:
        await environment.cleanup()
    assert not worktree.exists()


async def test_directory_copy_delivers_case_rename(tmp_path):
    source = tmp_path / "plain"
    source.mkdir()
    old, new = "Record.txt", "record.txt"
    (source / old).write_text(_TEXT)
    (source / "inventory.txt").write_text("7\n")
    pool = WorktreePool(str(source), use_worktrees=True, enable_adoption=True)
    candidate = await pool.acquire("coder")
    try:
        worktree = Path(candidate.workspace)
        (worktree / old).rename(worktree / new)
        candidate_text = _TEXT.replace("original value", "candidate value")
        (worktree / new).write_text(candidate_text)
        (worktree / "inventory.txt").write_text("42\n")
        patch = await candidate.get_diff()
        assert {old, new} <= set(patch_paths(patch))
        await pool.adopt(patch)
        assert _exact(source, new) and not _exact(source, old)
        assert (source / new).read_text() == candidate_text
        assert (source / "inventory.txt").read_text() == "42\n"
        assert not (source / ".git").exists()
    finally:
        await pool.release()
    assert not worktree.exists()


@pytest.mark.parametrize(("change", "old", "new"), [
    ("unstaged", "Report.sh", "report.sh"),
    ("staged", "Report.sh", "report.sh"),
    ("staged-addition", "Report.sh", "report.sh"),
    ("staged-directory", "Reports/Report.sh", "reports/Report.sh"),
])
async def test_team_adopts_exact_candidate_spelling(tmp_path, monkeypatch, change, old, new):
    addition = change.startswith("staged-")
    script = b"#!/bin/sh\nprintf '%s\\n' 42\n"
    source = _repository(tmp_path, old, script)
    if addition:
        _git(source, "rm", old)
    else:
        (source / old).chmod(0o755)
        _git(source, "add", old)
    _git(source, "-c", "commit.gpgsign=false", "commit", "-qm", "Prepare the report fixture")
    (source / "notes.txt").write_text("staged notes\n")
    _git(source, "add", "notes.txt")
    (source / "notes.txt").write_text("unstaged notes\n")
    index = (source / ".git/index").read_bytes()
    worktrees = _git(source, "worktree", "list", "--porcelain")
    config = tmp_path / "team.yaml"
    config.write_text("""entry: analyst
roles:
  analyst:
    model: fixture-analyst
    prompt: Delegate and adopt the completed report.
    tools: [message_agent, adopt_agent]
  coder:
    model: fixture-coder
    prompt: Rename and execute the report.
    tools: [bash]
topology:
  analyst: [coder]
""")
    schedulers = []
    initialize = Scheduler.__init__

    def remember_scheduler(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        schedulers.append(self)

    monkeypatch.setattr(Scheduler, "__init__", remember_scheduler)
    calls = {"fixture-analyst": 0, "fixture-coder": 0}
    captured = []
    inspected = []

    async def handler(request):
        body = json.loads(request.content)
        model = body["model"]
        calls[model] += 1
        turn = calls[model]
        latest = next((m["content"] for m in reversed(body["messages"]) if m["role"] == "tool"), "")
        if model == "fixture-coder":
            if turn == 2:
                assert "REPORT_PASS" in latest, latest
                workspace = Path(schedulers[0]._sessions[1].env.workspace)
                index_path = Path(_git(workspace, "rev-parse", "--absolute-git-dir").rstrip("\n")) / "index"
                if addition:
                    assert f"H {old}" in _git(workspace, "ls-files", "-v").splitlines()
                    assert (workspace / new).read_bytes() == script
                inspected.append((index_path, index_path.read_bytes()))
                return completion_http_response(request, text="Renamed and executed the report.")
            rename = (
                f"subprocess.run(['git', 'mv', {old!r}, {new!r}], check=True); "
                if change == "staged" else f"Path({old!r}).rename({new!r}); "
            )
            if addition:
                if change == "staged-directory":
                    rename = "Path('Reports').rename('reports'); "
                rename = (
                    f"Path({old!r}).parent.mkdir(exist_ok=True); "
                    f"Path({old!r}).write_bytes({script!r}); Path({old!r}).chmod(0o755); "
                    f"subprocess.run(['git', 'add', {old!r}], check=True); "
                    + rename
                )
            probe = (
                "import subprocess; from pathlib import Path; " + rename
                + "names = {path.as_posix() for path in Path('.').rglob('*')}; "
                + f"assert {new!r} in names; "
                + f"assert {old!r} not in names; "
                + f"assert subprocess.check_output(['./{new}']).strip() == b'42'; print('REPORT_PASS')"
            )
            name, args = "bash", {"command": shlex.join((sys.executable, "-B", "-c", probe))}
        elif turn == 1:
            name, args = "message_agent", {
                "to_role": "coder", "summary": "Prepare report", "content": "Rename and execute the report.",
            }
        elif turn == 2:
            assert "Message queued" in latest, latest
            scheduler = schedulers[0]
            driver = scheduler._tasks.get(1)
            if driver is not None:
                await asyncio.shield(driver)
            index_path, original_index = inspected[0]
            assert index_path.read_bytes() == original_index
            captured.append(scheduler._completed_coder_diffs[1].patch)
            name, args = "adopt_agent", {"aid": 1}
        else:
            assert "Adopted coder" in latest, latest
            return completion_http_response(request, text="Delivered the report.")
        return http_response(request, 200, json={
            "id": f"{model}-{turn}", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": f"{model}-{turn}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }],
            }}], "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        })

    install_sdk_transport(monkeypatch, "openai", handler)
    result = await OpenCollab(
        source, model="fixture-analyst", base_url="https://controlled.invalid/v1",
        api_key="controlled-test", config={"llm_max_retries": 0},  # pragma: allowlist secret
    ).team(
        "Deliver the renamed report.", config=config, prebuild_team=True, allow_unisolated_shell=True,
        trace=False, timeout=30, budget=20_000,
    )
    assert result.ok, (result.reason, result.error)
    assert result.output == "Delivered the report."
    assert calls == {"fixture-analyst": 3, "fixture-coder": 2}
    expected_paths = {new} if addition else {old, new}
    assert len(captured) == 1 and expected_paths == set(patch_paths(captured[0]))
    assert _exact(source, new) and not _exact(source, old)
    assert (source / new).read_bytes() == script
    assert subprocess.check_output([f"./{new}"], cwd=source) == b"42\n"
    assert (source / "notes.txt").read_text() == "unstaged notes\n"
    assert (source / ".git/index").read_bytes() == index
    assert _git(source, "worktree", "list", "--porcelain") == worktrees
