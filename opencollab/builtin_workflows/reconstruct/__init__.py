"""Reconstruct a hidden program with FromIO's active-exploration protocol.

Query ``initial_batch`` inputs, then request larger batches after candidates pass
the observed examples, increasing by ``batch_step`` per promotion. ``early_stop``
consecutive promotions end the task. The workflow validates proposed input counts,
uniqueness and oracle acceptance. The final example set scores archived candidates.

Optional controls add independent random inputs, structural coverage, memorization
and complexity checks, or numeric domain validation. ``ReconstructionTask`` binds
the oracle, candidate runner and tools. JSON arguments carry either a single-use
``register_task`` token or a ``module:callable`` factory plus ``task_args``.
See FromIO, arXiv 2605.15334, Section 4.6.
"""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
import os
import shutil
import stat
import subprocess
import tokenize
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp, mkstemp
from typing import Any, Awaitable, Callable, Sequence

from filelock import AsyncFileLock

from opencollab._git_config import _evaluation_git_environment, _evaluation_git_refresh, project_git_configurations
from opencollab._path_spelling import _directory_entry, _path_alias_key
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.tool_execution import _TOOL_ERROR_PREFIXES, _WRITE_TOOLS, _bash_likely_mutates
from opencollab.workflows import workflow

from ._coverage import describe
from ._coverage import missing as missing_categories
from ._verification import (
    COMPLEXITY_THRESHOLD,
    MEMORISED_INPUTS_THRESHOLD,
    complexity_penalty,
    in_domain,
    jsonable,
    memorised_inputs,
    outputs_match,
    stage_score,
    validate_evaluation_results,
)

# Defaults of the paper's run_active_dio_agent.py.
INITIAL_BATCH = 2
BATCH_STEP = 2
MAX_ITERATIONS = 50
PROMOTION_EARLY_STOP = 5
PROPOSE_MAX_ATTEMPTS = 3
EXAMPLES_SHOWN_TO_PROPOSER = 12
# How many batches the coverage gate may keep blocking on the same missing
# categories before it stops counting them (they may be unreachable).
COVERAGE_GATE_PATIENCE = 3
# A memorising candidate gets this many rewrite rounds on the same evidence
# before the next batch is granted anyway (more evidence may help).
MEMORISATION_PATIENCE = 2
# A high-complexity pass is granted its batch but not counted, this many times.
COMPLEXITY_PATIENCE = 3
# Below this many remaining budget tokens another coder round cannot do useful work.
MIN_TOKENS_FOR_ANOTHER_ROUND = 30_000
CANDIDATES_DIR = ".oc_candidates"
_OUTPUT_LOCK_ROOT = Path("/tmp") / f"opencollab-reconstruct-output-locks-{os.getuid()}"

INPUTS_SCHEMA = {
    "type": "object",
    "properties": {"inputs": {"type": "array", "items": {}}},
    "required": ["inputs"],
}

PROPOSE_PROMPT = """\
You are probing a hidden program to discover its rule from input/output
behaviour. You cannot see its code.

Input type: {input_type}. {constraints}

Known examples so far (latest {shown} shown):
{examples}

All inputs already used, which you must NOT repeat:
{used}

This round's exact budget: {n} NEW inputs.
{coverage_hint}
Rules:
- Propose exactly {n} inputs, each valid for the input type above.
- None may repeat a known input, and they must not repeat each other.
- Choose diverse, informative inputs that best separate competing hypotheses
  about the rule (edge cases, boundaries, structure-revealing cases).
- The hidden program's outputs for them will be returned to you. Once your
  candidate program passes all known examples you will get another, larger
  batch, so do not try to cover everything now.

Finish by calling structured_output with {{"inputs": [...]}}.
"""

CODER_PROMPT = """\
You are reverse-engineering a hidden program from input/output examples only.
You cannot see its code and you cannot run it.

Input type: {input_type}. {constraints}

Known examples (all {count}):
{examples}

{feedback}

Write or revise `{candidate}` in the workspace defining
`{function_name}(input_data)` so that it returns exactly what the hidden
program returns for ALL valid inputs, not only these examples. Use only the
Python standard library (no numpy or other third-party packages).

Prefer the simplest hypothesis consistent with all examples: constants, then
arithmetic, then conditionals, then loops. Never hard-code the examples.
Run `check_candidate` before finishing. If all current examples pass, the
runner will query {next_batch} more examples from the hidden program and give
you another turn.

Reply with one sentence stating the rule you implemented.
"""


@dataclass
class ReconstructionTask:
    """Everything the protocol needs to know about one hidden program.

    ``oracle`` returns the hidden program's output for an input (raise for an
    invalid input). ``evaluate`` runs a candidate file on inputs and returns
    one ``{"ok": True, "output": ...}`` or ``{"ok": False, "error": ...}``
    per input. The evaluator receives a temporary copy in a staged workspace
    with links to the candidate's sibling files and packages.
    Set ``stage_workspace=False`` when the evaluator prepares its own workspace.
    In that mode it receives a detached copy with the candidate filename and mode.
    Execute the copy in the agent's environment, never in the harness process.
    Set ``relocate_absolute_file_links=True`` when a native evaluator edits a
    staged file that the candidate reads through an absolute link.
    ``tools`` are handed to every coding session.
    ``random_inputs(k, exclude)`` draws fresh inputs from a source
    independent of the agent (the benchmark's generator); it is required
    when ``random_share`` is positive. ``on_example`` receives detached input
    and output values for every observed example and its source. ``kind``,
    ``lo``, ``hi`` and ``is_float`` describe the input for the coverage gate
    and the domain check (kinds: list, two_lists, int, pair, string, points).
    """

    input_type: str
    input_constraints: str
    function_name: str
    workspace: Path
    oracle: Callable[[Any], Any]
    evaluate: Callable[[Path, list[Any]], Awaitable[list[dict[str, Any]]]]
    tools: Sequence[Any] = ()
    random_inputs: Callable[[int, set[str]], list[Any]] | None = None
    outputs_match: Callable[[Any, Any], bool] = outputs_match
    on_example: Callable[[Any, Any, str], None] | None = None
    candidate_file: str = "candidate.py"
    kind: str = "other"
    lo: float | None = None
    hi: float | None = None
    is_float: bool = False
    stage_workspace: bool = True
    relocate_absolute_file_links: bool = False


_REGISTRY: dict[str, ReconstructionTask] = {}
_TOKEN_PREFIX = "reconstruct-task:"


