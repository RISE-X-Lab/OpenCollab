"""Build fail-closed Git patch extraction commands."""

from __future__ import annotations

import shlex
from collections.abc import Sequence

_RAW_ATTRIBUTES = "-text -eol -filter -ident -working-tree-encoding"


def _git_command_and_config_guard(*, allow_core_worktree: bool = False) -> tuple[str, str]:
    """Share existing repository configuration restrictions with Git tools."""
    git_env = (
        "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
        "GIT_EXTERNAL_DIFF= GIT_NO_REPLACE_OBJECTS=1"
    )
    # Settings a repository can carry that would change what this diff reports,
    # pinned on the command line where they outrank any repository-local value.
    # Refusing them instead would be equally safe but far less usable: a harness
    # that rebuilds the repository under test may set exactly these to *disable*
    # attribute and monitor influence on its own snapshot, and a guard that reads
    # the key name alone cannot tell that apart from an attempt to bend the
    # evidence. Anything an override cannot make harmless is still refused below.
    neutralized_config = (
        " -c core.attributesFile=/dev/null"
        " -c diff.ignoreSubmodules=none"
    )
    git_command = (
        f'{git_env} git -c safe.directory="$PWD" -c core.filemode=true'
        f"{neutralized_config}"
    )
    worktree_setting = "" if allow_core_worktree else "|worktree"
    unsafe_config_guard = (
        "config_scopes=--local; "
        f'if [ "$({git_command} config --local --includes --type=bool '
        '--get extensions.worktreeConfig 2>/dev/null)" = true ]; then '
        'config_scopes="$config_scopes --worktree"; fi; '
        "for config_scope in $config_scopes; do "
        f"unsafe_config=$({git_command} config \"$config_scope\" --includes --name-only --get-regexp "
        "'^(diff\\..*\\.(command|textconv)|filter\\..*|"
        f"core\\.(excludesfile{worktree_setting}))$' "
        "2>/dev/null); "
        'config_rc=$?; if [ "$config_rc" -eq 0 ]; then '
        "echo \"unsafe repository Git configuration: $unsafe_config\" >&2; exit 125; "
        'elif [ "$config_rc" -ne 1 ]; then exit "$config_rc"; fi; '
        "for boolean_key in core.fsmonitor core.sparsecheckout core.sparsecheckoutcone; do "
        f'config_value=$({git_command} config "$config_scope" --includes --type=bool '
        '--get "$boolean_key" 2>/dev/null); config_rc=$?; '
        'if [ "$config_rc" -eq 0 ] && [ "$config_value" = false ]; then :; '
        'elif [ "$config_rc" -ne 1 ]; then '
        'echo "unsafe repository Git configuration: $boolean_key" >&2; exit 125; fi; '
        "done; "
        "done; "
        f'info_attributes=$({git_command} rev-parse --git-path info/attributes) || exit 125; '
        'if [ -L "$info_attributes" ] || { [ -e "$info_attributes" ] && [ ! -f "$info_attributes" ]; }; then '
        "echo 'repository-local info/attributes is not a regular file' >&2; exit 125; fi; "
        # A repository may turn attributes *off*; it may not turn any on. Every
        # form that assigns a value or sets an attribute can change what the
        # diff shows -- a clean/smudge filter, an external diff driver, an
        # encoding conversion -- and so can ``-diff``, whose "off" means "report
        # this path as binary" and hides content rather than revealing it.
        # Unsetting anything else only makes the diff a more faithful reading of
        # the bytes on disk, which is what a harness hardening its own snapshot
        # is doing when it writes such a file.
        'if [ -s "$info_attributes" ]; then '
        "if ! awk '{ sub(/#.*/, \"\") } NF == 0 { next } "
        '/^[[:space:]]*\\[/ { bad = 1 } '
        '{ for (i = 2; i <= NF; i++) '
        'if ($i == \"-diff\" || $i !~ /^[-!][A-Za-z0-9_.-]+$/) bad = 1 } '
        "END { exit bad ? 1 : 0 }' \"$info_attributes\"; then "
        "echo 'repository-local info/attributes can alter patch evidence' >&2; exit 125; fi; fi; "
    )
    return git_command, unsafe_config_guard

