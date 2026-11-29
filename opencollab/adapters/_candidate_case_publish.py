"""Prepare worktree patches whose paths differ only in spelling."""

from __future__ import annotations

import posixpath
import shlex
import sys
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from opencollab.adapters._candidate_adoption import _CHECK_PARENTS, _adoption_command
from opencollab.adapters._candidate_casepaths import _EXACT_ENTRIES, _case_aliases
from opencollab.adapters._env_vm import VMEnvironment
from opencollab.adapters._git_patch_bytes import _complete, _patch_temporary
from opencollab.adapters.git_patch import _RAW_ATTRIBUTES, _git_command_and_config_guard
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note


def _ancestors(path: str) -> Iterator[str]:
    while path:
        yield path
        path = posixpath.dirname(path)


async def _case_targets(
    environment: Any, workspace: str, paths: Sequence[str], *, repository: bool = True,
) -> dict[str, str]:
    by_spelling: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        for name in _ancestors(path):
            by_spelling[name.casefold()].add(name)
    pairs = [(new, old) for names in by_spelling.values() for new in names for old in names if old != new]
    return dict(await _case_aliases(environment, workspace, pairs, repository=repository))


def _current_spelling(path: str, aliases: dict[str, str]) -> str:
    for prefix in _ancestors(path):
        if prefix in aliases:
            return aliases[prefix] + path[len(prefix):]
    return path


async def _case_identity(environment: Any, workspace: str, path: str) -> str:
    source = shlex.quote(path)
    script = f"cd -- {shlex.quote(workspace)} || exit\n" + _EXACT_ENTRIES + f"exact_path {source} && identity {source}"
    return _complete(await environment.exec_cmd(script, timeout=120), f"candidate spelling identity for {path}").strip()


async def _case_move(
    environment: Any, workspace: str, source: str, destination: str, identity: str, *, restoring: bool = False,
) -> None:
    already_restored = (
        'if exact_path "$target" && ! exact_path "$source"; then exit 0; fi\n' if restoring else ""
    )
    delegate = getattr(environment, "_delegate", environment)
    python = "python3"
    if getattr(delegate, "local_filesystem", False):
        python = sys.executable
    elif isinstance(delegate, VMEnvironment):
        python = delegate.connection.python
    rename = shlex.join((python, "-I", "-S", "-c", "import os, sys; os.rename(sys.argv[1], sys.argv[2])"))
    # GNU mv can reject two spellings of one entry before calling rename.
    move = (
        f"if command -v {shlex.quote(python)} >/dev/null 2>&1; then "
        f'{rename} "$source" "$target"; else mv -f -- "$source" "$target"; fi'
    )
    # Validate both names as aliases before using mv's replacement semantics.
    script = (
        f"cd -- {shlex.quote(workspace)} || exit\n" + _EXACT_ENTRIES
        + f"source={shlex.quote(source)}; target={shlex.quote(destination)}\n"
        + already_restored + f"entry={shlex.quote(identity)}\n"
        + 'exact_path "$source" && ! exact_path "$target" && '
        '[ "$entry" = "$(identity "$source")" ] && [ "$entry" = "$(identity "$target")" ] && '
        f'{move} && exact_path "$target" && ! exact_path "$source"'
    )
    _complete(await environment.exec_cmd(script, timeout=120), f"candidate spelling change for {source}")


async def _normalize_case_index(
    environment: Any, workspace: str, indexed: Callable[[str], str],
    current: dict[str, str], aliases: dict[str, str], *, repository: bool = True,
) -> tuple[tuple[str, str], ...]:
    renamed = {path: old for path, old in current.items() if path != old}
    inspected = sorted(set(renamed) | set(renamed.values()))
    entries: dict[str, str] = {}
    for start in range(0, len(inspected), 128):
        batch = shlex.join(inspected[start:start + 128])
        output = _complete(await environment.exec_cmd(
            indexed(f"--literal-pathspecs ls-files --stage -z -- {batch}"), timeout=120,
        ), "candidate case postimage")
        for line in filter(None, output.split("\0")):
            metadata, _, path = line.partition("\t")
            entries[path] = metadata
    destinations = {path: renamed[path] for path in entries.keys() & renamed.keys()}
    if len(set(destinations.values())) != len(destinations) or entries.keys() & destinations.values():
        raise RuntimeError("candidate patch uses multiple spellings for the same worktree path")

    moves = set()
    if destinations:
        originals = "".join(f"{path}\0" for path in sorted(destinations))
        index_entries = []
        for path, old in sorted(destinations.items()):
            mode, blob, _stage = entries[path].split()
            index_entries.append(f"{mode} {blob}\t{old}\0")
            for name in _ancestors(path):
                present_name = aliases.get(name)
                if present_name and posixpath.basename(present_name) != posixpath.basename(name):
                    target = posixpath.join(posixpath.dirname(present_name), posixpath.basename(name))
                    moves.add((present_name, target))
        async with _patch_temporary(
            environment, workspace, originals, prefix=".candidate-case-remove-", repository=repository,
        ) as remove, _patch_temporary(
            environment, workspace, "".join(index_entries), prefix=".candidate-case-index-",
            repository=repository,
        ) as replace:
            _complete(await environment.exec_cmd(
                indexed(f"update-index --force-remove -z --stdin < {shlex.quote(remove)}") + " && "
                + indexed(f"update-index -z --index-info < {shlex.quote(replace)}"), timeout=900,
            ), "candidate case index spelling")
    # Rename the leaves before their parent directories.
    return tuple(sorted(moves, key=lambda change: (-change[0].count("/"), change[0])))


