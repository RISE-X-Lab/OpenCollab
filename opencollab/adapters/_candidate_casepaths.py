"""Exact worktree names for Git indexes on case-insensitive filesystems."""

from __future__ import annotations

import posixpath
import shlex
import sys
import unicodedata
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from opencollab.adapters._candidate_adoption import _adoption_command
from opencollab.adapters._env_process import PROCESS_OUTPUT_CAPTURE_BYTES
from opencollab.adapters._env_vm import VMEnvironment
from opencollab.adapters._git_patch_bytes import _complete, _patch_temporary
from opencollab.adapters.git_patch import _stage_case_rename_command
from opencollab.application.async_timeout import await_owned_operation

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

_CANONICAL_CASE_ENTRIES = r'''
import os
import sys
from collections import defaultdict
from functools import lru_cache
from unicodedata import normalize

def identity(path):
    try:
        entry = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return f"{entry.st_dev}:{entry.st_ino}"

@lru_cache(maxsize=512)
def names(directory):
    actual = set(os.listdir(directory))
    canonical = defaultdict(list)
    for name in actual:
        canonical[normalize("NFC", name)].append(name)
    return actual, canonical

def exact_path(path):
    directory = "."
    for component in path.split("/"):
        if os.path.islink(directory):
            return None
        try:
            actual, canonical = names(directory)
        except (FileNotFoundError, NotADirectoryError):
            return None
        spelled = os.path.join(directory, component)
        if component in actual:
            directory = spelled
            continue
        matches = canonical.get(normalize("NFC", component), ())
        if len(matches) != 1:
            return None
        actual_path = os.path.join(directory, matches[0])
        entry = identity(spelled)
        if entry is None or identity(actual_path) != entry:
            return None
        directory = actual_path
    return directory
'''


def _case_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _with_native_case_entries(environment: Any, body: str, fallback: str) -> str:
    delegate = getattr(environment, "_delegate", environment)
    python = "python3"
    if getattr(delegate, "local_filesystem", False):
        python = sys.executable
    elif isinstance(delegate, VMEnvironment):
        python = delegate.connection.python
    command = shlex.join((python, "-I", "-S", "-c", _CANONICAL_CASE_ENTRIES + body))
    return f'if command -v {shlex.quote(python)} >/dev/null 2>&1; then {command} "$@"; else\n{fallback}\nfi'


def _case_workspace_hint(workspace: str, git: str) -> str:
    configured = f"({git} config --bool --get core.ignorecase || test $? = 1)"
    directory = posixpath.normpath(workspace)
    while directory and directory != "/":
        parent, name = posixpath.split(directory)
        for index, character in enumerate(name):
            if character.isascii() and character.isalpha():
                other = name[:index] + character.swapcase() + name[index + 1:]
                alternate = shlex.quote(posixpath.join(parent, other))
                # Git configuration can travel with a repository to a different filesystem.
                return f"if [ {shlex.quote(directory)} -ef {alternate} ]; then printf true; else {configured}; fi"
        directory = parent
    return configured


async def _case_aliases(
    environment: Any, workspace: str, pairs: Sequence[tuple[str, str]], *, repository: bool = True,
) -> tuple[tuple[str, str], ...]:
    if not pairs:
        return ()
    paths = shlex.join(path for pair in pairs for path in pair)
    inspect = (
        _EXACT_ENTRIES + 'while [ "$#" -gt 0 ]; do old=$1; new=$2; shift 2; '
        'if exact_path "$old" || ! exact_path "$new"; then continue; fi; '
        'from=$(identity "$old") && to=$(identity "$new") || continue; '
        '''if [ "$from" = "$to" ]; then printf '%s\\0%s\\0' "$old" "$new"; fi; done'''
    )
    if not paths.isascii():
        # Git can precompose paths even when the directory stores decomposed names.
        inspect = _with_native_case_entries(environment, r'''
items = iter(sys.argv[1:])
for old, new in zip(items, items):
    if exact_path(old) is None and exact_path(new) is not None:
        original = identity(old)
        if original is not None and original == identity(new):
            sys.stdout.buffer.write(os.fsencode(old) + b"\0" + os.fsencode(new) + b"\0")
''', inspect)
    script = f"cd -- {shlex.quote(workspace)} || exit\nset -- {paths}\n{inspect}"
    async with _adoption_command(environment, workspace, script, repository=repository) as command:
        listing = _complete(await environment.exec_cmd(command, timeout=120), "candidate case aliases")
    names = listing.removesuffix("\0").split("\0") if listing else ()
    return tuple(zip(names[::2], names[1::2]))


