from __future__ import annotations

import asyncio
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.env import LocalEnvironment
from opencollab.application.workflow_candidates import CandidateAdoptionRecoveryError, CandidateWorkspaceTrackingError
from opencollab.tools import builtin_tools
from tests.workflows.test_workflow_candidate_workspace import _git


def _inventory(repo):
    return int(subprocess.run(
        [sys.executable, "-B", "inventory.py"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout)


def _worktrees(repo):
    return [line for line in _git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]


class _PausedPublication(LocalEnvironment):
    def __init__(self, workspace, command, *, no_hardlinks=False):
        super().__init__(str(workspace))
        self.command = command
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()
        self.applied = False
        self.no_hardlinks = no_hardlinks
        self.activation_needed = False

    async def exec_cmd(self, command, timeout=120.0, **kwargs):
        if self.no_hardlinks and "hold_original() {" in command:
            command = "ln() { return 1; }; " + command
        result = await super().exec_cmd(command, timeout, **kwargs)
        self.activation_needed |= "activate-originals" in result.stdout.splitlines()
        if " apply --binary " in command:
            self.applied = True
        if self.command in command and not self.paused.is_set():
            assert result.returncode == 0
            self.paused.set()
            await self.resume.wait()
        return result


@pytest.mark.parametrize("event", [
    "nonconflicting-edit", "after-check", "after-check-no-links", "after-apply", "overlapping-edit",
])
async def test_candidate_adoption_checks_source_revision_around_git_apply(tmp_path, event):
    repo = tmp_path / "source"
    repo.mkdir()
    source = repo / "inventory.py"
    original = "from pathlib import Path\nprice = int(Path('price.txt').read_text())\nprint(price * 1)\n"
    proposed = original.replace("* 1", "* 6")
    source.write_text(original)
    (repo / "price.txt").write_text("7\n")
    (repo / "notes.txt").write_text("Original notes\n")
    _git(repo, "init", "-qb", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c",
         "commit.gpgsign=false", "commit", "-qm", "Prepare inventory")
    _git(repo, "switch", "-qc", "other-market")
    (repo / "price.txt").write_text("11\n")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c",
         "commit.gpgsign=false", "commit", "-qam", "Change market price")
    _git(repo, "switch", "-q", "main")
    worktrees = _worktrees(repo)
    write, bash = builtin_tools("file_write", "bash", headless=False)
    before_apply = event.startswith("after-check")
    owner = _PausedPublication(
        repo, " apply --check --binary " if before_apply else " apply --binary ",
        no_hardlinks=event == "after-check-no-links",
    )
    caller_index = None
    caller_inode = None

    async def edit(child, _inputs):
        await child.execute_verification(write, {"path": source.name, "mode": "create", "content": proposed})
        command = shlex.join((sys.executable, "-B", source.name))
        output = await child.execute_verification(bash, {"command": command})
        assert "42" in output
        assert _inventory(Path(child.workspace_root)) == 42
        return "inventory verified"

    async def run(ctx, inputs):
        nonlocal caller_index, caller_inode
        candidate = await ctx.candidate_workflow(edit, inputs, label="inventory")
        assert candidate.output == "inventory verified"
        assert "+print(price * 6)" in candidate.diff
        adoption = asyncio.create_task(ctx.adopt_candidate(candidate))
        try:
            await asyncio.wait_for(owner.paused.wait(), 10)
            if event != "nonconflicting-edit":
                _git(repo, "switch", "-q", "other-market")
            if event == "overlapping-edit":
                source.write_text(original.replace("* 1", "* 8"))
            (repo / "notes.txt").write_text("User notes\n")
            _git(repo, "add", "notes.txt")
            caller_index = (repo / ".git/index").read_bytes()
            caller_inode = source.stat().st_ino
        finally:
            owner.resume.set()
            await adoption
        return candidate.output

    try:
        result = await OpenCollab(repo, model="offline", environment=owner).workflow(
            run, trace=False, limit_mode="explicit", budget=10_000, timeout=60,
        )
        assert caller_index is not None
        assert (repo / ".git/index").read_bytes() == caller_index
        assert _git(repo, "show", ":notes.txt") == "User notes\n"
        assert _worktrees(repo) == worktrees
        if event == "nonconflicting-edit":
            assert result.ok and result.output == "inventory verified"
            assert _git(repo, "branch", "--show-current").strip() == "main"
            assert _inventory(repo) == 42
        else:
            assert result.status == "failed"
            assert _git(repo, "branch", "--show-current").strip() == "other-market"
            if event == "overlapping-edit":
                assert isinstance(result.error, CandidateAdoptionRecoveryError)
                assert "original files retained" in str(result.error)
                assert _inventory(repo) == 88
            else:
                assert isinstance(result.error, CandidateWorkspaceTrackingError)
                assert _inventory(repo) == 11
        assert owner.applied != before_apply
        if event == "after-check-no-links":
            assert owner.activation_needed
            assert source.stat().st_ino == caller_inode
    finally:
        await owner.cleanup()