@asynccontextmanager
async def _normalized_case_patch(
    environment: Any, workspace: str, command: str, patch_file: str, paths: Sequence[str],
    aliases: dict[str, str], *, has_private_index: bool, repository: bool = True,
) -> AsyncIterator[tuple[str | None, tuple[str, ...], tuple[tuple[str, str], ...]]]:
    current = {path: _current_spelling(path, aliases) for path in paths}
    worktree_paths = tuple(sorted(set(current.values())))
    async with _patch_temporary(
        environment, workspace, "", prefix=".candidate-case-publication-", cleanup_best_effort=True,
        repository=repository,
    ) as marker:
        directory = shlex.quote(marker + ".files")

        def temporary(name: str) -> str:
            return f"{directory}/{name}"

        initialize = f"mkdir -m 700 -- {directory}"
        if not repository and not has_private_index:
            git, _guard = _git_command_and_config_guard()
            git_dir = temporary("git")
            attributes = shlex.quote(f"* {_RAW_ATTRIBUTES}")
            initialize += (
                f" && {git} init --bare --quiet --template= {git_dir} && "
                f"mkdir -p -- {git_dir}/info && printf '%s\\n' {attributes} > {git_dir}/info/attributes"
            )
            command = (
                f"{git} -C {shlex.quote(workspace)} --git-dir={git_dir} --work-tree={shlex.quote(workspace)} "
                "-c core.bare=false -c core.autocrlf=false"
            )

        def indexed(arguments: str) -> str:
            if has_private_index:
                return f"{command} {arguments}"
            return f"(export GIT_INDEX_FILE={temporary('index')}; {command} {arguments})"

        failure: BaseException | None = None
        try:
            present = temporary("present")
            collect = (
                f"{initialize} && cd -- {shlex.quote(workspace)} || exit\n"
                f"workspace={shlex.quote(workspace)}\nconflict() {{ return 1; }}\n" + _CHECK_PARENTS
                + f"for path in {shlex.join(worktree_paths)}; do "
                'if check_parents "$workspace/$path" && { [ -f "$path" ] || [ -L "$path" ]; }; then '
                '''printf '%s\\0' "$path" || exit; fi; done'''
                + f" > {present} && {indexed('read-tree --empty')} && "
                f"if [ -s {present} ]; then "
                + indexed(f"--literal-pathspecs add --force --pathspec-from-file={present} --pathspec-file-nul")
                + f"; fi && {indexed('write-tree')}"
            )
            async with _adoption_command(environment, workspace, collect, repository=repository) as script:
                before = _complete(await environment.exec_cmd(script, timeout=900), "candidate case preimage").strip()
            _complete(await environment.exec_cmd(
                indexed(f"apply --cached --binary --whitespace=nowarn -- {shlex.quote(patch_file)}"), timeout=120,
            ), "candidate case patch preparation")

            moves = await _normalize_case_index(
                environment, workspace, indexed, current, aliases, repository=repository,
            )

            normalized = marker + ".files/apply.patch"
            _complete(await environment.exec_cmd(
                indexed(
                    "-c core.quotePath=true --no-pager diff --cached --binary --full-index --no-renames "
                    "--no-ext-diff --no-textconv --no-color --src-prefix=a/ --dst-prefix=b/ "
                    f"{shlex.quote(before)} > {shlex.quote(normalized)}"
                ), timeout=900,
            ), "candidate worktree patch preparation")
            result = await environment.exec_cmd(f"test -s {shlex.quote(normalized)}", timeout=30)
            _complete(result, "candidate worktree patch inspection", allowed=(0, 1))
            yield normalized if result.returncode == 0 else None, worktree_paths, moves
        except BaseException as error:
            failure = error
            raise
        finally:
            try:
                _complete(await await_owned_operation(
                    environment.exec_cmd(f"rm -rf -- {directory}", timeout=120),
                    propagate_cancellation=True,
                ), "candidate case publication cleanup")
            except Exception as cleanup:
                if failure is None:
                    raise
                add_exception_note(failure, f"candidate case publication cleanup failed: {cleanup}")
