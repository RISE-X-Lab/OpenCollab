"""Candidate adoption preserves directory subtrees with component boundaries."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.environments import local_environment


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *arguments], text=True)

def _source(tmp_path: Path, monkeypatch) -> Path:
    config = tmp_path / "gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("tests", "tests-other", "test data"):
        (root / name).mkdir()
        (root / name / "check.py").write_text("protected = True\n")
    (root / "app.py").write_text("initial = 1\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(
        root, "-c", "user.name=Kai", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm",
        "test: \u521b\u5efa\u8def\u5f84\u4fdd\u62a4\u6848\u4f8b",
    )
    (root / "app.py").write_text("user_change = 2\n")
    _git(root, "add", "app.py")
    (root / "notes.txt").write_text("user notes\n")
    return root

@pytest.mark.parametrize(("preserved", "target"), [
    ("tests", "tests/check.py"),
    ("./tests/", "tests/check.py"),
    ("tests/inner/..", "tests/check.py"),
    ("tests/check.py", "tests/check.py"),
    ("test data", "test data/check.py"),
    (".", "app.py"),
])
async def test_candidate_rejects_changes_under_preserved_paths(
    tmp_path, monkeypatch, preserved, target,
):
    root = _source(tmp_path, monkeypatch)
    environment = local_environment(root)
    await environment.setup()
    workspace = EnvCandidateWorkspace(environment)
    index_before = _git(root, "diff", "--cached")
    status_before = _git(root, "status", "--porcelain")
    original = (root / target).read_bytes()
    lease = await workspace.acquire("candidate")
    try:
        await lease.environment.write_file(target, "candidate_change = 3\n")
        patch = await lease.diff()
        assert patch.strip()
        with pytest.raises(ValueError, match="preserved path"):
            await workspace.adopt(patch, preserve_paths=[preserved])
        assert (root / target).read_bytes() == original
        assert _git(root, "diff", "--cached") == index_before
        assert _git(root, "status", "--porcelain") == status_before
        assert (root / "notes.txt").read_text() == "user notes\n"
    finally:
        await lease.cleanup()
        await environment.cleanup()

@pytest.mark.parametrize(("preserved", "target"), [
    ("tests", "tests-other/check.py"),
    ("tests/check.py", "tests/check.py.extra"),
    ("test data", "test data-other.py"),
])
async def test_candidate_allows_distinct_path_components(
    tmp_path, monkeypatch, preserved, target,
):
    root = _source(tmp_path, monkeypatch)
    environment = local_environment(root)
    await environment.setup()
    workspace = EnvCandidateWorkspace(environment)
    index_before = _git(root, "diff", "--cached")
    lease = await workspace.acquire("candidate")
    try:
        await lease.environment.write_file(target, "allowed_change = 4\n")
        await workspace.adopt(await lease.diff(), preserve_paths=[preserved])
        assert (root / target).read_text() == "allowed_change = 4\n"
        assert (root / "tests/check.py").read_text() == "protected = True\n"
        assert _git(root, "diff", "--cached") == index_before
        assert (root / "notes.txt").read_text() == "user notes\n"
    finally:
        await lease.cleanup()
        await environment.cleanup()


async def _adopt_file_edit(root, target, preserved):
    async def edit(child, _):
        destination = Path(child.workspace_root) / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("candidate_change = True\n")

    async def flow(ctx, _):
        candidate = await ctx.candidate_workflow(edit, {}, label="edit")
        assert "+candidate_change = True" in candidate.diff
        try:
            await ctx.adopt_candidate(candidate, preserve_paths=[preserved])
        except ValueError as error:
            assert "preserved path" in str(error)
            return "preserved"
        return "applied"

    result = await OpenCollab(root).workflow(flow, trace=False)
    assert result.ok, result.reason
    return result.output


@pytest.mark.parametrize("target, preserved, protected_file", [
    pytest.param("tests/check.py", "Tests", "Tests/check.py", id="directory-case"),
    pytest.param("tests/check.py", "TESTS/CHECK.PY", "TESTS/CHECK.PY", id="file-case"),
    pytest.param("Caf\u00e9/check.py", "Cafe\u0301", "Cafe\u0301/check.py", id="unicode"),
])
async def test_public_candidate_preserves_equivalent_worktree_names(
    tmp_path, monkeypatch, target, preserved, protected_file,
):
    root = _source(tmp_path, monkeypatch)
    original = "protected = True\n"
    changed = "candidate_change = True\n"
    destination = root / target
    if not destination.exists():
        destination.parent.mkdir()
        destination.write_text(original)
        _git(root, "add", target)
    protected = root / protected_file
    same_entry = protected.exists() and protected.samefile(destination)
    if not same_entry:
        protected.parent.mkdir(parents=True, exist_ok=True)
        protected.write_text(original)
    index = (root / ".git/index").read_bytes()
    assert await _adopt_file_edit(root, target, preserved) == ("preserved" if same_entry else "applied")
    assert destination.read_text() == (original if same_entry else changed)
    assert protected.read_text() == original
    assert (root / ".git/index").read_bytes() == index
    assert (root / "notes.txt").read_text() == "user notes\n"


@pytest.mark.parametrize("target, preserved, witness, alias", [
    pytest.param("tests/new.py", "TESTS/new.py", "tests/check.py", "TESTS/check.py", id="parent-case"),
    pytest.param("tests/new.py", "tests/NEW.PY", "tests/check.py", "tests/CHECK.PY", id="leaf-case"),
    pytest.param("tests/newdir/file.py", "TESTS/NEWDIR", "tests/check.py", "TESTS/CHECK.PY", id="new-directory"),
    pytest.param(
        "tests/caf\u00e9.py", "tests/cafe\u0301.py", "tests/Caf\u00e9.txt", "tests/Cafe\u0301.txt", id="unicode",
    ),
])
async def test_public_candidate_preserves_prospective_equivalent_names(
    tmp_path, monkeypatch, target, preserved, witness, alias,
):
    root = _source(tmp_path, monkeypatch)
    original = root / witness
    if not original.exists():
        original.write_text("filesystem spelling witness\n")
    same_entry = (root / alias).exists() and (root / alias).samefile(original)
    assert not (root / target).exists()
    assert not (root / preserved).exists()
    index = (root / ".git/index").read_bytes()

    outcome = await _adopt_file_edit(root, target, preserved)
    assert outcome == ("preserved" if same_entry else "applied")
    assert not (root / preserved).exists()
    if same_entry:
        assert not (root / target).exists()
    else:
        assert (root / target).read_text() == "candidate_change = True\n"
    assert not list(root.rglob(".candidate-lookup-*"))
    assert (root / ".git/index").read_bytes() == index
