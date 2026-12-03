"""Verify exact source path spelling through public candidate worktree creation."""

import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unicodedata import normalize

import pytest

from opencollab import OpenCollab
from opencollab.adapters import _candidate_casepaths, _git_patch_bytes
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.workflow_candidates import CandidateWorkspaceTrackingError
from opencollab.environments import local_environment
from opencollab.patches import patch_entries
from opencollab.tools import builtin_tools
from tests.workflows.test_candidate_workspace_submodules import _partly_initialized_source
from tests.workflows.test_workflow_candidate_workspace import _git, _repository


@pytest.mark.parametrize("listing", ["large", "plain"])
async def test_candidate_delivers_edits_beside_ignored_dependency_tree(tmp_path, monkeypatch, listing):
    repo = _repository(tmp_path)
    _git(repo, "config", "core.ignorecase", "true")
    (repo / ".gitignore").write_text("/.venv/\n")
    source = repo / "source.py"
    source.write_text("print(7 * 1)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Add inventory fixture")
    cache = repo / ".venv/lib/python3.12/site-packages"
    cache.mkdir(parents=True)
    file_count = 5_000 if listing == "large" else 8
    for index in range(file_count):
        package = cache / f"dependency_{index // 100:03d}"
        package.mkdir(exist_ok=True)
        (package / f"resource_{index:05d}_{'data' * 48}.json").touch()
    assert _git(repo, "ls-files", "--others", "--exclude-standard", "-z") == ""
    assert (len(_git(repo, "ls-files", "--others", "-z")) > 1024 * 1024) is (listing == "large")
    caller_index = (repo / ".git/index").read_bytes()
    worktrees_before = _git(repo, "worktree", "list", "--porcelain")
    write, bash = builtin_tools("file_write", "bash", headless=False)

    async def verify_candidate(child, _args):
        workspace = Path(child.workspace_root)
        assert not (workspace / ".venv").exists()
        assert (workspace / source.name).read_text() == "print(7 * 1)\n"
        await child.execute_verification(write, {
            "path": source.name, "mode": "create", "content": "print(7 * 6)\n",
        })
        output = await child.execute_verification(bash, {
            "command": shlex.join((sys.executable, "-B", source.name)),
        })
        assert "42" in output
        return "verified inventory"

    async def flow(ctx, args):
        candidate = await ctx.candidate_workflow(verify_candidate, args, label="inventory")
        assert candidate.output == "verified inventory"
        assert patch_entries(candidate.diff) == [(source.name, source.name)]
        await ctx.adopt_candidate(candidate)
        return candidate.output

    environment = local_environment(repo) if listing == "plain" else None
    if environment is not None:
        execute = environment.exec_cmd

        async def plain_command_result(command, *args, **kwargs):
            receipt = await execute(command, *args, **kwargs)
            if "ls-files --others -z" in command:
                return SimpleNamespace(returncode=receipt.returncode, stdout=receipt.stdout, stderr=receipt.stderr)
            return receipt

        monkeypatch.setattr(environment, "exec_cmd", plain_command_result)
    try:
        result = await OpenCollab(repo, model="offline", environment=environment).workflow(
            flow, trace=False, limit_mode="explicit", budget=10_000, timeout=60,
        )
    finally:
        if environment is not None:
            await environment.cleanup()
    assert result.ok, repr(result.error)
    assert result.output == "verified inventory"
    assert subprocess.run(
        [sys.executable, "-B", source.name], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout == "42\n"
    assert (repo / ".git/index").read_bytes() == caller_index
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees_before
    assert sum(path.is_file() for path in cache.glob("*/*")) == file_count


async def test_paged_case_listing_preserves_unicode_with_text_receipts(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    (repo / ("a" * 100 + "é.txt")).touch()
    (repo / ("z" * 160 + ".log")).touch()
    native = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.ignorecase=false", "ls-files", "--others", "-z"],
        check=True, capture_output=True,
    ).stdout
    inside_character = next(i for i, byte in enumerate(native) if byte >= 0x80) + 1
    capacity = inside_character * 2
    assert len(native) > capacity
    monkeypatch.setattr(_git_patch_bytes, "PROCESS_OUTPUT_CAPTURE_BYTES", capacity)
    environment = local_environment(repo)
    execute = environment.exec_cmd

    async def text_receipt(command, *args, **kwargs):
        receipt = await execute(command, *args, **kwargs)
        if command.endswith("ls-files --others -z"):
            return SimpleNamespace(
                returncode=receipt.returncode, stdout=native[:capacity].decode(errors="replace"),
                stderr=receipt.stderr, stdout_truncated=True,
            )
        return SimpleNamespace(returncode=receipt.returncode, stdout=receipt.stdout, stderr=receipt.stderr)

    monkeypatch.setattr(environment, "exec_cmd", text_receipt)
    try:
        git = f"git -C {shlex.quote(str(repo))}"
        names = await _candidate_casepaths._case_names(
            environment, str(repo), f"{git} -c core.ignorecase=false ls-files --others -z",
            "candidate untracked case names", repository=True,
        )
        assert names.encode() == native
    finally:
        await environment.cleanup()


@pytest.mark.parametrize(
    "staged,directory,upper,checkout",
    [
        (True, False, False, "ordinary"),
        (True, False, True, "ordinary"),
        (False, False, False, "ordinary"),
        (False, False, True, "ordinary"),
        (True, True, False, "ordinary"),
        (True, True, True, "ordinary"),
        (False, True, False, "ordinary"),
        (False, True, True, "ordinary"),
        (False, False, False, "ignored"),
        (True, False, False, "converted"),
        (False, False, False, "converted-target"),
        (True, True, False, "team"),
        (False, False, True, "team"),
        (True, False, False, "submodules"),
        (False, False, True, "sparse-index"),
        (True, False, False, "unicode"),
        (False, False, False, "unicode"),
        (False, False, False, "decomposed"),
        (True, False, False, "ignorecase-disabled"),
        (False, False, False, "ignorecase-disabled"),
        (False, False, False, "staged-addition"),
        (False, True, False, "staged-addition"),
        (False, False, False, "team-staged-addition"),
        (False, True, False, "team-staged-addition"),
    ],
)
async def test_candidate_starts_with_exact_source_spelling(tmp_path, staged, directory, upper, checkout):
    repo = _partly_initialized_source(tmp_path) if checkout == "submodules" else _repository(tmp_path)
    old_name, new_name = ("NOTES", "notes") if upper else ("notes", "NOTES")
    if checkout == "unicode":
        old_name, new_name = "État.txt", "état.txt"
    if checkout == "decomposed":
        old_name, new_name = "E\u0301tat.txt", "e\u0301tat.txt"
    old = repo / old_name
    new = repo / new_name
    if directory:
        old.mkdir()
        (old / "nested").mkdir()
        original = old / "nested" / "document.txt"
        renamed = new / "nested" / "document.txt"
        (old / "tracked-sibling.txt").write_text("tracked sibling\n")
    else:
        original, renamed = old, new
    original.write_bytes(b"source notes\n" * 4)
    if checkout == "converted":
        (repo / ".gitattributes").write_text(f"{old_name} text eol=crlf\n{new_name} text eol=crlf\n")
    if checkout == "converted-target":
        (repo / ".gitattributes").write_text(f"{new_name} text eol=crlf\n")
    if checkout == "ignored":
        (repo / ".gitignore").write_text(f"/{new_name}\n")
        _git(repo, "add", "--force", "--", old_name)
    if checkout == "sparse-index":
        (repo / "archive").mkdir()
        (repo / "archive" / "untouched.txt").write_text("out of cone\n")
    _git(repo, "add", ".")
    if not checkout.endswith("staged-addition"):
        _git(repo, "commit", "-m", "test: add inventory source")
    else:
        _git(repo, "update-index", "--assume-unchanged", "--", original.relative_to(repo).as_posix())
    if checkout == "sparse-index":
        _git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "other")
        assert not (repo / "archive" / "untouched.txt").exists()
    # A distinct ignored destination needs a staged move on case-sensitive volumes.
    if staged or (checkout == "ignored" and not new.exists()):
        # Git treats an existing directory destination as a container.
        if (directory and new.exists()) or checkout == "unicode":
            _git(repo, "mv", old_name, "intermediate")
            _git(repo, "mv", "intermediate", new_name)
        else:
            _git(repo, "mv", old_name, new_name)
    else:
        old.rename(new)
    if checkout == "ignorecase-disabled":
        _git(repo, "config", "core.ignorecase", "false")
    assert new.name in {entry.name for entry in repo.iterdir()}
    source_bytes = b"unstaged notes\nsource notes\nsource notes\nsource notes\n"
    renamed.write_bytes(source_bytes)
    if directory:
        (new / "draft.txt").write_text("user untracked draft\n")
    (repo / "source.py").write_text("value = 2\n")
    _git(repo, "add", "source.py")
    (repo / "source.py").write_text("value = 3\n")
    index_file = repo / ".git/index"
    index_before = index_file.read_bytes()
    index_entries = _git(repo, "ls-files", "-v")
    worktrees_before = _git(repo, "worktree", "list", "--porcelain")
    observed = []

    async def examine(child, _inputs):
        candidate_repo = Path(child.workspace_root)
        observed.append(candidate_repo)
        names = {entry.name for entry in candidate_repo.iterdir()}
        if checkout == "decomposed":
            names = {normalize("NFC", name) for name in names}
            assert normalize("NFC", new_name) in names and normalize("NFC", old_name) not in names
        else:
            assert new_name in names and old_name not in names
        assert (candidate_repo / renamed.relative_to(repo)).read_bytes() == source_bytes
        if checkout.endswith("staged-addition"):
            old_path = original.relative_to(repo).as_posix()
            new_path = renamed.relative_to(repo).as_posix()
            assert f"h {old_path}" in index_entries.splitlines()
            candidate_entries = _git(candidate_repo, "ls-files", "-v").splitlines()
            assert f"H {new_path}" in candidate_entries
            assert all(entry[2:] != old_path for entry in candidate_entries)
        if directory:
            assert (candidate_repo / new_name / "tracked-sibling.txt").read_text() == "tracked sibling\n"
            assert (candidate_repo / new_name / "draft.txt").read_text() == "user untracked draft\n"
        if checkout == "submodules":
            assert (candidate_repo / "vendor/required/source.py").read_text() == "value = 1\n"
            assert not list((candidate_repo / "vendor/optional").iterdir())
        assert (candidate_repo / "source.py").read_text() == "value = 3\n"
        (candidate_repo / "source.py").write_text("value = 42\n")
        return "checked source spelling"

    async def flow(ctx, inputs):
        run = await ctx.candidate_workflow(examine, inputs, label="inventory candidate")
        assert run.output == "checked source spelling"
        assert patch_entries(run.diff) == [("source.py", "source.py")]
        await ctx.adopt_candidate(run)
        return run.output

    if checkout in {"team", "team-staged-addition"}:
        pool = WorktreePool(str(repo), use_worktrees=True, enable_adoption=True)
        try:
            environment = await pool.acquire("coder")
            await examine(SimpleNamespace(workspace_root=environment.workspace), {})
            patch = await environment.get_diff()
            assert patch_entries(patch) == [("source.py", "source.py")]
            await pool.adopt(patch)
        finally:
            await pool.release()
    else:
        result = await OpenCollab(repo, model="offline").workflow(flow, trace=False)
        assert result.ok, result.reason
    assert (repo / "source.py").read_text() == "value = 42\n"
    assert renamed.read_bytes() == source_bytes
    assert index_file.read_bytes() == index_before
    assert _git(repo, "ls-files", "-v") == index_entries
    assert _git(repo, "show", ":source.py").strip() == "value = 2"
    assert observed and all(not path.exists() for path in observed)
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees_before


