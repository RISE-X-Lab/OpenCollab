"""Compare a retained source state across Git conversion changes."""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from opencollab.adapters._candidate_case_publish import (
    _case_identity,
    _case_move,
    _case_targets,
    _current_spelling,
    _normalize_case_index,
)
from opencollab.adapters._candidate_casepaths import (
    _case_rename_files,
    _case_workspace_hint,
    _find_case_renames,
)
from opencollab.adapters._candidate_physical import (
    _has_worktree_conversions,
    _initialized_submodule_paths,
    _physical_submodule_trees,
    _physical_tree,
    _submodule_base_tree,
    _tree_patch,
)
from opencollab.adapters._git_patch_bytes import _complete, _complete_patch, _patch_temporary
from opencollab.adapters.git_patch import _git_command_and_config_guard, guarded_staged_diff_command
from opencollab.patches import patch_paths


async def _strict_worktree_patch(
    environment: Any, workspace: str, revision: str, *,
    operation: str, timeout: float, untracked_exclusions: Sequence[str] = (),
    reject_ignored_untracked: bool = True,
) -> str:
    git, guard = _git_command_and_config_guard()
    prefix = f"cd -- {shlex.quote(workspace)} && "
    ignore_case = _complete(await environment.exec_cmd(
        prefix + _case_workspace_hint(workspace, git), timeout=timeout,
    ), "team worktree case matching").strip()
    async with AsyncExitStack() as files:
        case_names = None
        if ignore_case == "true":
            index = await files.enter_async_context(_patch_temporary(
                environment, workspace, "", prefix=".candidate-team-source-index-",
            ))
            indexed = f"GIT_INDEX_FILE={shlex.quote(index)} {git}"
            _complete(await environment.exec_cmd(
                f"{prefix}{guard}{indexed} read-tree {shlex.quote(revision)}", timeout=timeout,
            ), "team worktree rename index")
            git_at_root = f"{indexed} -C {shlex.quote(workspace)} -c safe.directory={shlex.quote(workspace)}"
            worktree_git = f"{git} -C {shlex.quote(workspace)}"
            aliases = await _find_case_renames(
                environment, workspace, git_at_root, base_revision=revision, worktree_git=worktree_git,
            )
            case_names = await files.enter_async_context(_case_rename_files(environment, workspace, aliases))
        return await _complete_patch(
            await environment.exec_cmd(prefix + guarded_staged_diff_command(
                base_revision=revision,
                reject_ignored_untracked=reject_ignored_untracked,
                exclude_untracked_paths=untracked_exclusions,
                case_rename_files=case_names,
            ), timeout=timeout),
            operation, environment, workspace, revision, None, captured_blobs=True,
        )


async def _apply_owned_source_patch(
    environment: Any, workspace: str, base_revision: str, patch: str, patch_file: str, *, git: str, guard: str,
) -> None:
    paths = patch_paths(patch)
    aliases = await _case_targets(environment, workspace, paths)
    command = f"cd -- {shlex.quote(workspace)} && {guard}"
    options = f"--binary --whitespace=nowarn -- {shlex.quote(patch_file)}"
    if not aliases:
        _complete(await environment.exec_cmd(
            f"{command}{git} apply --index {options}", timeout=900,
        ), "candidate source contents")
        return
    async with _patch_temporary(environment, workspace, "", prefix=".candidate-source-checkout-") as index:
        before_tree = shlex.quote(base_revision)
        indexed = f"GIT_INDEX_FILE={shlex.quote(index)} {git}"
        target_tree = _complete(await environment.exec_cmd(
            f"{command}{indexed} read-tree {before_tree} && {indexed} apply --cached {options} && "
            f"{indexed} write-tree",
            timeout=900,
        ), "candidate source target tree").strip()
        paths_on_disk = {path: _current_spelling(path, aliases) for path in paths}
        moves = await _normalize_case_index(
            environment, workspace, lambda arguments: f"{command}{indexed} {arguments}", paths_on_disk, aliases,
        )
        checkout_tree = _complete(await environment.exec_cmd(
            f"{command}{indexed} write-tree", timeout=900,
        ), "candidate source checkout tree").strip()
        # Keep Git's sparse checkout behavior while moving case aliases explicitly.
        _complete(await environment.exec_cmd(
            f"{command}{git} update-index --refresh && {git} read-tree -m -u --no-recurse-submodules "
            f"{before_tree} {shlex.quote(checkout_tree)}",
            timeout=900,
        ), "candidate source contents")
    for source, destination in moves:
        identity = await _case_identity(environment, workspace, source)
        await _case_move(environment, workspace, source, destination, identity)
    _complete(await environment.exec_cmd(
        f"{command}{git} read-tree {shlex.quote(target_tree)}", timeout=900,
    ), "candidate source index")