async def _overlapping_worktree_names(
    environment: Any, workspace: str, pairs: Sequence[tuple[str, str]], *, repository: bool,
) -> bool:
    if not pairs:
        return False
    paths = shlex.join(path for pair in pairs for path in pair)
    # Only ambiguous missing names need a disposable lookup in the destination
    # directory's filesystem. Git's ignorecase setting need not match it.
    inspect = _EXACT_ENTRIES + r'''
same_destination() (
    left=$1; right=$2; prefix=
    while :; do
        [ "$left" != "$right" ] || exit 0
        first=${left%%/*}; second=${right%%/*}
        a="$prefix$first"; b="$prefix$second"; parent=${prefix:-./}
        first_id=$(identity "$a") || first_id=
        second_id=$(identity "$b") || second_id=
        if [ -z "$first_id" ] && [ -z "$second_id" ]; then
            probe=$(mktemp -d "${parent}.candidate-lookup-XXXXXXXX") || exit 2
            trap 'rm -rf -- "$probe"' EXIT
            trap 'exit 2' HUP INT TERM
            entry="$probe/$left"
            mkdir -p -- "${entry%/*}" && : > "$entry" || exit 2
            status=1
            if [ "$entry" -ef "$probe/$right" ]; then status=0; fi
            rm -rf -- "$probe" || exit 2
            trap - EXIT
            exit "$status"
        fi
        [ -n "$first_id" ] && [ "$first_id" = "$second_id" ] || exit 1
        if [ "$first" != "$second" ] &&
           (cd -- "$parent" && exact_path "$first" && exact_path "$second"); then
            exit 1
        fi
        case "$left" in
            */*) [ -d "$a" ] && [ ! -L "$a" ] || exit 1
                 prefix="$a/"; left=${left#*/}; right=${right#*/} ;;
            *) exit 0 ;;
        esac
    done
)
while [ "$#" -gt 0 ]; do
    status=0
    same_destination "$1" "$2" || status=$?
    case "$status" in
        0) printf 'overlap'; exit 0 ;;
        1) shift 2 ;;
        *) exit 2 ;;
    esac
done
'''
    script = f"cd -- {shlex.quote(workspace)} || exit\nset -- {paths}\n{inspect}"
    async with _adoption_command(environment, workspace, script, repository=repository) as command:
        result = await await_owned_operation(environment.exec_cmd(command, timeout=120), propagate_cancellation=True)
        return bool(_complete(result, "candidate preserved path inspection").strip())


def _case_rename_pairs(old_names: Iterable[str], new_names: Iterable[str]) -> tuple[tuple[str, str], ...]:
    tracked: dict[str, list[str]] = defaultdict(list)
    for path in old_names:
        tracked[_case_key(path)].append(path)
    return tuple(
        (old, new) for new in new_names for old in tracked.get(_case_key(new), ()) if old != new
    )


async def _untracked_case_names(environment: Any, workspace: str, git: str, *, repository: bool) -> str:
    command = f"{git} -c core.ignorecase=false ls-files --others -z"
    operation = "candidate untracked case names"
    result = await environment.exec_cmd(command, timeout=900)
    if (
        getattr(result, "returncode", -1) != 0
        or getattr(result, "stderr_truncated", False)
        or not getattr(result, "stdout_truncated", False)
    ):
        return _complete(result, operation)

    # Ignored entries can be case-only renames, so retain the entire NUL-delimited listing.
    async with _patch_temporary(
        environment, workspace, "", prefix=".candidate-case-untracked-", repository=repository,
    ) as path:
        quoted = shlex.quote(path)
        _complete(await environment.exec_cmd(f"{command} > {quoted}", timeout=900), operation)
        length = int(_complete(await environment.exec_cmd(f"wc -c < {quoted}", timeout=900), operation))
        # Hex pages preserve split UTF-8 names. Account for od's indentation and byte spacing.
        block_size = PROCESS_OUTPUT_CAPTURE_BYTES // 8
        listing = bytearray()
        for offset in range(0, length, block_size):
            result = await environment.exec_cmd(
                f"od -A n -t x1 -v -j {offset} -N {block_size} < {quoted}", timeout=900,
            )
            listing.extend(bytes.fromhex(_complete(result, operation)))
        return listing.decode("utf-8", errors="replace")


async def _find_case_renames(
    environment: Any, workspace: str, git: str, *,
    base_revision: str | None = None, worktree_git: str | None = None, repository: bool = True,
) -> tuple[tuple[str, str], ...]:
    untracked = await _untracked_case_names(environment, workspace, git, repository=repository)
    staged = ""
    if base_revision is not None:
        staged = _complete(await environment.exec_cmd(
            f"{worktree_git or git} diff --cached --no-renames --no-ext-diff --no-textconv "
            f"--name-only --diff-filter=A -z "
            f"{shlex.quote(base_revision)} --", timeout=900,
        ), "candidate staged case names")
    if not untracked and not staged:
        return ()
    listing = _complete(await environment.exec_cmd(
        f"{git} ls-files --cached -z", timeout=900,
    ), "candidate tracked case names")
    others = tuple(filter(None, untracked.split("\0")))
    staged_paths = tuple(filter(None, staged.split("\0")))
    tracked = tuple(dict.fromkeys((*filter(None, listing.split("\0")), *staged_paths)))
    staged_names = {_case_key(path) for path in staged_paths}
    # An overlay can contain the stale and exact names together.
    targets = (*others, *(name for name in tracked if _case_key(name) in staged_names))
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
    aliases = await _find_case_renames(environment, workspace, git, base_revision="HEAD")
    await _stage_case_renames(environment, workspace, git, aliases)


async def _seed_case_rename_index(
    environment: Any, workspace: str, git: str, base_revision: str, *, worktree_git: str,
) -> tuple[tuple[str, str], ...]:
    ignore_case = _complete(await environment.exec_cmd(
        f"{git} read-tree {shlex.quote(base_revision)} && {_case_workspace_hint(workspace, git)}",
        timeout=900,
    ), "candidate index initialization").strip()
    if ignore_case != "true":
        return ()
    return await _find_case_renames(
        environment, workspace, git, base_revision=base_revision, worktree_git=worktree_git,
    )
