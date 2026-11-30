"""Git worktree environment with a non-Git copy fallback."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager

from opencollab.adapters._candidate_increment import _apply_increment
from opencollab.adapters._candidate_physical import (
    _checkout_physical_tree,
    _has_worktree_conversions,
    _initialized_submodule_paths,
    _physical_git,
    _physical_submodule_trees,
    _physical_tree,
    _replay_physical_tree,
    _submodule_base_tree,
    _tree_patch,
)
from opencollab.adapters._env_base import Environment, ExecResult, TextFileRange
from opencollab.adapters._env_local import LocalEnvironment
from opencollab.adapters._env_process import run_process
from opencollab.adapters._env_worktree_submodules import _initialize_source_available_submodules
from opencollab.adapters._git_patch_bytes import _complete, _complete_patch, _patch_temporary
from opencollab.adapters.git_patch import guarded_staged_diff_command
from opencollab.adapters.git_worktree_evidence import (
    ABSENT_REF_OLD_VALUE,
    parse_own_commits,
    select_diff_base,
    validate_worktree_branch,
)
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note

WORKTREE_GIT_TIMEOUT_SECONDS = 30.0
_PORCELAIN_STATUS_CHARS = frozenset(" MADRCU?!")

def _dirty_path_preview(output: str, *, limit: int = 12) -> str:
    paths: list[str] = []
    for record in filter(None, output.split("\0")):
        if (
            len(record) >= 4
            and record[0] in _PORCELAIN_STATUS_CHARS
            and record[1] in _PORCELAIN_STATUS_CHARS
            and record[2] == " "
        ):
            paths.append(record[3:])
        else:
            paths.append(record)
    preview = ", ".join(repr(path) for path in paths[:limit])
    if len(paths) > limit:
        preview += f", ... ({len(paths) - limit} more)"
    return preview

class WorktreeEnvironment(Environment):
    """Give one agent an isolated Git worktree or copied plain directory.

    ``owned_save_dir`` identifies this run's host output. A directory covering
    the source is retained, and Git still checks every tracked change.
    """

    local_filesystem = True
    process_isolated = False

    def __init__(
        self,
        source_workspace: str,
        branch_name: str | None = None,
        *,
        owned_save_dir: str | None = None,
        owned_output_paths: Sequence[str] = (),
    ) -> None:
        super().__init__()
        self._owned_output_paths = {os.path.realpath(path) for path in owned_output_paths}
        self._source = os.path.realpath(os.path.abspath(source_workspace))
        if not os.path.isdir(self._source):
            raise NotADirectoryError(self._source)
        self._owned_save_dir: str | None = None
        if owned_save_dir is not None:
            save_dir = os.path.realpath(os.path.abspath(owned_save_dir))
            try:
                covers_source = os.path.commonpath((self._source, save_dir)) == save_dir
            except ValueError:
                covers_source = False
            if not covers_source:
                self._owned_save_dir = save_dir
        self.source_workspace = self._source
        self.host_workspace = None
        self._branch = validate_worktree_branch(
            branch_name or f"opencollab-wt-{uuid.uuid4().hex[:12]}"
        )
        self._worktree_dir: str | None = None
        self._copy_baseline_dir: str | None = None
        self._copy_exported_diff: str | None = None
        self._local_env: LocalEnvironment | None = None
        self._base_commit: str | None = None
        self._physical_source_trees: dict[str, str] = {}
        self._git_mode = False
        self._branch_owned = False
        self._owned_branch_oid: str | None = None
        self._pending_branch_claim: str | None = None
        self._worktree_registered = False
        self._lifecycle_lock = asyncio.Lock()
        self._source_subdir = ""
        self._repository_root: str | None = None
        self._git_diff_delivery_pending = False
        self._submodule_checkout_trees: dict[tuple[str, str | None], str] = {}
        # Revision measured by the last ``get_diff`` and recorded in
        # ``worktree_changes``. ``None`` before a diff or on the non-Git copy path.
        self._diff_base: str | None = None
        # HEAD and own commits from the same reading as ``_diff_base``.
        # ``_own_commit_count=None`` means the commit list could not be read.
        self._head_commit: str | None = None
        self._own_commits: tuple[str, ...] = ()
        self._own_commit_count: int | None = None

    async def _git(self, *args: str, timeout: float = WORKTREE_GIT_TIMEOUT_SECONDS) -> ExecResult:
        result = await run_process(
            ("git", *args),
            shell=False,
            cwd=self._source,
            timeout=timeout,
        )
        return result.to_exec_result()

    async def setup(self, mount_dir: str | None = None) -> str:
        async with self._lifecycle_lock:
            return await self._setup_locked(mount_dir)

    async def _setup_locked(self, mount_dir: str | None) -> str:
        self._ensure_active()
        if mount_dir is not None:
            raise ValueError("mount_dir is supported only by container environments")
        if self._local_env is not None:
            return self.workspace
        probe = await self._git("rev-parse", "--git-dir")
        if probe.stdout_truncated or probe.stderr_truncated:
            raise RuntimeError("git repository probe output was truncated")
        self._git_mode = probe.returncode == 0
        if self._git_mode:
            top_level = await self._git("rev-parse", "--show-toplevel")
            if (
                top_level.returncode != 0
                or top_level.stdout_truncated
                or top_level.stderr_truncated
            ):
                raise RuntimeError("cannot resolve Git repository root")
            repository_root = os.path.realpath(top_level.stdout.removesuffix("\n"))
            self._repository_root = repository_root
            try:
                contained = os.path.commonpath((repository_root, self._source))
            except ValueError as exc:
                raise RuntimeError("source workspace is outside its Git repository") from exc
            if contained != repository_root:
                raise RuntimeError("source workspace is outside its Git repository")
            relative_source = os.path.relpath(self._source, repository_root)
            self._source_subdir = "" if relative_source == "." else relative_source
        try:
            if self._git_mode:
                await self._setup_git_worktree()
            else:
                await self._setup_directory_copy()
            assert self._worktree_dir is not None
            exposed_workspace = os.path.join(
                self._worktree_dir,
                self._source_subdir,
            )
            if not os.path.isdir(exposed_workspace):
                raise RuntimeError("source subdirectory is absent from the worktree")
            if self._git_mode:
                owner = LocalEnvironment(self._worktree_dir)
                try:
                    await self._copy_source_physical_contents(owner)
                    source_modules = await _initialized_submodule_paths(
                        owner, self._repository_root,
                        source_prefix=self._source_subdir.replace(os.sep, "/").rstrip("/"),
                    )
                    source_trees = await _physical_submodule_trees(
                        owner, self._repository_root,
                        include_paths=source_modules, module_paths=source_modules,
                        exclude_paths=self._source_untracked_exclusions(),
                    )
                    candidate_trees = await _physical_submodule_trees(
                        owner, self._worktree_dir, include_paths=source_modules,
                        source_prefix=self._source_subdir.replace(os.sep, "/").rstrip("/"),
                    )
                    if candidate_trees != source_trees:
                        raise RuntimeError("source submodule physical contents cannot be reproduced in candidate")
                    for path, tree in candidate_trees:
                        original = await _submodule_base_tree(
                            owner, self._worktree_dir, self._base_commit, path,
                        )
                        self._submodule_checkout_trees[path, original] = tree
                finally:
                    await await_owned_operation(owner.cleanup(), propagate_cancellation=True)
        except BaseException as original:
            try:
                await await_owned_operation(
                    self._cleanup_resources(),
                    propagate_cancellation=not isinstance(
                        original,
                        asyncio.CancelledError,
                    ),
                )
            except asyncio.CancelledError:
                if not isinstance(original, asyncio.CancelledError):
                    raise
                raise original
            except BaseException as cleanup_error:
                add_exception_note(
                    original,
                    "worktree setup cleanup failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )
            raise
        self.workspace = exposed_workspace
        self.host_workspace = exposed_workspace
        self._local_env = LocalEnvironment(exposed_workspace)
        return exposed_workspace

    async def _setup_git_worktree(self) -> None:
        status = await self._git(
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        )
        if (
            status.returncode != 0
            or status.stdout_truncated
            or status.stderr_truncated
        ):
            raise RuntimeError("cannot verify that the source workspace is clean")
        dirty = status.stdout
        if self._owned_save_dir is not None and self._repository_root is not None:
            try:
                in_repository = os.path.commonpath((
                    self._owned_save_dir, self._repository_root,
                )) == self._repository_root
            except ValueError:
                in_repository = False
            if in_repository:
                relative_save_dir = os.path.relpath(
                    self._owned_save_dir, self._repository_root,
                ).replace(os.sep, "/")
                # Current run records are host-owned output. Tracked changes
                # still participate in the check, including this folder.
                dirty = "\0".join(
                    record for record in dirty.split("\0")
                    if not (
                        record.startswith("?? ")
                        and record[3:].startswith(relative_save_dir + "/")
                    )
                )
        if dirty:
            raise RuntimeError(
                "source workspace has uncommitted changes: "
                f"{_dirty_path_preview(dirty)}"
            )
        branch_probe = await self._git(
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/heads/{self._branch}",
        )
        if branch_probe.returncode == 0:
            raise RuntimeError(f"git worktree branch already exists: {self._branch}")
        if branch_probe.returncode != 1:
            raise RuntimeError(f"cannot probe worktree branch: {branch_probe.stderr.strip()}")
        base = await self._git("rev-parse", "--verify", "HEAD^{commit}")
        if base.returncode != 0 or base.stdout_truncated or base.stderr_truncated:
            raise RuntimeError("cannot resolve worktree base commit")
        self._base_commit = base.stdout.strip()
        claim_marker = f"opencollab-claim-{uuid.uuid4().hex}"
        self._pending_branch_claim = claim_marker
        claimed = await self._git(
            "update-ref",
            "--create-reflog",
            "-m",
            claim_marker,
            f"refs/heads/{self._branch}",
            self._base_commit,
            ABSENT_REF_OLD_VALUE,
        )
        if claimed.returncode != 0:
            branch_probe = await self._git(
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{self._branch}",
            )
            if branch_probe.returncode == 0:
                raise RuntimeError(f"git worktree branch already exists: {self._branch}")
            raise RuntimeError(f"cannot atomically claim worktree branch: {claimed.stderr.strip()}")
        self._branch_owned = True
        self._owned_branch_oid = self._base_commit
        self._pending_branch_claim = None
        self._worktree_dir = tempfile.mkdtemp(prefix="opencollab-wt-")
        # The claimed ref is an ownership lease, not the worktree's HEAD. A
        # detached worktree keeps its own commits from moving that lease, so a
        # later external ref advance is observable and cannot be deleted by us.
        added = await self._git(
            "worktree",
            "add",
            "--detach",
            self._worktree_dir,
            self._base_commit,
        )
        if added.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {added.stderr.strip()}")
        self._worktree_registered = True
        await self._initialize_available_submodules()

    def _source_untracked_exclusions(self) -> tuple[str, ...]:
        if self._owned_save_dir is None or self._repository_root is None:
            return ()
        relative = os.path.relpath(self._owned_save_dir, self._repository_root)
        return (relative.replace(os.sep, "/"),) if relative != ".." and not relative.startswith(".." + os.sep) else ()

    async def _remember_physical_source(self, revision: str, tree: str) -> None:
        assert self._worktree_dir is not None
        _complete(await self._git_in(
            self._worktree_dir, "update-ref", f"refs/worktree/opencollab-physical-source/{revision}", tree,
        ), "worktree physical source reference")
        self._physical_source_trees[revision] = tree

    async def _copy_source_physical_contents(self, owner: LocalEnvironment) -> None:
        assert self._repository_root is not None and self._worktree_dir is not None
        assert self._base_commit is not None
        source_tree = await _physical_tree(
            owner, self._repository_root, self._base_commit, exclude_paths=self._source_untracked_exclusions(),
        )
        current = await _physical_tree(owner, self._worktree_dir, self._base_commit)
        if current != source_tree:
            async with _patch_temporary(
                owner, self._worktree_dir, "", prefix=".worktree-physical-source-", suffix=".patch",
            ) as patch_file:
                async with _physical_git(owner, self._worktree_dir) as (git, _directory):
                    _complete(await owner.exec_cmd(
                        f"{git} --no-pager diff --binary --full-index --no-ext-diff --no-textconv --no-color "
                        f"--output={shlex.quote(patch_file)} {shlex.quote(current)} {shlex.quote(source_tree)} && "
                        f"{git} apply --binary --whitespace=nowarn -- {shlex.quote(patch_file)}", timeout=900,
                    ), "worktree physical source contents")
        await self._remember_physical_source(self._base_commit, source_tree)

    async def _git_in(self, workspace: str, *args: str) -> ExecResult:
        result = await run_process(
            ("git", "-C", workspace, *args),
            shell=False,
            timeout=WORKTREE_GIT_TIMEOUT_SECONDS,
        )
        return result.to_exec_result()

    async def _initialize_available_submodules(self) -> None:
        repository_root = self._repository_root
        worktree_dir = self._worktree_dir
        if repository_root is None or worktree_dir is None:
            return
        await _initialize_source_available_submodules(
            repository_root,
            worktree_dir,
            git_in=self._git_in,
            source_prefix=self._source_subdir.replace(os.sep, "/").rstrip("/"),
        )

    async def _setup_directory_copy(self) -> None:
        self._copy_baseline_dir = tempfile.mkdtemp(prefix="opencollab-cp-baseline-")
        self._worktree_dir = tempfile.mkdtemp(prefix="opencollab-cp-")
        await await_owned_operation(
            asyncio.to_thread(
                shutil.copytree, self._source, self._copy_baseline_dir,
                dirs_exist_ok=True, symlinks=True, ignore=self._ignore_owned_save_dir,
            ),
            propagate_cancellation=True,
        )
        await await_owned_operation(
            asyncio.to_thread(
                shutil.copytree, self._copy_baseline_dir, self._worktree_dir,
                dirs_exist_ok=True, symlinks=True,
            ),
            propagate_cancellation=True,
        )

    def _ignore_owned_save_dir(self, directory: str, names: list[str]) -> list[str]:
        return [
            name for name in names
            if os.path.join(directory, name) == self._owned_save_dir
            or os.path.realpath(os.path.join(directory, name)) in self._owned_output_paths
        ]

    async def _delete_owned_branch(self, expected_oid: str | None) -> None:
        if not expected_oid:
            return
        deleted = await self._git(
            "update-ref",
            "-d",
            f"refs/heads/{self._branch}",
            expected_oid,
        )
        if deleted.returncode != 0:
            raise RuntimeError(f"cannot delete owned worktree branch: {deleted.stderr.strip()}")
        self._branch_owned = False
        self._owned_branch_oid = None

    @property
    def diff_path_prefix(self) -> str:
        """Repository-relative prefix of this environment's execution workspace."""
        return self._source_subdir.replace(os.sep, "/").rstrip("/")

    @property
    def diff_base(self) -> str | None:
        """The revision the last ``get_diff`` measured against, if any."""
        return self._diff_base

    @property
    def head_commit(self) -> str | None:
        """Return HEAD as read by the last ``get_diff``.

        Returns ``None`` before that reading, on read failure, or for a non-Git copy.
        """
        return self._head_commit

    @property
    def own_commits(self) -> tuple[str, ...]:
        """Return commits reachable from HEAD but not ``diff_base``, newest first.

        Capped at ``_OWN_COMMIT_LIMIT``. ``own_commit_count`` retains the full total.
        """
        return self._own_commits

    @property
    def own_commit_count(self) -> int | None:
        """Return the full commit count, or ``None`` when it could not be read.

        Zero means the agent made no commits.
        """
        return self._own_commit_count

    async def _resolve_own_commits(self, base_revision: str) -> None:
        """Read HEAD, own commits, and their count against one ``base_revision``.

        Called from ``get_diff`` so all three describe the same worktree reading.
        Unavailable HEAD and count remain ``None``.
        """
        self._head_commit = None
        self._own_commits = ()
        self._own_commit_count = None
        worktree = self._worktree_dir
        if worktree is None:
            return
        head = await self._git_in(worktree, "rev-parse", "HEAD")
        if head.returncode != 0 or head.stdout_truncated or head.stderr_truncated:
            return
        self._head_commit = head.stdout.strip() or None
        listed = await self._git_in(
            worktree, "rev-list", f"{base_revision}..HEAD"
        )
        if listed.returncode != 0 or listed.stdout_truncated or listed.stderr_truncated:
            return
        self._own_commits, self._own_commit_count = parse_own_commits(listed.stdout)

    async def _resolve_diff_base(self) -> str:
        """Resolve the start of this worktree's current stretch of work.

        Using the creation base after adopting a teammate's commit would attribute
        that teammate's files to this agent. ``select_diff_base`` interprets the
        per-worktree HEAD reflog to distinguish adoption from the agent's own work.
        Both scheduler and trace diffs resolve their base here.

        Falls back to ``_base_commit`` when the reflog is unavailable or malformed,
        including repositories with ``core.logAllRefUpdates`` disabled.
        """
        assert self._base_commit is not None
        worktree = self._worktree_dir
        if worktree is None:
            return self._base_commit
        reflog = await self._git_in(worktree, "log", "-g", "--format=%H%x09%P%x09%gs", "HEAD")
        if reflog.returncode != 0 or reflog.stdout_truncated or reflog.stderr_truncated:
            return self._base_commit
        return select_diff_base(reflog.stdout, fallback=self._base_commit)

    def retain_changes(self) -> str:
        """Keep a captured workspace when its caller could only deliver an excerpt."""
        if self._worktree_dir is None:
            raise RuntimeError("worktree is unavailable for recovery")
        self._git_diff_delivery_pending = True
        if not self._git_mode:
            self._copy_exported_diff = None
        return self.workspace

    @property
    def recovery_location(self) -> str | None:
        return self.workspace if self._git_diff_delivery_pending else None

    async def get_diff(self) -> str:
        async with self._lifecycle_lock:
            if self.revoked and (self._local_env is not None or self._worktree_dir is None):
                self._ensure_active()
            if self._worktree_dir is None:
                return ""
            async with self._capture_owner() as owner:
                return await self._capture_diff(owner)

    @asynccontextmanager
    async def _capture_owner(self):
        if self._local_env is not None:
            yield self._local_env
            return
        owner = LocalEnvironment(self.workspace)
        try:
            yield owner
        finally:
            await await_owned_operation(owner.cleanup(), propagate_cancellation=True)

    async def _capture_diff(self, owner: LocalEnvironment) -> str:
        if not self._git_mode:
            self._diff_base = None
            self._head_commit = None
            self._own_commits = ()
            self._own_commit_count = None
            diff = await self._directory_copy_diff(owner=owner)
            self._copy_exported_diff = diff
            self._git_diff_delivery_pending = False
            return diff
        self._git_diff_delivery_pending = True
        if self._base_commit is None:
            raise RuntimeError("worktree base commit is unavailable")
        base_revision = await self._resolve_diff_base()
        self._diff_base = base_revision
        await self._resolve_own_commits(base_revision)
        # The guard patch can include source changes that predate this candidate.
        result = await owner.exec_cmd(
            f"cd -- {shlex.quote(self._worktree_dir)} && {{ "
            + guarded_staged_diff_command(base_revision=base_revision)
            + "; } >/dev/null"
        )
        if result.stdout_truncated or result.stderr_truncated:
            raise RuntimeError(
                f"worktree diff exceeded capture limit; worktree retained at {self.workspace}"
            )
        if result.returncode != 0:
            detail = result.stderr.strip() or f"git exited with status {result.returncode}"
            raise RuntimeError(
                f"worktree diff extraction failed: {detail}; "
                f"worktree retained at {self.workspace}"
            )
        ignored = _complete(await self._git_in(
            self._worktree_dir, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
        ), "ignored worktree file inspection")
        if ignored:
            raise RuntimeError(
                "ignored untracked files cannot be delivered as a repository patch; "
                f"worktree retained at {self.workspace}"
            )
        for path, tree in await _physical_submodule_trees(
            owner, self._worktree_dir,
            include_paths=tuple(path for path, _original in self._submodule_checkout_trees),
        ):
            original = await _submodule_base_tree(owner, self._worktree_dir, base_revision, path)
            expected = self._submodule_checkout_trees.get((path, original), original)
            if tree != expected and original is not None and (path, original) not in self._submodule_checkout_trees:
                assert self._repository_root is not None
                source_module = os.path.join(self._repository_root, path)
                available = await self._git_in(source_module, "rev-parse", "--show-toplevel")
                if (
                    available.returncode != 0 or available.stdout_truncated or available.stderr_truncated
                    or os.path.realpath(available.stdout.removesuffix("\n")) != os.path.realpath(source_module)
                ):
                    raise RuntimeError(
                        "source submodule is unavailable for physical comparison; "
                        f"worktree retained at {self.workspace}"
                    )
                source_tree = _complete(await self._git_in(
                    source_module, "rev-parse", "--verify", "HEAD^{tree}",
                ), "source submodule revision").strip()
                if source_tree == original:
                    expected = dict(await _physical_submodule_trees(
                        owner, self._repository_root,
                        include_paths=(path,), module_paths=(path,),
                        exclude_paths=self._source_untracked_exclusions(),
                    ))[path]
                else:
                    expected = await _checkout_physical_tree(owner, source_module, original)
                self._submodule_checkout_trees[path, original] = expected
            if tree != expected:
                raise RuntimeError(
                    "submodule physical changes cannot be delivered as a repository patch; "
                    f"worktree retained at {self.workspace}"
                )
        original = self._physical_source_trees.get(base_revision)
        if original is None:
            assert self._repository_root is not None
            source_tree = await _physical_tree(
                owner, self._repository_root, base_revision, exclude_paths=self._source_untracked_exclusions(),
            )
            original = await _checkout_physical_tree(
                owner, self._repository_root, base_revision, source_tree=source_tree,
            )
            await self._remember_physical_source(base_revision, original)
        current = await _physical_tree(owner, self._worktree_dir, base_revision)
        patch = await _tree_patch(owner, self._worktree_dir, original, current)
        if patch.strip() and (
            await _has_worktree_conversions(owner, self._worktree_dir)
            or await _has_worktree_conversions(owner, self._repository_root)
        ):
            replayed = await _replay_physical_tree(owner, self._repository_root, original, patch)
            if replayed != current:
                raise RuntimeError(
                    "worktree physical changes cannot be delivered as a repository patch; "
                    f"worktree retained at {self.workspace}"
                )
        self._git_diff_delivery_pending = False
        return patch

    async def diff_captured(self, before_patch: str, after_patch: str) -> str:
        """Reconstruct saved directory-copy results before comparing them."""
        self._ensure_active()
        if self._git_mode or self._copy_baseline_dir is None:
            raise RuntimeError("completed change increments require an original directory copy")
        with tempfile.TemporaryDirectory(prefix="opencollab-captured-") as directory:
            before, after = (os.path.join(directory, name) for name in ("before", "after"))
            for target, patch in ((before, before_patch), (after, after_patch)):
                await await_owned_operation(asyncio.to_thread(
                    shutil.copytree, self._copy_baseline_dir, target, symlinks=True,
                ), propagate_cancellation=True)
                if patch.strip():
                    environment = LocalEnvironment(target)
                    try:
                        await _apply_increment(environment, target, patch, repository=False)
                    finally:
                        await environment.cleanup()
            return await self._directory_copy_diff(before, after)

    async def _directory_copy_diff(
        self, before: str | None = None, after: str | None = None,
        *, owner: LocalEnvironment | None = None,
    ) -> str:
        if owner is None:
            async with self._capture_owner() as capture_owner:
                return await self._directory_copy_diff(before, after, owner=capture_owner)
        before = before or self._copy_baseline_dir
        after = after or self._worktree_dir
        if before is None or after is None:
            raise RuntimeError("non-Git worktree baseline is unavailable")
        # Both copies have ASCII basenames under the same temporary parent.
        # Keep TMPDIR out of Git's C-quoted paths before stripping the prefixes.
        command = (
            f"git -C {shlex.quote(os.path.dirname(before))} "
            "diff --no-index --no-renames --binary --full-index --no-ext-diff --no-textconv --no-color --unified=3 "
            "--src-prefix=a/ --dst-prefix=b/ -- "
            f"{shlex.quote(os.path.basename(before))} "
            f"{shlex.quote(os.path.basename(after))}"
        )
        result = await owner.exec_cmd(command)
        if result.stdout_truncated or result.stderr_truncated:
            raise RuntimeError("non-Git worktree diff exceeded capture limit")
        if result.returncode not in (0, 1):
            detail = result.stderr.strip() or f"git exited with status {result.returncode}"
            raise RuntimeError(f"non-Git worktree diff extraction failed: {detail}")
        return await _complete_patch(
            result, "non-Git worktree diff conversion", owner,
            after, "HEAD", None, allowed=(0, 1), before_directory=before,
        )

    async def _ensure_directory_copy_changes_exported(self) -> None:
        if self._git_mode or self._copy_baseline_dir is None or self._worktree_dir is None:
            return
        current = await self._directory_copy_diff()
        if current != (self._copy_exported_diff or ""):
            raise RuntimeError(
                "refusing to clean unexported non-Git worktree changes; "
                "call get_diff() and deliver its artifact first"
            )

    async def exec_cmd(self, cmd: str, timeout: float = 120.0, *, input_bytes: bytes | None = None) -> ExecResult:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        return await self._local_env.exec_cmd(cmd, timeout, input_bytes=input_bytes)

    async def read_file(self, path: str) -> str:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        return await self._local_env.read_file(path)

    async def read_text_range(
        self,
        path: str,
        *,
        offset: int,
        limit: int,
        max_chars: int,
    ) -> TextFileRange:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        return await self._local_env.read_text_range(
            path,
            offset=offset,
            limit=limit,
            max_chars=max_chars,
        )

    async def write_file(self, path: str, content: str) -> None:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        await self._local_env.write_file(path, content)

    async def write_file_with_change(self, path: str, content: str) -> bool | None:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        return await self._local_env.write_file_with_change(path, content)

    async def write_temp_file(
        self,
        content: str,
        *,
        prefix: str,
        suffix: str = ".tmp",
    ) -> str:
        self._ensure_active()
        if self._local_env is None:
            await self.setup()
        assert self._local_env is not None
        return await self._local_env.write_temp_file(content, prefix=prefix, suffix=suffix)

    async def remove_file(self, path: str) -> None:
        if self._local_env is not None:
            await self._local_env.remove_file(path)

    async def _cleanup_resources(self) -> None:
        failures: list[BaseException] = []
        if self._local_env is not None:
            try:
                await self._local_env.cleanup()
            except BaseException as exc:
                raise RuntimeError("worktree cleanup failed") from exc
            else:
                self._local_env = None
        if self._git_mode and self._worktree_dir is not None and not self._worktree_registered:
            listed = await self._git("worktree", "list", "--porcelain", "-z")
            if listed.returncode != 0 or listed.stdout_truncated or listed.stderr_truncated:
                raise RuntimeError("cannot inspect worktree registration before cleanup")
            registered_paths = {
                os.path.realpath(field.removeprefix("worktree "))
                for field in listed.stdout.split("\0")
                if field.startswith("worktree ")
            }
            self._worktree_registered = os.path.realpath(self._worktree_dir) in registered_paths
        if self._git_mode and self._worktree_registered and self._worktree_dir is not None:
            removed = await self._git("worktree", "remove", "--force", self._worktree_dir)
            if removed.returncode != 0:
                failures.append(RuntimeError(f"git worktree remove failed: {removed.stderr.strip()}"))
                # Git can unregister a worktree even when deleting its files
                # fails. Reconcile the lease before retrying directory cleanup.
                listed = await self._git("worktree", "list", "--porcelain", "-z")
                if listed.returncode == 0 and not listed.stdout_truncated and not listed.stderr_truncated:
                    registered_paths = {
                        os.path.realpath(field.removeprefix("worktree "))
                        for field in listed.stdout.split("\0")
                        if field.startswith("worktree ")
                    }
                    self._worktree_registered = os.path.realpath(self._worktree_dir) in registered_paths
            else:
                self._worktree_registered = False
        if not self._worktree_registered and self._worktree_dir is not None:
            try:
                await asyncio.to_thread(shutil.rmtree, self._worktree_dir)
            except FileNotFoundError:
                self._worktree_dir = None
            except BaseException as exc:
                failures.append(exc)
            else:
                self._worktree_dir = None
        if self._worktree_dir is None and self._copy_baseline_dir is not None:
            try:
                await asyncio.to_thread(shutil.rmtree, self._copy_baseline_dir)
            except FileNotFoundError:
                self._copy_baseline_dir = None
            except BaseException as exc:
                failures.append(exc)
            else:
                self._copy_baseline_dir = None
        if self._git_mode and self._pending_branch_claim is not None and not self._branch_owned:
            ref = f"refs/heads/{self._branch}"
            claim = await self._git("reflog", "show", "-1", "--format=%gs", ref)
            if claim.stdout_truncated or claim.stderr_truncated or claim.returncode not in {0, 128}:
                raise RuntimeError("cannot inspect interrupted worktree branch claim")
            if claim.returncode == 0 and claim.stdout.removesuffix("\n") == self._pending_branch_claim:
                branch = await self._git("rev-parse", ref)
                if branch.returncode != 0 or branch.stdout_truncated or branch.stderr_truncated:
                    raise RuntimeError("cannot inspect interrupted worktree branch identity")
                if branch.stdout.strip() == self._base_commit:
                    self._branch_owned = True
                    self._owned_branch_oid = self._base_commit
            self._pending_branch_claim = None
        if self._git_mode and self._branch_owned and not self._worktree_registered:
            expected_oid = self._owned_branch_oid
            if expected_oid is None:
                self._branch_owned = False
            else:
                branch = await self._git("rev-parse", f"refs/heads/{self._branch}")
                if branch.returncode == 0:
                    if branch.stdout.strip() == expected_oid:
                        try:
                            await self._delete_owned_branch(expected_oid)
                        except BaseException as exc:
                            failures.append(exc)
                    else:
                        self._branch_owned = False
                        self._owned_branch_oid = None
                elif branch.returncode == 128:
                    self._branch_owned = False
                    self._owned_branch_oid = None
                else:
                    failures.append(RuntimeError("cannot inspect owned worktree branch"))
        if failures:
            raise RuntimeError("worktree cleanup failed") from failures[0]

    async def cleanup(self) -> None:
        await self._cleanup()

    async def abort(self) -> None:
        self.revoke()
        await await_owned_operation(self._abort(), propagate_cancellation=True)

    async def _abort(self) -> None:
        await self.abort_execution()
        await self._cleanup()

    async def abort_execution(self) -> None:
        self.revoke()
        async with self._lifecycle_lock:
            if self._local_env is not None:
                await self._local_env.abort()
                self._local_env = None

    async def _cleanup(self) -> None:
        async with self._lifecycle_lock:
            await self._ensure_directory_copy_changes_exported()
            if self._git_mode and self._git_diff_delivery_pending:
                raise RuntimeError(
                    "refusing to clean undelivered Git worktree changes; "
                    f"worktree retained at {self.workspace}"
                )
            self.revoke()
            await await_owned_operation(
                self._cleanup_resources(),
                propagate_cancellation=True,
            )

__all__ = ["WorktreeEnvironment"]
