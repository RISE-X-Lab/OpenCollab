"""Exact worktree names for Git indexes on case-insensitive filesystems."""

from __future__ import annotations

import shlex
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from opencollab.adapters._candidate_adoption import _adoption_command
from opencollab.adapters._git_patch_bytes import _complete, _patch_temporary
from opencollab.adapters.git_patch import _stage_case_rename_command

_EXACT_ENTRIES = r'''
exact_path() (
    directory=.
    rest=$1
    while [ -d "$directory" ] && [ ! -L "$directory" ]; do
        name=${rest%%/*}
        matched=
        for entry in "$directory"/* "$directory"/.[!.]* "$directory"/..?*; do
            [ "${entry##*/}" = "$name" ] || continue
            if [ -e "$entry" ] || [ -L "$entry" ]; then matched=$entry; break; fi
        done
        [ -n "$matched" ] || return 1
        case "$rest" in
            */*) directory=$matched; rest=${rest#*/} ;;
            *) return 0 ;;
        esac
    done
    return 1
)

identity() { stat -c '%d:%i' -- "$1" 2>/dev/null || stat -f '%d:%i' -- "$1" 2>/dev/null; }
'''


async def _case_aliases(
    environment: Any, workspace: str, pairs: Sequence[tuple[str, str]], *, repository: bool = True,
) -> tuple[tuple[str, str], ...]:
    if not pairs:
        return ()
    paths = shlex.join(path for pair in pairs for path in pair)
    script = (
        f"cd -- {shlex.quote(workspace)} || exit\n" + _EXACT_ENTRIES
        + f"set -- {paths}\n"
        'while [ "$#" -gt 0 ]; do old=$1; new=$2; shift 2; '
        'if exact_path "$old" || ! exact_path "$new"; then continue; fi; '
        'from=$(identity "$old") && to=$(identity "$new") || continue; '
        '''if [ "$from" = "$to" ]; then printf '%s\\0%s\\0' "$old" "$new"; fi; done'''
    )
    async with _adoption_command(environment, workspace, script, repository=repository) as command:
        listing = _complete(await environment.exec_cmd(command, timeout=120), "candidate case aliases")
    names = listing.removesuffix("\0").split("\0") if listing else ()
    return tuple(zip(names[::2], names[1::2]))


def _case_rename_pairs(old_names: Iterable[str], new_names: Iterable[str]) -> tuple[tuple[str, str], ...]:
    tracked: dict[str, list[str]] = defaultdict(list)
    for path in old_names:
        tracked[path.casefold()].append(path)
    return tuple(
        (old, new) for new in new_names for old in tracked.get(new.casefold(), ()) if old != new
    )


async def _find_case_renames(
    environment: Any, workspace: str, git: str, *, base_revision: str | None = None, repository: bool = True,
) -> tuple[tuple[str, str], ...]:
    untracked = _complete(await environment.exec_cmd(
        f"{git} -c core.ignorecase=false ls-files --others -z", timeout=900,
    ), "candidate untracked case names")
    staged = ""
    if base_revision is not None:
        staged = _complete(await environment.exec_cmd(
            f"{git} diff --cached --no-renames --no-ext-diff --no-textconv --name-only --diff-filter=A -z "
            f"{shlex.quote(base_revision)} --", timeout=900,
        ), "candidate staged case names")
    if not untracked and not staged:
        return ()
    listing = _complete(await environment.exec_cmd(
        f"{git} ls-files --cached -z", timeout=900,
    ), "candidate tracked case names")
    others = tuple(filter(None, untracked.split("\0")))
    tracked = tuple(filter(None, listing.split("\0")))
    staged_names = {path.casefold() for path in filter(None, staged.split("\0"))}
    # An overlay can contain the stale and exact names together.
    targets = (*others, *(name for name in tracked if name.casefold() in staged_names))
    return await _case_aliases(
        environment,
        workspace,
        _case_rename_pairs(tracked, targets),
        repository=repository,
    )


@asynccontextmanager
async def _case_rename_files(
    environment: Any, workspace: str, pairs: Sequence[tuple[str, str]], *, repository: bool = True,
) -> AsyncIterator[tuple[str, str] | None]:
    if not pairs:
        yield None
        return
    async with AsyncExitStack() as files:
        removed, added = [
            await files.enter_async_context(_patch_temporary(
                environment, workspace, "".join(f"{path}\0" for path in dict.fromkeys(names)),
                prefix=".candidate-case-paths-", repository=repository,
            ))
            for names in zip(*pairs)
        ]
        yield removed, added


async def _stage_case_renames(
    environment: Any, workspace: str, git: str, pairs: Sequence[tuple[str, str]], *, repository: bool = True,
) -> None:
    async with _case_rename_files(environment, workspace, pairs, repository=repository) as names:
        if names is not None:
            _complete(await environment.exec_cmd(
                _stage_case_rename_command(git, names), timeout=900,
            ), "candidate case rename capture")


async def _capture_case_renames(environment: Any, workspace: str, git: str) -> None:
    await _stage_case_renames(environment, workspace, git, await _find_case_renames(environment, workspace, git))


async def _seed_case_rename_index(
    environment: Any, workspace: str, git: str, base_revision: str,
) -> tuple[tuple[str, str], ...]:
    ignore_case = _complete(await environment.exec_cmd(
        f"{git} read-tree {shlex.quote(base_revision)} && "
        f"({git} config --bool --get core.ignorecase || test $? = 1)",
        timeout=900,
    ), "candidate index initialization").strip()
    return await _find_case_renames(environment, workspace, git) if ignore_case == "true" else ()


async def _recase_owned_parents(
    environment: Any, workspace: str, renames: Sequence[tuple[str, str]],
) -> None:
    directories = set()
    for old, new in renames:
        old_parts, new_parts = old.split("/")[:-1], new.split("/")[:-1]
        for depth, (old_part, new_part) in enumerate(zip(old_parts, new_parts)):
            if old_part != new_part:
                prefix = new_parts[:depth]
                directories.add(("/".join((*prefix, old_part)), "/".join((*prefix, new_part))))
    if not directories:
        return
    pairs = sorted(directories, key=lambda pair: (pair[0].count("/"), pair))
    paths = shlex.join(path for pair in pairs for path in pair)
    script = (
        f"cd -- {shlex.quote(workspace)} || exit\n" + _EXACT_ENTRIES
        + f"set -- {paths}\n"
        + r'''
while [ "$#" -gt 0 ]; do
    old=$1; new=$2; shift 2
    if exact_path "$new" || ! exact_path "$old" || [ ! -d "$old" ] || [ -L "$old" ]; then continue; fi
    from=$(identity "$old") && to=$(identity "$new") || continue
    [ "$from" = "$to" ] || continue
    parent=${old%/*}
    if [ "$parent" = "$old" ]; then parent=.; fi
    holder=$(mktemp -d "$parent/.candidate-recase-XXXXXXXX") || exit
    mv -- "$old" "$holder/original" && mv -- "$holder/original" "$new" && rmdir -- "$holder" || exit
done
'''
    )
    async with _adoption_command(environment, workspace, script, repository=True) as command:
        _complete(await environment.exec_cmd(command, timeout=120), "candidate source parent spelling")