def register_task(task: ReconstructionTask) -> str:
    """Register an in-process task and return a single-use ``args["task"]`` token.

    The registry carries live oracle, evaluator and tool objects while workflow
    arguments remain JSON-serializable.
    """
    if not isinstance(task, ReconstructionTask):
        raise TypeError("register_task expects a ReconstructionTask")
    token = _TOKEN_PREFIX + uuid.uuid4().hex
    _REGISTRY[token] = task
    return token


def resolve_task(args: dict[str, Any]) -> ReconstructionTask:
    """``args["task"]`` is a registered token, a ReconstructionTask, or a ``module:callable`` factory."""
    spec = args.get("task")
    if isinstance(spec, ReconstructionTask):
        return spec
    if isinstance(spec, str) and spec.startswith(_TOKEN_PREFIX):
        try:
            return _REGISTRY.pop(spec)
        except KeyError:
            raise ValueError(f"unknown or already consumed reconstruct task token {spec!r}") from None
    if isinstance(spec, str) and ":" in spec:
        module_name, _, attr = spec.partition(":")
        factory = getattr(importlib.import_module(module_name), attr)
        task = factory(**(args.get("task_args") or {}))
        if isinstance(task, ReconstructionTask):
            return task
        raise TypeError(f"{spec} returned {type(task).__name__}, expected ReconstructionTask")
    raise ValueError('reconstruct needs args["task"]: a register_task() token or a "module:callable" factory')