def _submodule_status_command(
    git_command: str, *,
    reject_ignored_untracked: bool = True,
    exclude_untracked_paths: Sequence[str] = (),
    exclude_paths: Sequence[str] = (),
) -> str:
    """Inspect initialized modules with repository-relative exclusions."""
    ignored = " --ignored=matching" if reject_ignored_untracked else ""
    module_status = f"git status --porcelain=v1 --untracked-files=normal{ignored} --ignore-submodules=none"
    if exclude_untracked_paths or exclude_paths:
        module_status = "set -- .; "
        for paths, tracked in ((exclude_paths, True), (exclude_untracked_paths, False)):
            for path in paths:
                module_status += (
                    f"excluded={shlex.quote(path)}; "
                    'if [ "$excluded" = . ]; then excluded="$displaypath"; fi; '
                    'case "$displaypath" in "$excluded"|"$excluded"/*) '
                    'set -- "$@" ":(exclude,literal).";; '
                    '*) case "$excluded" in "$displaypath"/*) '
                    'set -- "$@" ":(exclude,literal)${excluded#"$displaypath"/}";; esac;; esac; '
                )
            if tracked:
                # Owned output only excludes untracked files.
                module_status += (
                    "git --no-optional-locks status --porcelain=v1 --untracked-files=no "
                    '--ignore-submodules=dirty -- "$@" || exit $?; '
                )
        module_status += (
            "git --no-optional-locks status --porcelain=v1 --untracked-files=all"
            f'{ignored} --ignore-submodules=dirty -- "$@"'
        )
    return f"{git_command} submodule foreach --quiet --recursive {shlex.quote(module_status)}"

def _submodule_patch_guard(
    git_command: str,
    base_revision: str,
    *,
    indexed_git_command: str | None = None,
    reject_ignored_untracked: bool = True,
    exclude_untracked_paths: Sequence[str] = (),
    exclude_paths: Sequence[str] = (),
) -> str:
    """Reject module edits that an ordinary parent patch cannot deliver."""
    indexed_git = indexed_git_command or git_command
    ignore_submodules = "dirty" if exclude_untracked_paths or exclude_paths else "none"
    raw_options = f"--raw --no-renames --no-abbrev --no-color --ignore-submodules={ignore_submodules}"
    pathspec = "--"
    if exclude_paths:
        pathspec += " . " + " ".join(shlex.quote(f":(exclude,literal){path}") for path in exclude_paths)
    inspections = [
        f"{indexed_git} -c core.quotePath=true diff-index --cached {raw_options} "
        f"{shlex.quote(base_revision)} {pathspec}",
        f"{indexed_git} -c core.quotePath=true diff-files {raw_options} {pathspec}",
    ]
    if indexed_git_command is not None:
        # A module replaced by a directory may disappear from a temporary
        # index. Its removal is still visible in the workspace's real index.
        inspections.append(
            f"{git_command} -c core.quotePath=true diff-index --cached {raw_options} "
            f"{shlex.quote(base_revision)} {pathspec}"
        )
    module_status = _submodule_status_command(
        git_command, reject_ignored_untracked=reject_ignored_untracked,
        exclude_untracked_paths=exclude_untracked_paths, exclude_paths=exclude_paths,
    )
    return (
        f"submodule_versions=$({' && '.join(inspections)}) || exit 125; "
        # Raw records have metadata before a tab. Git quotes control characters
        # in paths, so a filename cannot introduce another metadata line.
        'if printf \'%s\\n\' "$submodule_versions" | '
        "awk '$1 == \":160000\" || $2 == \"160000\" { changed = 1 } "
        "END { exit changed ? 0 : 1 }'; then "
        "echo 'submodule changes cannot be delivered as a repository patch' >&2; exit 125; "
        'else submodule_rc=$?; [ "$submodule_rc" -eq 1 ] || exit 125; fi; '
        # Query every initialized module explicitly, including nested modules
        # whose parent has configured submodule.<name>.ignore=all.
        f"submodule_contents=$({module_status}) || exit 125; "
        'if [ -n "$submodule_contents" ]; then '
        "echo 'submodule changes cannot be delivered as a repository patch' >&2; exit 125; fi; "
    )