@dataclass(slots=True)
class _SourceSnapshot:
    owner: Any
    root: str
    revision: str
    index_revision: str
    patch: str
    excluded: tuple[str, ...]
    physical_tree: str | None
    modules: tuple[tuple[str, str], ...]
    initialized: tuple[str, ...]

    async def _original_tree(self) -> str:
        environment = self.owner._environment
        async with _patch_temporary(environment, self.root, self.patch, prefix=".candidate-source-original-") as patch:
            async with _patch_temporary(environment, self.root, "", prefix=".candidate-source-index-") as index:
                git = f"GIT_NO_REPLACE_OBJECTS=1 GIT_INDEX_FILE={shlex.quote(index)} git -C {shlex.quote(self.root)}"
                command = f"{git} read-tree {shlex.quote(self.revision)}"
                if self.patch.strip():
                    command += f" && {git} apply --cached --binary --whitespace=nowarn -- {shlex.quote(patch)}"
                if self.excluded:
                    command += (
                        f" && {git} --literal-pathspecs rm -r --quiet --cached --ignore-unmatch -- "
                        f"{shlex.join(self.excluded)}"
                    )
                return _complete(await environment.exec_cmd(
                    f"{command} && {git} write-tree", timeout=900,
                ), "original source contents").strip()

    def _included(self, paths: tuple[str, ...]) -> set[str]:
        return {path for path in paths if not any(
            path == excluded or path.startswith(excluded + "/") for excluded in self.excluded
        )}

    async def changed(self, patch: str | None) -> bool:
        if patch is None:
            raise RuntimeError("candidate source diff is unavailable")
        if (
            await self.owner.source_revision() != self.revision
            or await self.owner.source_index_revision() != self.index_revision
        ):
            return True
        environment = self.owner._environment
        untracked_excluded = (*await self.owner._source_untracked_paths(self.root), *self.excluded)
        initialized = await _initialized_submodule_paths(environment, self.root)
        if self._included(initialized) != self._included(self.initialized):
            return True
        current_modules = dict(await _physical_submodule_trees(
            environment, self.root, include_paths=tuple(path for path, _tree in self.modules),
            exclude_paths=untracked_excluded, exclude_tree_paths=self.excluded,
            module_paths=initialized,
        ))
        original_modules = dict(self.modules)
        for path in original_modules.keys() | current_modules.keys():
            before, after = original_modules.get(path), current_modules.get(path)
            if before is None:
                before = await _submodule_base_tree(environment, self.root, self.revision, path)
            if before == after:
                continue
            if before is None or after is None:
                return True
            excluded = tuple(item[len(path) + 1:] for item in self.excluded if item.startswith(path + "/"))
            if not excluded or (await _tree_patch(
                environment, self.root + "/" + path, before, after, exclude_paths=excluded,
            )).strip():
                return True
        if self.physical_tree is None and patch == self.patch and not await _has_worktree_conversions(
            environment, self.root, exclude_paths=self.excluded,
            exclude_untracked_paths=untracked_excluded,
        ):
            return False
        # A plain source's saved Git patch contains its physical bytes. Build
        # that original tree only when a later conversion or diff requires it.
        original = self.physical_tree or await self._original_tree()
        current = await _physical_tree(
            environment, self.root, self.revision,
            exclude_paths=untracked_excluded, exclude_tree_paths=self.excluded,
        )
        return current != original


async def _source_snapshot(owner: Any, patch: str | None, excluded: tuple[str, ...]) -> _SourceSnapshot:
    if patch is None:
        raise RuntimeError("candidate source diff is unavailable")
    root = await owner._repository_root()
    environment = owner._environment
    revision = await owner.source_revision()
    index_revision = await owner.source_index_revision()
    untracked_excluded = (*await owner._source_untracked_paths(root), *excluded)
    initialized = await _initialized_submodule_paths(environment, root)
    modules = await _physical_submodule_trees(
        environment, root, exclude_paths=untracked_excluded, exclude_tree_paths=excluded,
        module_paths=initialized,
    )
    physical_tree = None
    if await _has_worktree_conversions(
        environment, root, exclude_paths=excluded, exclude_untracked_paths=untracked_excluded,
    ):
        physical_tree = await _physical_tree(
            environment, root, revision, exclude_paths=untracked_excluded, exclude_tree_paths=excluded,
        )
    return _SourceSnapshot(
        owner, root, revision, index_revision, patch, excluded,
        physical_tree, modules, initialized,
    )