async def test_source_spelling_change_preserves_candidate_for_recovery(tmp_path):
    repo = _repository(tmp_path)
    (repo / "notes").write_text("source notes\n")
    _git(repo, "add", "notes")
    _git(repo, "commit", "-m", "test: add source notes")
    index_before = (repo / ".git/index").read_bytes()
    candidate_paths = []

    async def change_source(child, _inputs):
        path = Path(child.workspace_root)
        candidate_paths.append(path)
        (path / "source.py").write_text("value = 42\n")
        (repo / "notes").rename(repo / "NOTES")
        return "source changed"

    async def flow(ctx, inputs):
        return (await ctx.candidate_workflow(change_source, inputs, label="source spelling drift")).output

    try:
        result = await OpenCollab(repo, model="offline").workflow(flow, trace=False)
        assert isinstance(result.error, CandidateWorkspaceTrackingError)
        assert candidate_paths and (candidate_paths[0] / "source.py").read_text() == "value = 42\n"
        assert {path.name for path in repo.iterdir() if path.name.lower() == "notes"} == {"NOTES"}
        assert (repo / "source.py").read_text() == "value = 1\n"
        assert (repo / ".git/index").read_bytes() == index_before
    finally:
        for path in candidate_paths:
            if path.exists():
                _git(repo, "worktree", "remove", "--force", "--", str(path))


