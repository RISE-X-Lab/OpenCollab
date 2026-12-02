from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import mkdtemp

_LOCATION_CONDITIONS = {"gitdir", "gitdir/i", "worktree", "worktree/i"}
_GIT_LOCATION_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _evaluation_git_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in _GIT_LOCATION_ENV:
        env.pop(key, None)
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return env


def _evaluation_git_refresh(gitdir: str, worktree: str, devnull: str) -> tuple[str, ...]:
    return (
        "git", "--git-dir", gitdir, "--work-tree", worktree,
        "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={devnull}",
        "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all", "--no-renames",
        "--", ":(attr:!filter)**", ":(attr:-filter)**",
    )


def _quote(value: str) -> str:
    for literal, escaped in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\t", "\\t"), ("\b", "\\b")):
        value = value.replace(literal, escaped)
    return f'"{value}"'


def _entry(key: str, value: str | None) -> str:
    section, _, rest = key.partition(".")
    subsection, separator, name = rest.rpartition(".")
    if separator:
        section += f" {_quote(subsection)}"
    assignment = "" if value is None else f" = {_quote(value)}"
    return f"[{section}]\n\t{name}{assignment}\n"


def _include_key(key: str) -> bool:
    return key == "include.path" or (key.startswith("includeif.") and key.endswith(".path"))


def project_git_configurations(
    admins: list[tuple[Path, Path]], source_worktree: Path, worktree_value: str, *,
    include_destination: Callable[[Path], Path | None] | None = None,
    command: tuple[list[str], dict[str, str]] | None = None,
) -> list[Path]:
    staged_gitdir = admins[0][1]
    base, env = command if command is not None else (["git"], None)
    git = [*base, "-C", str(source_worktree), "config"]
    targets = {
        path: target / name
        for source, target in admins
        for name in ("config", "config.worktree")
        if (path := source / name).is_file() and (include_destination is None or not path.is_symlink())
    }
    roots = tuple(targets)
    visited: set[Path] = set()
    included_files: list[Path] = []
    scratch: Path | None = None
    matches: dict[str, bool] = {}

    def scratch_directory() -> Path:
        nonlocal scratch
        if scratch is None:
            scratch = Path(mkdtemp(prefix="config-projection-", dir=staged_gitdir))
        return scratch

    def source_matches(key: str, source: Path) -> bool:
        kind, _, pattern = key.removeprefix("includeif.").removesuffix(".path").partition(":")
        if pattern.startswith("./"):
            parent = "".join(f"\\{part}" if part in "\\*?[]" else part for part in str(source.parent))
            pattern = parent + "/" + pattern[2:]
        condition = f"includeif.{kind}:{pattern}.path"
        if condition not in matches:
            directory = scratch_directory()
            marker = directory / "matches.inc"
            marker.write_text("[projection]\n\tmatches\n", encoding="utf-8")
            probe = directory / "condition.config"
            probe.write_bytes(os.fsencode(_entry(condition, str(marker))))
            result = subprocess.run(
                [*git, "--file", probe, "--includes", "--get", "projection.matches"],
                env=env, capture_output=True,
            )
            if result.returncode not in (0, 1):
                result.check_returncode()
            matches[condition] = result.returncode == 0
        return matches[condition]

    def include_path(value: str, source: Path, target: Path) -> str:
        original = value
        if value.startswith(("~", "%(")):
            probe = scratch_directory() / "path.config"
            probe.write_bytes(os.fsencode(_entry("projection.path", value)))
            expanded = subprocess.run(
                [*git, "--file", probe, "--type=path", "--get", "projection.path"],
                env=env, capture_output=True,
            )
            if expanded.returncode:
                return value
            value = os.fsdecode(expanded.stdout.removesuffix(b"\n"))
        requested = source.parent / value
        try:
            included = requested.parent.resolve() / requested.name
        except (OSError, RuntimeError, ValueError):
            return str(requested) if include_destination is None else original
        if include_destination is None:
            return str(project(included))
        destination = include_destination(included)
        if destination is None:
            return original
        projected = project(included)
        return Path(os.path.relpath(destination if projected == included else projected, target.parent)).as_posix()

    def project(source: Path) -> Path:
        if source in visited or not source.is_file():
            return targets.get(source, source)
        visited.add(source)
        target = targets.get(source)
        result = subprocess.run(
            [*git, "--file", source, "--no-includes", "--null", "--list"], env=env, capture_output=True,
        )
        if result.returncode:
            if target is not None:
                result.check_returncode()
            return source
        entries = []
        for record in result.stdout.removesuffix(b"\x00").split(b"\x00"):
            if record:
                key, separator, value = os.fsdecode(record).partition("\n")
                entries.append((key, value if separator else None))
        if not any(key == "core.worktree" or _include_key(key) for key, _ in entries):
            return target or source
        if target is None:
            target = scratch_directory() / f"include-{len(targets)}.config"
            targets[source] = target
            included_files.append(target)
        rewritten = []
        for key, value in entries:
            if key == "core.worktree":
                value = worktree_value
            elif _include_key(key):
                condition = key.removeprefix("includeif.").partition(":")[0]
                if condition in _LOCATION_CONDITIONS:
                    if not source_matches(key, source):
                        continue
                    key = "include.path"
                if value:
                    value = include_path(value, source, target)
            rewritten.append(_entry(key, value))
        target.unlink(missing_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, source.stat().st_mode & 0o777)
        with os.fdopen(fd, "wb") as stream:
            stream.write(os.fsencode("".join(rewritten)))
        return target

    for source in roots:
        project(source)
    return included_files