def _positive_int(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


def _share(args: dict[str, Any]) -> float:
    value = args.get("random_share", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= value <= 1.0:
        raise ValueError("random_share must be a number between 0 and 1")
    return float(value)


def _fmt(examples: list[tuple[Any, Any]]) -> str:
    return "\n".join(f"  {i!r} -> {o!r}" for i, o in examples) or "  (none)"


def _jsonable_ok(value: Any) -> bool:
    try:
        jsonable(value)
        return True
    except (TypeError, ValueError):
        return False


def _input_key(value: Any) -> str:
    try:
        return json.dumps(jsonable(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(value)


def _remove_candidate_file(path: Path, kind: str, error: BaseException | None = None) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as cleanup_error:
        if error is None:
            raise
        add_exception_note(error, f"candidate {kind} cleanup failed for {path.name} ({cleanup_error})")


def _remove_evaluation_directory(path: Path, error: BaseException | None) -> bool:
    try:
        try:
            shutil.rmtree(path)
        except PermissionError:
            # Evaluators can leave read-only directories in the private stage.
            # Directory descriptors keep permissions on linked dependencies intact.
            for _, _, _, descriptor in os.fwalk(path, follow_symlinks=False):
                info = os.fstat(descriptor)
                mode = stat.S_IMODE(info.st_mode)
                if info.st_uid == os.getuid() and mode & stat.S_IRWXU != stat.S_IRWXU:
                    os.fchmod(descriptor, mode | stat.S_IRWXU)
            shutil.rmtree(path)
    except OSError as cleanup_error:
        if error is None:
            raise
        add_exception_note(error, f"candidate evaluation directory cleanup failed for {path.name} ({cleanup_error})")
        return False
    return True


def _archive_candidate(program: Path, candidates_dir: Path, iteration: int) -> Path:
    stem = f"iter_{iteration:03d}"
    path = candidates_dir / f"{stem}.py"
    suffix = 2
    while True:
        try:
            destination = path.open("xb")
        except FileExistsError:
            path = candidates_dir / f"{stem}_{suffix}.py"
            suffix += 1
            continue
        try:
            with destination, program.open("rb") as source:
                shutil.copyfileobj(source, destination)
            shutil.copymode(program, path)
        except BaseException as error:
            _remove_candidate_file(path, "archive", error)
            raise
        return path


def _read_candidate_source(path: Path) -> str:
    try:
        with tokenize.open(path) as source:
            return source.read()
    except (LookupError, SyntaxError, UnicodeError):
        # The evaluator supplies decoding errors as candidate feedback.
        return ""


def _read_candidate_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _coding_write_call(function: dict[str, Any]) -> bool:
    name = function.get("name")
    if name in _WRITE_TOOLS:
        return True
    if name != "bash":
        return False
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        return True
    return isinstance(arguments, dict) and _bash_likely_mutates(arguments)


def _coder_handed_off_existing_candidate(session: Any, reply: Any) -> bool:
    state = getattr(session, "state", None)
    if getattr(getattr(state, "turn", None), "has_landed_write", False):
        return True
    if reply is None or getattr(getattr(state, "phase", None), "value", None) in {"stopped", "error"}:
        return False
    messages = getattr(session, "messages", ())
    write_calls = {
        call.get("id"): call["function"]["name"] for message in messages if message.get("role") == "assistant"
        for call in message.get("tool_calls") or ()
        if _coding_write_call(call.get("function", {}))
    }
    for message in reversed(messages):
        name = write_calls.get(message.get("tool_call_id"))
        content = message.get("content")
        if message.get("role") != "tool" or name is None or not isinstance(content, str):
            continue
        if content.startswith(_TOOL_ERROR_PREFIXES):
            return False
        first_line = content.partition("\n")[0]
        if name == "bash" and first_line.startswith("Exit code: "):
            return first_line == "Exit code: 0"
        return True
    return True


def _project_git_objects(source: Path, destination: Path) -> None:
    info = destination / "info"
    info.mkdir(parents=True)
    (destination / "pack").mkdir()
    (destination / ".source").symlink_to(source.resolve(), target_is_directory=True)
    alternates: list[bytes] = []
    if (source / "info" / "alternates").is_file():
        try:
            report = subprocess.check_output(
                ["git", "--no-optional-locks", "--git-dir", str(source.parent), "count-objects", "-v"],
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            report = b""
        prefix = b"alternate: "
        alternates = [line[len(prefix):] for line in report.split(b"\n") if line.startswith(prefix)]
    # Register the original dependencies before the source adds another nesting level.
    (info / "alternates").write_bytes(b"\n".join([*alternates, b".source", b""]))


def _project_worktree_info(source: Path, destination: Path) -> None:
    destination.mkdir()
    patterns = source / "sparse-checkout"
    if patterns.is_file():
        shutil.copy2(patterns, destination / patterns.name)
    for entry in source.iterdir():
        if entry.name in {"sparse-checkout", "sparse-checkout.lock"}:
            continue
        (destination / entry.name).symlink_to(
            os.path.relpath(entry, destination), target_is_directory=entry.is_dir(),
        )


def _project_git_entries(gitdir: Path, staged: Path, projected: Path, *, active_worktree: bool) -> None:
    private_files = {
        "config", "config.worktree", "index", "packed-refs", "shallow",
        "HEAD", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "REBASE_HEAD", "REVERT_HEAD",
        "CHERRY_PICK_HEAD", "BISECT_HEAD", "AUTO_MERGE",
    }
    private_directories = {"refs", "logs", "reftable"}
    for entry in gitdir.iterdir():
        target = projected / entry.name
        if entry.name == "commondir" or (entry.suffix == ".lock" and entry.stem in private_files):
            continue
        # A split index still needs its shared base after the source expires it.
        if entry.name in private_files or (
            entry.name.startswith("sharedindex.") and entry.suffix != ".lock" and entry.is_file()
        ):
            shutil.copy2(entry, target, follow_symlinks=entry.name != "HEAD")
        elif entry.name in private_directories and entry.is_dir():
            shutil.copytree(entry, target, ignore=shutil.ignore_patterns("*.lock"))
        elif active_worktree and entry.name == "info" and entry.is_dir():
            _project_worktree_info(entry, target)
        elif entry.name == "objects" and entry.is_dir():
            _project_git_objects(entry, target)
        elif entry.name == "gitdir":
            target.write_bytes(os.fsencode(staged.resolve() / ".git") + b"\n")
        else:
            target.symlink_to(
                os.path.relpath(entry, projected), target_is_directory=entry.is_dir(),
            )


def _project_worktree_gitdir(gitdir: Path, source: Path, staged: Path, projected: Path) -> None:
    projected.mkdir(parents=True, exist_ok=True)
    projected = projected.resolve()
    _project_git_entries(gitdir, staged, projected, active_worktree=True)
    admins = [(gitdir, projected)]
    common = gitdir / "commondir"
    if common.is_file():
        source_common = (gitdir / os.fsdecode(common.read_bytes().rstrip(b"\r\n"))).resolve()
        projected_common = Path(mkdtemp(dir=projected, prefix="common-"))
        _project_git_entries(source_common, staged, projected_common, active_worktree=False)
        (projected / common.name).write_bytes(os.fsencode(projected_common.name) + b"\n")
        admins.append((source_common, projected_common))
    project_git_configurations(admins, source, str(staged.resolve()))


def _stage_evaluation_git(source: Path, destination: Path, metadata: Path) -> Path | None:
    prefix = b"gitdir: "
    is_directory = source.is_dir()
    try:
        if is_directory:
            gitdir = source.resolve()
        else:
            if not source.is_file():
                return None
            contents = source.read_bytes()
            if not contents.startswith(prefix):
                return None
            pointer = os.fsdecode(contents[len(prefix):].rstrip(b"\r\n"))
            if not pointer:
                return None
            gitdir = (source.parent / pointer).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    head = gitdir / "HEAD"
    if not (head.is_file() or head.is_symlink()):
        return None
    staged = destination.parent
    if is_directory and not source.is_symlink():
        _project_worktree_gitdir(gitdir, source.parent, staged, destination)
        return destination
    metadata.mkdir(parents=True, exist_ok=True)
    projected = Path(mkdtemp(dir=metadata.resolve(), prefix="gitdir-"))
    _project_worktree_gitdir(gitdir, source.parent, staged, projected)
    relative = os.path.relpath(projected, start=staged.resolve())
    if is_directory:
        destination.symlink_to(relative, target_is_directory=True)
    else:
        destination.write_bytes(prefix + os.fsencode(relative) + b"\n")
    return projected


_EVALUATION_PREFIX = "_oc_evaluate_"
_EVALUATION_OWNER_SUFFIX = ".reconstruct-stage"
_EVALUATION_OWNER = b"OpenCollab Reconstruct evaluation\n"


def _evaluation_owner_path(directory: Path) -> Path:
    return directory.with_name(f".{directory.name}{_EVALUATION_OWNER_SUFFIX}")


def _is_evaluation_owner(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as owner:
            return owner.read(len(_EVALUATION_OWNER) + 1) == _EVALUATION_OWNER
    except OSError:
        return False


def _is_evaluation_artifact(path: Path) -> bool:
    name = path.name
    if name == "__pycache__":
        return True
    if name.startswith(_EVALUATION_PREFIX) and path.is_dir():
        return _is_evaluation_owner(_evaluation_owner_path(path))
    return (
        name.startswith(f".{_EVALUATION_PREFIX}")
        and path.suffix == _EVALUATION_OWNER_SUFFIX
        and _is_evaluation_owner(path)
    )


def _link_evaluation_file(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination)
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.EACCES, errno.EPERM, errno.EMLINK, errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        shutil.copy2(source, destination)


def _tracked_workspace_files(gitdir: Path, staged: Path, source: Path) -> set[str] | None:
    try:
        names = subprocess.check_output(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
             "--git-dir", str(gitdir), "--work-tree", str(staged), "ls-files", "--cached", "-z"],
            cwd=staged, env=_evaluation_git_environment(), stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {os.fspath(source / os.fsdecode(name)) for name in names.split(b"\x00") if name}


def _refresh_evaluation_index(worktree: Path, gitdir: Path) -> None:
    if not (gitdir / "index").is_file():
        return
    env = _evaluation_git_environment()
    env.update(GIT_OPTIONAL_LOCKS="1", GIT_ALLOW_PROTOCOL="")
    try:
        subprocess.run(
            _evaluation_git_refresh(str(gitdir), str(worktree), os.devnull),
            cwd=worktree, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        pass


def _relative_to_physical_workspace(path: Path, workspace: Path) -> Path | None:
    if path.is_relative_to(workspace):
        return path.relative_to(workspace)
    ancestor = Path(*path.parts[:len(workspace.parts)])
    if _path_alias_key(os.fspath(ancestor)) != _path_alias_key(os.fspath(workspace)):
        return None
    try:
        if ancestor.samefile(workspace):
            return path.relative_to(ancestor)
    except OSError:
        pass
    return None


def _source_entry_path(
    workspace: Path, relative: Path, source_entries: dict[Path, dict[str, Path]], spellings: dict[Path, Path],
) -> Path:
    parent = workspace
    for name in relative.parts:
        requested = parent / name
        parent = _directory_entry(requested, source_entries)
        if requested != parent:
            spellings[requested.relative_to(workspace)] = parent.relative_to(workspace)
    return parent.relative_to(workspace)


def _resolve_relative_path_in_workspace(
    path: Path, workspace: Path, source_entry: Callable[[Path], Path],
) -> Path | None:
    active: set[Path] = set()

    def resolve(parent: Path, parts: tuple[str, ...]) -> Path | None:
        for part in parts:
            if part == "..":
                if parent == workspace:
                    return None
                parent = parent.parent
                continue
            entry = source_entry(parent / part)
            if not entry.is_symlink():
                parent = entry
                continue
            pointer = entry.readlink()
            if pointer.is_absolute() or entry in active:
                return None
            active.add(entry)
            target = resolve(parent, pointer.parts)
            active.remove(entry)
            if target is None:
                return None
            parent = target
        return parent

    return resolve(workspace, path.relative_to(workspace).parts)


def _allocate_evaluation_directory(parent: Path) -> tuple[Path, Path]:
    while True:
        fd, filename = mkstemp(dir=parent, prefix=f".{_EVALUATION_PREFIX}", suffix=_EVALUATION_OWNER_SUFFIX)
        owner = Path(os.path.abspath(filename))
        directory = owner.with_name(owner.name[1:].removesuffix(_EVALUATION_OWNER_SUFFIX))
        try:
            # Publish ownership before the directory can appear in another evaluation.
            with os.fdopen(fd, "wb") as stream:
                stream.write(_EVALUATION_OWNER)
            directory.mkdir(mode=0o700)
        except FileExistsError:
            owner.unlink()
            continue
        except BaseException as error:
            _remove_candidate_file(owner, "evaluation registration", error)
            raise
        return directory, owner


def _evaluation_source_root(workspace: Path) -> tuple[Path, Path]:
    physical = workspace.resolve()
    if (physical / ".git").exists() or not any((parent / ".git").exists() for parent in physical.parents):
        return workspace, Path()
    try:
        top_level = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=workspace, env=_evaluation_git_environment(), stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return workspace, Path()
    root = Path(os.fsdecode(top_level.removesuffix(b"\n")))
    prefix = _relative_to_physical_workspace(physical, root)
    return (root, prefix) if prefix is not None else (workspace, Path())


@contextmanager
def _evaluation_directory(
    archive: Path, program: Path, workspace: Path, *, relocate_absolute_file_links: bool = False,
) -> Iterator[Path]:
    original = Path(os.path.abspath(program))
    workspace_source = Path(os.path.abspath(workspace))
    source = workspace_source
    if original.is_relative_to(source):
        candidate_relative = original.relative_to(source)
    else:
        source = original.parent
        candidate_relative = Path(original.name)
    locations = [workspace, archive.parent]
    if len(candidate_relative.parts) > 1:
        locations.insert(1, workspace / candidate_relative.parent)
    for parent in locations:
        try:
            directory, owner = _allocate_evaluation_directory(parent)
        except OSError as exc:
            if parent == archive.parent or exc.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}:
                raise
        else:
            break
    error = None
    try:
        source_root, workspace_prefix = (source, Path())
        if source == workspace_source:
            source_root, workspace_prefix = _evaluation_source_root(source)
        source = source_root
        relative = workspace_prefix / candidate_relative
        physical_root = source_root.resolve()
        parent_relative = _relative_to_physical_workspace(original.parent.resolve(), physical_root)
        placement = relative
        source_entries: dict[Path, dict[str, Path]] = {}
        spellings: dict[Path, Path] = {}
        if parent_relative is not None:
            # Install the archive once so every directory alias reaches it.
            placement = _source_entry_path(source_root, parent_relative / original.name, source_entries, spellings)
            if placement != relative:
                _source_entry_path(source_root, relative, source_entries, spellings)
        candidate_source = source_root / placement
        dependency_base = directory / ".projected" / "dependencies"
        git_metadata = dependency_base.with_name("gitdirs")

        def dependency_path(path: Path) -> Path:
            return dependency_base.joinpath(*path.parts[1:])

        # Keep the source hierarchy for relative links that leave the workspace.
        dependency_root = dependency_path(physical_root)
        staged = dependency_root
        visible = directory / "workspace.copy"
        # Python -m resolves the dotted staging component as two packages.
        module_path = directory / "workspace" / "copy"
        module_path.parent.mkdir()
        try:
            module_path.symlink_to(Path("..") / visible.name, target_is_directory=True)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise
            staged = module_path.parent
            visible = staged / workspace_prefix
        else:
            staged.mkdir(parents=True)
            visible.symlink_to((staged / workspace_prefix).relative_to(directory), target_is_directory=True)
        staged_root = staged
        excluded = {
            directory, owner, Path(os.path.abspath(archive.parent)),
            Path(os.path.abspath(workspace / CANDIDATES_DIR)),
        }
        sidecar_prefix = f"{candidate_source.stem}."
        linked_sidecars: set[tuple[int, int]] = set()
        private_copies: dict[tuple[int, int], Path] = {}

        def physical_entry(path: Path) -> Path:
            local = _relative_to_physical_workspace(path, physical_root)
            if local is None:
                return path
            return physical_root / _source_entry_path(source_root, local, source_entries, spellings)

        candidate_entries = source_entries.get(candidate_source.parent)
        if candidate_entries is None:
            try:
                candidate_entries = {entry.name: entry for entry in candidate_source.parent.iterdir()}
            except (FileNotFoundError, PermissionError):
                candidate_entries = {}
        for sidecar in candidate_entries.values():
            if not sidecar.name.startswith(sidecar_prefix):
                continue
            if placement.stem != relative.stem:
                requested = relative.with_name(relative.stem + sidecar.name[len(placement.stem):])
                _source_entry_path(source_root, requested, source_entries, spellings)
            if not sidecar.is_symlink():
                continue
            try:
                source_path = physical_root / sidecar.relative_to(source_root)
                target = _resolve_relative_path_in_workspace(source_path, physical_root, physical_entry)
                if target is not None:
                    details = target.stat()
                    if stat.S_ISREG(details.st_mode):
                        linked_sidecars.add((details.st_dev, details.st_ino))
            except (OSError, RuntimeError):
                continue
        worktrees: dict[Path, Path] = {}

        def stage_git(marker: Path, destination: Path) -> bool:
            if destination.parent in worktrees:
                return True
            gitdir = _stage_evaluation_git(marker, destination, git_metadata)
            if gitdir is None:
                return False
            worktrees[destination.parent] = gitdir
            return True

        tracked = None
        if parent == workspace and staged != module_path.parent:
            marker = _directory_entry(source_root / ".git", source_entries)
            if not marker.exists():
                tracked = set()
            elif marker.name == ".git" and stage_git(marker, staged_root / ".git"):
                tracked = _tracked_workspace_files(worktrees[staged_root], staged_root, source_root)
        tracked_files = tracked or set()
        tracked_aliases: dict[str, list[Path]] = {}
        for name in tracked_files:
            tracked_aliases.setdefault(_path_alias_key(name), []).append(Path(name))
        directory_names: dict[Path, set[str]] = {}
        dependency_directories: set[Path] = set()
        dependency_references: dict[Path, tuple[Path, bool]] = {}

        def is_tracked(path: Path) -> bool:
            name = os.fspath(path)
            if name in tracked_files:
                return True
            if not tracked_aliases:
                return False
            for indexed in tracked_aliases.get(_path_alias_key(name), ()):
                try:
                    if not path.samefile(indexed):
                        continue
                    # Separate directory entries can share an inode through hard links.
                    for actual, alias in zip((path, *path.parents), (indexed, *indexed.parents)):
                        if actual.name == alias.name:
                            continue
                        names = directory_names.get(actual.parent)
                        if names is None:
                            names = directory_names[actual.parent] = set(os.listdir(actual.parent))
                        if alias.name in names:
                            break
                    else:
                        return True
                except OSError:
                    continue
            return False

        def preserve_relative_pointer(sibling: Path, destination: Path, pointer: Path, is_directory: bool) -> bool:
            cursor = physical_root / sibling.parent.relative_to(source_root)
            if dependency_path(cursor) != destination.parent:
                target = _resolve_relative_path_in_workspace(cursor / sibling.name, physical_root, physical_entry)
                if target is None:
                    return False
                if is_directory:
                    return True
                try:
                    details = target.stat()
                    return (details.st_dev, details.st_ino) in linked_sidecars
                except OSError:
                    return False

            parents: set[Path] = set()
            references: dict[Path, tuple[Path, bool]] = {}
            for index, component in enumerate(pointer.parts):
                if component == "..":
                    if cursor.parent == cursor:
                        return False
                    cursor = cursor.parent
                    continue
                cursor = physical_entry(cursor / component)
                if cursor.is_symlink():
                    alias = dependency_path(cursor)
                    try:
                        external_absolute = cursor.readlink().is_absolute()
                        cursor = physical_entry(cursor.resolve(strict=True))
                    except (OSError, RuntimeError):
                        return True
                    # An absolute external link already continues on the source filesystem.
                    if external_absolute and _relative_to_physical_workspace(cursor, physical_root) is None:
                        references[alias] = (cursor, cursor.is_dir())
                        break
                    references[alias] = (dependency_path(cursor), cursor.is_dir())
                if index < len(pointer.parts) - 1 and cursor.is_dir():
                    parents.add(dependency_path(cursor))
            else:
                if cursor.exists():
                    relative_target = _relative_to_physical_workspace(cursor, physical_root)
                    target = staged_root / relative_target if relative_target is not None else cursor
                    references[dependency_path(cursor)] = (target, cursor.is_dir())

            dependency_directories.update(parents)
            dependency_references.update(references)
            return True

        def stage_dependency(sibling: Path, destination: Path, *, materialize_files: bool) -> None:
            if sibling in excluded or _is_evaluation_artifact(sibling):
                return
            try:
                details = sibling.lstat()
            except FileNotFoundError:
                return
            mode = details.st_mode
            if sibling.name == ".git" and stage_git(sibling, destination):
                return
            if stat.S_ISREG(mode):
                identity = details.st_dev, details.st_ino
                if (
                    identity in linked_sidecars
                    or (sibling.parent == candidate_source.parent and sibling.name.startswith(sidecar_prefix))
                    or materialize_files
                    or is_tracked(sibling)
                ):
                    private_copy = private_copies.get(identity)
                    if private_copy is None:
                        shutil.copy2(sibling, destination)
                        private_copies[identity] = destination
                    else:
                        _link_evaluation_file(private_copy, destination)
                else:
                    destination.symlink_to(os.path.relpath(sibling, destination.parent))
            elif stat.S_ISLNK(mode):
                is_directory = sibling.is_dir()
                pointer_text = os.readlink(sibling)
                pointer = Path(pointer_text)
                absolute = pointer.is_absolute()
                if absolute or not preserve_relative_pointer(sibling, destination, pointer, is_directory):
                    relative_target = None
                    if is_directory or (absolute and relocate_absolute_file_links):
                        with suppress(OSError, RuntimeError):
                            relative_target = _relative_to_physical_workspace(
                                physical_entry(sibling.resolve()), physical_root,
                            )
                    if relative_target is not None:
                        project_target = staged_root / relative_target
                        pointer_text = os.path.relpath(project_target, destination.parent)
                    elif not absolute:
                        pointer_text = os.path.relpath(sibling, destination.parent)
                destination.symlink_to(pointer_text, target_is_directory=is_directory)
            elif stat.S_ISDIR(mode):
                if sibling.name != ".git":
                    try:
                        entries = list(sibling.iterdir())
                    except PermissionError:
                        pass
                    except FileNotFoundError:
                        return
                    else:
                        destination.mkdir()
                        # Git checks regular file types in nested repositories.
                        materialize_files = materialize_files or any(entry.name == ".git" for entry in entries)
                        for entry in entries:
                            stage_dependency(entry, destination / entry.name, materialize_files=materialize_files)
                        return
                destination.symlink_to(os.path.relpath(sibling, destination.parent), target_is_directory=True)

        materialize_files = tracked is None
        for part in placement.parts:
            target = source / part
            entries = source_entries.get(source)
            if entries is None:
                try:
                    siblings = list(source.iterdir())
                except PermissionError:
                    siblings = []
            else:
                siblings = list(entries.values())
            if source != source_root:
                materialize_files = materialize_files or any(sibling.name == ".git" for sibling in siblings)
            for sibling in siblings:
                if sibling != target:
                    stage_dependency(sibling, staged / sibling.name, materialize_files=materialize_files)
            source = target
            staged /= part
            if source != candidate_source:
                staged.mkdir()
        shutil.copy(archive, staged)
        # Install spelling aliases in their physical directory, ahead of links that use them.
        for spelling, actual in tuple(spellings.items()):
            source_parent = physical_entry((source_root / spelling.parent).resolve())
            local_parent = _relative_to_physical_workspace(source_parent, physical_root)
            if local_parent is None:
                continue
            destination = staged_root / local_parent
            dependency_references[destination / spelling.name] = (
                destination / actual.name, (source_parent / actual.name).is_dir(),
            )
        if dependency_references or dependency_directories:
            temporary_root = directory.resolve()
            paths = dependency_directories | dependency_references.keys()
            for alias in sorted(paths, key=lambda path: (len(path.parts), path)):
                if alias.exists() or alias.is_symlink():
                    continue
                try:
                    alias_parent = alias.parent.resolve()
                except (OSError, RuntimeError):
                    continue
                if alias_parent.is_relative_to(temporary_root):
                    reference = dependency_references.get(alias)
                    if reference is None:
                        alias.mkdir(parents=True, exist_ok=True)
                    else:
                        target, is_directory = reference
                        if target == alias:
                            continue
                        if target.is_relative_to(directory):
                            target = temporary_root / target.relative_to(directory)
                        alias.parent.mkdir(parents=True, exist_ok=True)
                        pointer = os.path.relpath(target, start=alias_parent)
                        alias.symlink_to(pointer, target_is_directory=is_directory)
        for worktree, gitdir in worktrees.items():
            _refresh_evaluation_index(worktree, gitdir)
        directory.chmod((parent.stat().st_mode & 0o777) | 0o700)
        yield parent / visible.relative_to(directory.parent) / candidate_relative
    except BaseException as exc:
        error = exc
        raise
    finally:
        if _remove_evaluation_directory(directory, error):
            _remove_candidate_file(owner, "evaluation registration", error)


@asynccontextmanager
async def _open_candidate_copy(archive: Path, program: Path) -> AsyncIterator[Path]:
    directory = Path(mkdtemp(prefix="evaluation-copy-", dir=archive.parent))
    candidate = directory / program.name
    error = None
    try:
        await await_owned_operation(
            asyncio.to_thread(shutil.copy2, archive, candidate), propagate_cancellation=True,
        )
        yield candidate
    except BaseException as exc:
        error = exc
        raise
    finally:
        _remove_evaluation_directory(directory, error)


@asynccontextmanager
async def _open_evaluation_directory(
    archive: Path, program: Path, workspace: Path, *, relocate_absolute_file_links: bool = False,
) -> AsyncIterator[Path]:
    stage = _evaluation_directory(
        archive, program, workspace, relocate_absolute_file_links=relocate_absolute_file_links,
    )
    path: Path | None = None

    async def prepare() -> Path:
        nonlocal path
        path = await asyncio.to_thread(stage.__enter__)
        return path

    error: BaseException | None = None
    try:
        yield await await_owned_operation(prepare(), propagate_cancellation=True)
    except BaseException as exc:
        error = exc
        raise
    finally:
        if path is not None:
            await await_owned_operation(
                asyncio.to_thread(
                    stage.__exit__, type(error) if error is not None else None,
                    error, error.__traceback__ if error is not None else None,
                ),
                propagate_cancellation=error is None,
            )


@asynccontextmanager
async def _own_reconstruct_output(ctx: Any, program: Path) -> AsyncIterator[None]:
    _OUTPUT_LOCK_ROOT.mkdir(mode=0o700, exist_ok=True)
    root_info = _OUTPUT_LOCK_ROOT.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
        raise PermissionError(f"Reconstruct needs a user-owned private lock directory at {_OUTPUT_LOCK_ROOT}")
    lock_path = _OUTPUT_LOCK_ROOT.joinpath(*program.resolve().parts[1:], "owner.lock")
    lock = AsyncFileLock(lock_path, mode=0o600, run_in_executor=False)
    await lock.acquire()
    try:
        yield
    finally:
        if getattr(ctx, "pending_cleanup_tasks", ()):
            async def release_after_execution() -> None:
                while True:
                    try:
                        await ctx.wait_for_pending_cleanup()
                        break
                    except asyncio.CancelledError:
                        # Teardown can cancel work while a writer still owns the output.
                        continue
                await lock.release()

            ctx._track_pending_cleanup(asyncio.create_task(release_after_execution()))
        else:
            await lock.release()


@workflow(
    name="reconstruct",
    description="Reconstruct a hidden program from input/output observations with batched active exploration",
    phases=["probe", "code", "select"],
)
async def reconstruct(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct a hidden program with a caller-provided task integration.

    Required input ``task`` is a single-use register_task() token or an importable
    "module:callable" factory returning ReconstructionTask. Optional ``task_args``
    supplies that factory's keyword arguments. The caller must provide the oracle,
    workspace and evaluation integration; a natural-language goal alone is insufficient.
    Other optional inputs include initial_batch, batch_step, max_iterations,
    early_stop, propose_attempts, examples_shown and random_share. The coverage_gate,
    memorisation_gate, complexity_gate and domain_check flags default to false.
    """
    async with AsyncExitStack() as resources:
        return await _run_reconstruction(ctx, args, resources)


async def _run_reconstruction(ctx: Any, args: dict[str, Any], resources: AsyncExitStack) -> dict[str, Any]:
    task = resolve_task(args)
    initial_batch = _positive_int(args, "initial_batch", INITIAL_BATCH)
    batch_step = _positive_int(args, "batch_step", BATCH_STEP)
    max_iterations = _positive_int(args, "max_iterations", MAX_ITERATIONS)
    early_stop = _positive_int(args, "early_stop", PROMOTION_EARLY_STOP)
    propose_attempts = _positive_int(args, "propose_attempts", PROPOSE_MAX_ATTEMPTS)
    examples_shown = _positive_int(args, "examples_shown", EXAMPLES_SHOWN_TO_PROPOSER)
    random_share = _share(args)
    coverage_gate = bool(args.get("coverage_gate", False))
    memorisation_gate = bool(args.get("memorisation_gate", False))
    complexity_gate = bool(args.get("complexity_gate", False))
    domain_check = bool(args.get("domain_check", False))
    if random_share > 0 and task.random_inputs is None:
        raise ValueError("random_share > 0 needs ReconstructionTask.random_inputs")

    workspace = Path(task.workspace)
    program = workspace / task.candidate_file
    candidates_dir = workspace / CANDIDATES_DIR
    await resources.enter_async_context(_own_reconstruct_output(ctx, program))
    candidates_dir.mkdir(parents=True, exist_ok=True)
    examples: list[tuple[Any, Any]] = []
    sources: list[str] = []
    seen: set[str] = set()  # Preserve the random_inputs callback's existing exclude format.
    seen_equivalent: set[str] = set()
    events: list[dict[str, Any]] = []
    gate_misses: dict[frozenset[str], int] = {}
    memorisation_rounds = 0
    complexity_rounds = 0
    archived: list[Path] = []  # this run's candidates, in iteration order
    stop_reason: str | None = None

    async def call_agent(**kwargs: Any) -> Any:
        # Budget exhaustion surfaces as an exception before the call; any
        # other session failure returns None (OpenCollab's contract).
        nonlocal stop_reason
        try:
            return await ctx.agent(**kwargs)
        except Exception as exc:
            if "budget" in type(exc).__name__.lower():
                stop_reason = "budget_exhausted"
                return None
            raise

    def uncovered() -> set[str]:
        if not coverage_gate:
            return set()
        return missing_categories([i for i, _ in examples], task.kind, task.lo, task.hi, task.is_float)

    def observe(inp: Any) -> tuple[Any, Any]:
        # Keep observations independent of the oracle's mutable inputs and outputs.
        original = deepcopy(inp)
        return original, deepcopy(task.oracle(deepcopy(original)))

    def accept(batch: list[tuple[Any, Any]], source: str) -> None:
        for inp, out in batch:
            seen.add(repr(inp))
            seen_equivalent.add(_input_key(inp))
            examples.append((inp, out))
            sources.append(source)
            if task.on_example is not None:
                task.on_example(deepcopy(inp), deepcopy(out), source)

    async def failures(path: Path | None) -> list[str]:
        if path is None or not path.is_file():
            return [f"{task.candidate_file} is missing"]
        staging = (
            _open_evaluation_directory(
                path, program, workspace, relocate_absolute_file_links=task.relocate_absolute_file_links,
            )
            if task.stage_workspace else _open_candidate_copy(path, program)
        )
        async with staging as evaluation_path:
            results = await task.evaluate(evaluation_path, deepcopy([inp for inp, _ in examples]))
            validate_evaluation_results(results, len(examples))
            out = []
            for (inp, expected), res in zip(examples, results):
                if not res.get("ok"):
                    out.append(f"{inp!r}: expected {expected!r}, got {res.get('error')}")
                elif not task.outputs_match(res["output"], jsonable(expected)):
                    out.append(f"{inp!r}: expected {expected!r}, got {res['output']!r}")
            return out

    async def request_examples(n: int, round_no: int) -> bool:
        """Fill a batch of n new inputs: a random share first, the rest proposed by the agent."""
        n_random = int(round(n * random_share)) if random_share > 0 else 0
        if n_random and task.random_inputs is not None:
            batch = []
            random_keys: set[str] = set()
            for inp in task.random_inputs(n_random, set(seen)):
                key = _input_key(inp)
                if key in seen_equivalent or key in random_keys:
                    continue
                try:
                    batch.append(observe(inp))
                except Exception:  # noqa: BLE001 - the generator may produce inputs the oracle rejects
                    continue
                random_keys.add(key)
                if len(batch) == n_random:
                    break
            accept(batch, "random")
            events.append({"propose": round_no, "random": len(batch)})
            n -= len(batch)
        if n <= 0:
            return True
        miss = uncovered()
        hint = ""
        if miss:
            hint = (
                "The known inputs do not yet cover these case types; include at least one input for each:\n  "
                + describe(miss)
                + "\n"
            )
        if domain_check and task.lo is not None and task.hi is not None:
            hint += f"Valid numeric values are in the range [{task.lo}, {task.hi}]; inputs outside it are rejected.\n"
        base_prompt = PROPOSE_PROMPT.format(
            input_type=task.input_type,
            constraints=task.input_constraints,
            shown=examples_shown,
            examples=_fmt(examples[-examples_shown:]),
            used="\n".join(f"  {i!r}" for i, _ in examples) or "  (none)",
            n=n,
            coverage_hint=hint,
        )
        rejection = ""
        for attempt in range(1, propose_attempts + 1):
            prompt = (f"Your previous proposal was rejected: {rejection}\n\n" if rejection else "") + base_prompt
            reply = await call_agent(
                prompt=prompt, schema=INPUTS_SCHEMA, label=f"propose:{round_no}.{attempt}", tools=[]
            )
            if stop_reason:
                return False
            proposed = reply.get("inputs") if isinstance(reply, dict) else None
            if not isinstance(proposed, list) or len(proposed) != n:
                got = len(proposed) if isinstance(proposed, list) else "no list"
                rejection = f"it had {got} inputs, exactly {n} are required."
                events.append({"propose": round_no, "attempt": attempt, "rejected": rejection})
                continue
            keys = [_input_key(p) if _jsonable_ok(p) else None for p in proposed]
            dups = sorted({k for k in keys if k is not None and (k in seen_equivalent or keys.count(k) > 1)})
            if None in keys or dups:
                rejection = (
                    ("these inputs repeat known or proposed ones: " + ", ".join(dups[:10]))
                    if dups
                    else "some inputs are not valid JSON values."
                )
                events.append({"propose": round_no, "attempt": attempt, "rejected": rejection})
                continue
            if domain_check:
                bad = [(p, in_domain(jsonable(p), task.kind, task.lo, task.hi)) for p in proposed]
                bad = [(p, v) for p, v in bad if v]
                if bad:
                    rejection = f"values outside the valid range [{task.lo}, {task.hi}]: " + "; ".join(
                        f"{p!r} has {v[:3]}" for p, v in bad[:4]
                    )
                    events.append({"propose": round_no, "attempt": attempt, "rejected": rejection})
                    continue
            batch: list[tuple[Any, Any]] | None = []
            for inp in proposed:
                inp = jsonable(inp)
                try:
                    batch.append(observe(inp))
                except Exception as exc:  # noqa: BLE001 - the paper retries the whole batch too
                    rejection = f"the hidden program raised {type(exc).__name__} on {inp!r}; propose only valid inputs."
                    events.append({"propose": round_no, "attempt": attempt, "rejected": rejection})
                    batch = None
                    break
            if batch is None:
                continue
            accept(batch, "agent")
            events.append({"propose": round_no, "attempt": attempt, "accepted": n})
            return True
        return False

    await ctx.phase("probe")
    if not await request_examples(initial_batch, 0):
        stop_reason = stop_reason or "proposer_failed"
    next_batch = initial_batch + batch_step
    consecutive = 0
    feedback = "No candidate yet."
    iteration = 0
    while stop_reason is None and iteration < max_iterations:
        iteration += 1
        await ctx.phase("code")
        prompt = CODER_PROMPT.format(
            input_type=task.input_type,
            constraints=task.input_constraints,
            count=len(examples),
            examples=_fmt(examples),
            feedback=feedback,
            candidate=task.candidate_file,
            function_name=task.function_name,
            next_batch=next_batch,
        )
        had_candidate = program.is_file()
        prior_contents = _read_candidate_bytes(program) if had_candidate else None
        session_count = len(getattr(ctx, "sessions", ()))
        reply = await call_agent(prompt=prompt, label=f"code:{iteration}", tools=list(task.tools))
        if stop_reason:
            break
        sessions = getattr(ctx, "sessions", ())
        coder = sessions[session_count] if len(sessions) > session_count else None
        candidate_present = program.is_file()
        handoff = candidate_present and (
            not had_candidate or _coder_handed_off_existing_candidate(coder, reply)
        )
        if candidate_present and not handoff and prior_contents is not None:
            current_contents = _read_candidate_bytes(program)
            handoff = current_contents is not None and current_contents != prior_contents
        archive = _archive_candidate(program, candidates_dir, iteration) if handoff else None
        try:
            if candidate_present and not handoff:
                fails = ["The coding session did not hand off a candidate."]
            else:
                fails = await failures(archive)
        except BaseException as error:
            if archive is not None:
                _remove_candidate_file(archive, "archive", error)
            raise
        passed = len(examples) - len(fails) if archive is not None else 0
        score = None
        source = ""
        if archive is not None:
            archived.append(archive)
            source = _read_candidate_source(archive)
            score = round(stage_score(source, passed / len(examples) if examples else 0.0, examples), 4)
        promoted = not fails
        miss = uncovered() if promoted else set()
        memorised = memorised_inputs(source, [i for i, _ in examples]) if (promoted and memorisation_gate) else 0
        complexity = round(complexity_penalty(source), 3) if (promoted and complexity_gate) else None
        events.append(
            {
                "iteration": iteration,
                "known": len(examples),
                "passed": passed,
                "score": score,
                "promoted": promoted,
                "uncovered": sorted(miss),
                "memorised": memorised,
                "complexity": complexity,
            }
        )
        if ctx.tokens_remaining() < MIN_TOKENS_FOR_ANOTHER_ROUND:
            # OpenCollab reports exhaustion as a session that ends before its
            # first model call rather than as an exception; without this the
            # loop would spin through the remaining iterations doing nothing.
            # The check runs after the candidate is evaluated and archived so
            # the last program the agent wrote still competes in selection.
            stop_reason = "budget_exhausted"
            break
        if not promoted:
            consecutive = 0
            feedback = "Your current candidate fails these known examples:\n" + "\n".join(fails[:10])
            continue
        if memorised >= MEMORISED_INPUTS_THRESHOLD:
            # A pass produced by embedding the known inputs is not evidence of
            # the rule. No promotion; rewrite on the same evidence first.
            consecutive = 0
            memorisation_rounds += 1
            feedback = (
                f"Your candidate passes the known examples only by embedding {memorised} of them "
                "verbatim (lookup table or per-input special cases). That is not accepted: "
                "implement the general rule that produces these outputs, with no hard-coded inputs."
            )
            if memorisation_rounds <= MEMORISATION_PATIENCE:
                continue  # same evidence, try again
            memorisation_rounds = 0  # fall through: grant a batch, maybe more evidence helps
        if complexity is not None and complexity >= COMPLEXITY_THRESHOLD:
            complexity_rounds += 1
            feedback = (
                "Your current candidate passes all known examples but is far more complex than this "
                "kind of rule needs; prefer the simplest program consistent with the evidence. "
                "New examples follow."
            )
            if complexity_rounds <= COMPLEXITY_PATIENCE:
                consecutive = 0
                if not await request_examples(next_batch, iteration):
                    stop_reason = stop_reason or "proposer_failed"
                    break
                next_batch += batch_step
                new_fails = await failures(archive)
                if new_fails:
                    feedback += "\nYour candidate fails these new examples:\n" + "\n".join(new_fails[:10])
                continue
        if miss:
            # The obligation stays open: the batch is still granted (the
            # protocol's timing is unchanged) but it does not count as a
            # promotion until the required case kinds are covered.
            gate_misses[frozenset(miss)] = gate_misses.get(frozenset(miss), 0) + 1
            if gate_misses[frozenset(miss)] <= COVERAGE_GATE_PATIENCE:
                consecutive = 0
            else:
                consecutive += 1  # unreachable categories: stop blocking
        else:
            consecutive += 1
        if consecutive >= early_stop:
            stop_reason = "early_stop"
            break
        if not await request_examples(next_batch, iteration):
            stop_reason = stop_reason or "proposer_failed"
            break
        next_batch += batch_step
        new_fails = await failures(archive)
        feedback = (
            "Your current candidate fails these known examples:\n" + "\n".join(new_fails[:10])
            if new_fails
            else "Your current candidate passes all known examples."
        )
    if stop_reason is None:
        stop_reason = "max_iterations"

    # Final program = the candidate archived by this run with the best stage
    # score on the full observed-example set (later candidates win ties).
    # Only this run's files are considered: a reused workspace may still hold
    # iter_*.py files from an earlier run, and those are not evidence here.
    await ctx.phase("select")
    best_path: Path | None = None
    best_score = -1.0
    for path in archived:
        fails = await failures(path) if examples else []
        acc = (len(examples) - len(fails)) / len(examples) if examples else 0.0
        score = stage_score(_read_candidate_source(path), acc, examples)
        if score >= best_score:
            best_path, best_score = path, score
    if best_path is not None:
        shutil.copy(best_path, program)
    return {
        "stop_reason": stop_reason,
        "iterations": iteration,
        "promotions": sum(1 for e in events if e.get("promoted")),
        "known_examples": len(examples),
        "random_inputs": sum(1 for s in sources if s == "random"),
        "coverage_uncovered_at_end": sorted(uncovered()),
        "final_program": best_path.name if best_path else None,
        "final_score": round(best_score, 4) if best_path else None,
        "tokens_spent": ctx.tokens_spent(),
        "events": events,
        "examples": [[inp, out, src] for (inp, out), src in zip(examples, sources)],
        "candidate_exists": program.is_file(),
    }