async def test_candidate_file_tool_uses_the_recased_source_directory(tmp_path):
    repo = _repository(tmp_path)
    old = repo / "inventory"
    old.mkdir()
    (old / "notes.txt").write_text("retained\n")
    _git(repo, "add", "inventory")
    _git(repo, "commit", "-m", "test: prepare source subdirectory")
    current = repo / "Inventory"
    old.rename(current)
    (current / "draft.txt").write_text("user draft\n")
    index_before = (repo / ".git/index").read_bytes()
    write, = builtin_tools("file_write", headless=False)

    async def examine(child, _inputs):
        assert Path(child.workspace_root).name == "Inventory"
        assert Path(child.workspace_root, "draft.txt").read_text() == "user draft\n"
        return await child.execute_verification(write, {
            "path": "notes.txt", "mode": "create", "content": "updated\n",
        })

    async def flow(ctx, inputs):
        run = await ctx.candidate_workflow(examine, inputs, label="source subdirectory")
        assert patch_entries(run.diff) == [("Inventory/notes.txt", "Inventory/notes.txt")]
        await ctx.adopt_candidate(run)

    result = await OpenCollab(current, model="offline").workflow(flow, trace=False)
    assert result.ok, result.reason
    assert (current / "notes.txt").read_text() == "updated\n"
    assert (repo / ".git/index").read_bytes() == index_before