def guarded_staged_diff_command(
    *,
    base_revision: str = "HEAD",
    exclude_paths: Sequence[str] = (),
    exclude_untracked_paths: Sequence[str] = (),
    reject_ignored_untracked: bool = True,
    case_rename_files: tuple[str, str] | None = None,
) -> str:
    """Stage through a temporary index without repository-local diff hooks.

    Repository-local configuration is kept out of the evidence three ways, and
    which one applies is per setting.

    ``core.attributesFile`` and ``diff.ignoreSubmodules`` are pinned by an
    explicit ``-c``, which outranks any repository-local value, so a repository
    that marks a file undiffable or hides a gitlink change cannot do either
    here. ``core.fsmonitor``, ``core.sparsecheckout``, and
    ``core.sparsecheckoutcone`` accept Git boolean false values or an absent
    setting. Enabled or malformed values are refused. Redirected working trees,
    excludes files, clean/smudge filters, and external diff drivers reachable
    through tracked ``.gitattributes`` are refused outright.

    A refusal exits 125 rather than reporting a patch this command cannot vouch
    for.

    A source snapshot can leave ignored untracked assets in the source's
    retained directory. Final candidate delivery keeps the default refusal
    because its temporary workspace will be removed after delivery.
    """
    if not isinstance(base_revision, str) or not base_revision.strip() or "\0" in base_revision:
        raise ValueError("patch base revision is invalid")

    git_command, unsafe_config_guard = _git_command_and_config_guard()
    git_index_command = f'GIT_INDEX_FILE="$idx" {git_command}'
    case_renames = (
        _stage_case_rename_command(git_index_command, case_rename_files) + " && " if case_rename_files else ""
    )
    untracked_pathspec = ""
    if exclude_untracked_paths:
        untracked_pathspec = " -- . " + " ".join(
            shlex.quote(f":(exclude,literal){path}") for path in exclude_untracked_paths
        )
    resets = ""
    for path in exclude_paths:
        if str(path).strip():
            resets += (
                f'{git_index_command} --literal-pathspecs reset -q '
                f"{shlex.quote(base_revision)} -- {shlex.quote(str(path))} && "
            )
    stage_untracked = (
        f'{git_index_command} ls-files --others --exclude-per-directory=.gitignore '
        f'-z{untracked_pathspec} > "$untracked" && '
        'if [ -s "$untracked" ]; then '
        f'{git_index_command} add -f --pathspec-from-file="$untracked" '
        '--pathspec-file-nul; fi && '
    )
    ignored_guard = (
        f'{git_index_command} ls-files --others --ignored '
        f'--exclude-per-directory=.gitignore -z{untracked_pathspec} > "$ignored" && '
        'if [ -s "$ignored" ]; then '
        "echo 'ignored untracked files cannot be included in patch evidence' >&2; "
        "exit 125; fi; "
    )
    if not reject_ignored_untracked:
        ignored_guard = ""
    reserved_guard = (
        f'if {git_index_command} diff --no-ext-diff --no-textconv --cached --quiet '
        f"{shlex.quote(base_revision)} -- "
        "':(glob,top).opencollab-retired-*' "
        "':(glob,top)**/.opencollab-retired-*' "
        "':(glob,top).opencollab-retired-*/**' "
        "':(glob,top)**/.opencollab-retired-*/**'; then :; "
        "else reserved_rc=$?; "
        'if [ "$reserved_rc" -eq 1 ]; then '
        "echo 'unregistered or modified .opencollab-retired-* path in candidate patch' >&2; exit 125; "
        'else exit "$reserved_rc"; fi; fi; '
    )
    submodule_guard = _submodule_patch_guard(
        git_command, base_revision, indexed_git_command=git_index_command,
        reject_ignored_untracked=reject_ignored_untracked,
        exclude_untracked_paths=exclude_untracked_paths,
    )
    # Overlay staged additions without carrying source-index skip hints.
    return (
        'idx=$(mktemp) || exit 125; '
        'untracked=$(mktemp) || { rm -f -- "$idx"; exit 125; }; '
        'ignored=$(mktemp) || { rm -f -- "$idx" "$untracked"; exit 125; }; '
        'tracked=$(mktemp) || { rm -f -- "$idx" "$untracked" "$ignored"; exit 125; }; '
        'trap \'rm -f -- "$idx" "$untracked" "$ignored" "$tracked"\' EXIT; '
        f"{unsafe_config_guard}"
        f"{git_index_command} read-tree {shlex.quote(base_revision)} && "
        f'{git_command} ls-files --stage -z > "$tracked" && '
        f'{git_index_command} update-index -z --index-info < "$tracked" && '
        f"{case_renames}"
        f'{git_index_command} add -u && '
        f"{ignored_guard}"
        f"{stage_untracked}"
        f"{submodule_guard}"
        f"{resets}"
        f"{reserved_guard}"
        f'{git_index_command} diff --no-ext-diff --no-textconv --cached --binary --full-index '
        '--no-color --unified=3 --src-prefix=a/ --dst-prefix=b/ '
        f"{shlex.quote(base_revision)}"
    )


def _stage_case_rename_command(git: str, path_lists: tuple[str, str]) -> str:
    removed, added = map(shlex.quote, path_lists)
    return (
        f"{git} update-index --force-remove -z --stdin < {removed} && "
        f"{git} --literal-pathspecs add --force --pathspec-from-file={added} --pathspec-file-nul"
    )


__all__ = ["guarded_staged_diff_command"]
