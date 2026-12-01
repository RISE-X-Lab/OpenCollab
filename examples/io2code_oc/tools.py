"""Agent-facing tools and candidate execution for IO2Code tasks.

Both tools run in the harness process. The agent's environment never holds
the oracle or the held-out tests. Candidates run in Docker containers while
the harness retains the test data and the benchmark checkout.
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import os
import posixpath
import shlex
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from opencollab.adapters._docker_snapshot import (
    _copy_artifact_to_host,
    _docker_runtime_image,
    _import_workspace_archive,
)
from opencollab.adapters._env_docker import DockerEnvironment
from opencollab.adapters.tools.base import Tool
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import EnvironmentPort
from opencollab.builtin_workflows.reconstruct import CANDIDATES_DIR, _is_evaluation_artifact

from .tasks import Task, jsonable, outputs_match

MAX_QUERIES_PER_CALL = 20
CANDIDATE_TIMEOUT_SECONDS = 30  # same as the paper's evaluator timeout
MAX_REPORTED_FAILURES = 5
RUNNER_DIR = ".oc_runner"  # inside the workspace: visible to the container, ignored by git

_RUNNER = r"""
import json, sys, importlib.util
spec = importlib.util.spec_from_file_location("candidate", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
# Compile the current source even if an equal-sized edit shares a cached timestamp.
with open(sys.argv[1], "rb") as source:
    exec(compile(source.read(), sys.argv[1], "exec"), mod.__dict__)
fn = getattr(mod, sys.argv[2])


def coerce(value):
    # numpy scalars/arrays and sets are not JSON types; a candidate that
    # returns them is still compared by value, not rejected for the type.
    if hasattr(value, "tolist"):
        return value.tolist()
    if hasattr(value, "item"):
        return value.item()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"unserialisable output of type {type(value).__name__}")


results = []
for inp in json.load(open(sys.argv[3])):
    try:
        out = json.loads(json.dumps(fn(inp), default=coerce))
        results.append({"ok": True, "output": out})
    except Exception as exc:  # report, do not abort the batch
        results.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
json.dump(results, open(sys.argv[4], "w"))
"""


class CandidateRunner(Protocol):
    """Execute a candidate program (a path inside the workspace) on inputs."""

    async def run(self, program: Path, function_name: str, inputs: list[Any]) -> list[dict[str, Any]]: ...


def _candidate_command(workspace: str, python: str, program: str, function_name: str) -> str:
    runner = f"{workspace}/{RUNNER_DIR}"
    command = shlex.join((
        python, "-I", f"{runner}/runner.py", program, function_name, f"{runner}/in.json", f"{runner}/out.json",
    ))
    return f"cd {shlex.quote(workspace)} && {command}"


def _execution_error(result: Any) -> str:
    if getattr(result, "timed_out", False):
        return "Timeout"
    report = (result.stderr or result.stdout or "").strip().splitlines()
    return report[-1] if report else f"exit code {result.returncode}"


class DockerCandidateRunner:
    """Run candidates with the container's Python inside the agent's environment.

    The workspace is bind-mounted at ``/workspace``; runner script, inputs and
    outputs go through ``<workspace>/.oc_runner`` so nothing is copied and the
    container never needs network or the benchmark checkout.
    """

    def __init__(
        self, environment: Any, workspace: Path, container_workspace: str = "/workspace", python: str = "python3"
    ) -> None:
        self._env = environment
        self._workspace = workspace.resolve()
        self._cws = container_workspace.rstrip("/")
        self._python = python

    def _container_path(self, host_path: Path) -> str:
        rel = host_path.resolve().relative_to(self._workspace)
        return f"{self._cws}/{rel.as_posix()}"

    def for_reconstruction(
        self, candidate_file: str, create_environment: Callable[[str], EnvironmentPort],
    ) -> CandidateRunner:
        if PurePosixPath(candidate_file).name != candidate_file or candidate_file in {"", ".", ".."}:
            raise ValueError("Reconstruction requires a workspace-root candidate filename")
        return _ReconstructionCandidateRunner(self, candidate_file, create_environment)

    async def run(self, program: Path, function_name: str, inputs: list[Any]) -> list[dict[str, Any]]:
        if not program.is_file():
            return [{"ok": False, "error": f"{program.name} missing"} for _ in inputs]
        rdir = self._workspace / RUNNER_DIR
        rdir.mkdir(exist_ok=True)
        (rdir / "runner.py").write_text(_RUNNER, encoding="utf-8")
        (rdir / "in.json").write_text(json.dumps(inputs), encoding="utf-8")
        out_file = rdir / "out.json"
        out_file.unlink(missing_ok=True)
        cmd = _candidate_command(self._cws, self._python, self._container_path(program), function_name)
        result = await self._env.exec_cmd(cmd, timeout=CANDIDATE_TIMEOUT_SECONDS)
        if result.returncode != 0 or getattr(result, "timed_out", False) or not out_file.is_file():
            return [{"ok": False, "error": _execution_error(result)} for _ in inputs]
        return json.loads(out_file.read_text(encoding="utf-8"))


class _ReconstructionCandidateRunner:
    def __init__(
        self,
        runner: DockerCandidateRunner,
        candidate_file: str,
        create_environment: Callable[[str], EnvironmentPort],
    ) -> None:
        self._live = runner
        self._candidate_file = candidate_file
        self._create_environment = create_environment

    def _excluded(self, path: Path) -> bool:
        relative = path.relative_to(self._live._workspace)
        return (
            relative.parts[0] in {RUNNER_DIR, CANDIDATES_DIR}
            or _is_evaluation_artifact(path)
            or (".git" in relative.parts and path.suffix == ".lock")
        )

    def _needs_snapshot(self) -> bool:
        workspace = PurePosixPath(self._live._cws)
        for directory, folders, files in os.walk(self._live._workspace):
            parent = Path(directory)
            folders[:] = [name for name in folders if name != ".git" and not self._excluded(parent / name)]
            for name in (*folders, *files):
                path = parent / name
                if not path.is_symlink() or self._excluded(path):
                    continue
                try:
                    pointer = os.readlink(path)
                except FileNotFoundError:
                    continue
                if not pointer.startswith("/"):
                    continue
                pointer = "/" + pointer.lstrip("/")
                if (
                    PurePosixPath(pointer).is_relative_to(workspace)
                    or PurePosixPath(posixpath.normpath(pointer)).is_relative_to(workspace)
                ):
                    return True
        return False

    def _archive(self, program: Path, inputs: list[Any]) -> bytes:
        workspace = self._live._workspace
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for directory, folders, files in os.walk(workspace):
                parent = Path(directory)
                folders[:] = [name for name in folders if not self._excluded(parent / name)]
                for name in (*folders, *files):
                    source = parent / name
                    relative = source.relative_to(workspace).as_posix()
                    if relative != self._candidate_file and not self._excluded(source):
                        archive.add(source, arcname=relative, recursive=False)
            archive.add(program, arcname=self._candidate_file, recursive=False)
            directory = tarfile.TarInfo(RUNNER_DIR)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o700
            archive.addfile(directory)
            for name, data in (("runner.py", _RUNNER), ("in.json", json.dumps(inputs))):
                payload = data.encode("utf-8")
                member = tarfile.TarInfo(f"{RUNNER_DIR}/{name}")
                member.size = len(payload)
                member.mode = 0o600
                archive.addfile(member, io.BytesIO(payload))
        return buffer.getvalue()

    async def run(self, program: Path, function_name: str, inputs: list[Any]) -> list[dict[str, Any]]:
        if not program.is_file() or not await asyncio.to_thread(self._needs_snapshot):
            return await self._live.run(program, function_name, inputs)
        snapshot = await await_owned_operation(
            asyncio.to_thread(self._archive, program, inputs), propagate_cancellation=True,
        )
        source = self._live._env
        if not isinstance(source, DockerEnvironment):
            raise TypeError("Reconstruction requires a Docker agent container")
        image = f"opencollab-reconstruct:{uuid.uuid4().hex}"
        environment = self._create_environment(image)
        workspace = self._live._cws
        if (
            not isinstance(environment, DockerEnvironment) or environment.workspace != workspace
            or environment is source
            or environment._container_id is not None or environment._container_name is not None
            or environment._image != image
        ):
            raise ValueError("Reconstruction requires a new owned Docker container at the original workspace path")
        async with _docker_runtime_image(source, image):
            return await self._run_private(environment, snapshot, function_name, inputs)

    async def _run_private(
        self, environment: DockerEnvironment, snapshot: bytes, function_name: str, inputs: list[Any],
    ) -> list[dict[str, Any]]:
        workspace = environment.workspace
        failure: BaseException | None = None
        try:
            await _import_workspace_archive(environment, snapshot)
            cmd = _candidate_command(
                workspace, self._live._python, f"{workspace}/{self._candidate_file}", function_name,
            )
            result = await environment.exec_cmd(cmd, timeout=CANDIDATE_TIMEOUT_SECONDS)
            if result.returncode == 0 and not getattr(result, "timed_out", False):
                with tempfile.TemporaryDirectory(prefix="oc-reconstruct-result-") as directory:
                    output = Path(directory) / "out.json"
                    try:
                        await _copy_artifact_to_host(environment, f"{workspace}/{RUNNER_DIR}/out.json", output)
                    except FileNotFoundError:
                        pass
                    else:
                        return json.loads(output.read_text(encoding="utf-8"))
            return [{"ok": False, "error": _execution_error(result)} for _ in inputs]
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                await await_owned_operation(environment.cleanup(), propagate_cancellation=failure is None)
            except Exception as exc:
                if failure is None:
                    raise
                add_exception_note(failure, f"Reconstruction workspace cleanup failed ({exc})")


class InProcessCandidateRunner:
    """Import and call the candidate in this process. Tests only: never use with model-written code."""

    async def run(self, program: Path, function_name: str, inputs: list[Any]) -> list[dict[str, Any]]:
        import importlib.util

        if not program.is_file():
            return [{"ok": False, "error": f"{program.name} missing"} for _ in inputs]
        spec = importlib.util.spec_from_file_location("candidate_under_test", program)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        try:
            spec.loader.exec_module(module)
            fn = getattr(module, function_name)
        except Exception as exc:  # noqa: BLE001 - reported per input like the container runner
            return [{"ok": False, "error": f"{type(exc).__name__}: {exc}"} for _ in inputs]
        results = []
        for inp in inputs:
            try:
                results.append({"ok": True, "output": jsonable(fn(inp))})
            except Exception as exc:  # noqa: BLE001
                results.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return results


@dataclass
class QueryLog:
    """Every oracle answer known during one task, in order.

    In fixed mode the visible examples are preloaded; ``count`` only reports
    what was actually queried.
    """

    entries: list[dict[str, Any]] = field(default_factory=list)
    preloaded: int = 0

    @property
    def count(self) -> int:
        return len(self.entries) - self.preloaded


def _parse_inputs(raw: Any) -> list[Any]:
    # Accept a JSON array, or a Python-literal string the model may produce.
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = ast.literal_eval(raw)
    if not isinstance(raw, list):
        raise ValueError("inputs must be a JSON array of input values")
    return raw


class QueryOracleTool(Tool):
    """Feed inputs to the hidden program and return its outputs (free exploration mode only)."""

    name = "query_oracle"
    parameters = {
        "type": "object",
        "properties": {
            "inputs": {
                "type": "array",
                "description": (
                    f"Up to {MAX_QUERIES_PER_CALL} input values to feed to the hidden program, "
                    "each in the task's input format."
                ),
                "items": {},
            }
        },
        "required": ["inputs"],
    }

    def __init__(self, task: Task, log: QueryLog, max_queries: int) -> None:
        self._task = task
        self._log = log
        self._max_queries = max_queries
        self.description = (
            "Run the hidden program on a batch of inputs and get its outputs. "
            f"Input type: {task.input_type}. {task.input_constraints} "
            f"Total query budget for this task: {max_queries}."
        )

    async def execute_with_runtime(self, params: dict[str, Any], runtime: Any) -> str:
        try:
            inputs = _parse_inputs(params.get("inputs"))
        except (ValueError, SyntaxError) as exc:
            return f"Error: {exc}"
        if len(inputs) > MAX_QUERIES_PER_CALL:
            return f"Error: at most {MAX_QUERIES_PER_CALL} inputs per call."
        remaining = self._max_queries - self._log.count
        if remaining <= 0:
            return "Error: oracle query budget exhausted."
        inputs = inputs[:remaining]
        lines = []
        for inp in inputs:
            try:
                out = self._task.oracle(inp)
                self._log.entries.append({"input": inp, "output": out})
                lines.append(f"{inp!r} -> {out!r}")
            except Exception as exc:  # noqa: BLE001 - the hidden program rejected this input
                self._log.entries.append({"input": inp, "error": type(exc).__name__})
                lines.append(f"{inp!r} -> ERROR {type(exc).__name__}")
        left = self._max_queries - self._log.count
        return "\n".join(lines) + f"\n({left} queries remaining)"


class CheckCandidateTool(Tool):
    """Compare the agent's candidate program against all oracle answers seen so far."""

    name = "check_candidate"
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path of the candidate .py file inside the workspace.",
            }
        },
        "required": ["path"],
    }

    def __init__(self, task: Task, log: QueryLog, workspace: Path, runner: CandidateRunner) -> None:
        self._task = task
        self._log = log
        self._workspace = workspace
        self._runner = runner
        evidence = "every known input/output pair" if log.preloaded else "every input already sent to the oracle"
        self.description = (
            f"Run your candidate program on {evidence} and report which outputs "
            f"differ. It must define {task.function_name}(input_data). Use it before you finish."
        )

    async def execute_with_runtime(self, params: dict[str, Any], runtime: Any) -> str:
        rel = str(params.get("path", "")).strip()
        program = (self._workspace / rel).resolve()
        if not program.is_relative_to(self._workspace) or not program.is_file():
            return f"Error: {rel!r} is not a file inside the workspace."
        cases = [e for e in self._log.entries if "output" in e]
        if not cases:
            return "No input/output pairs recorded yet."
        results = await self._runner.run(program, self._task.function_name, [c["input"] for c in cases])
        failures = []
        for case, res in zip(cases, results):
            if not res["ok"]:
                failures.append(f"{case['input']!r}: expected {case['output']!r}, got {res['error']}")
            elif not outputs_match(res["output"], jsonable(case["output"])):
                failures.append(f"{case['input']!r}: expected {case['output']!r}, got {res['output']!r}")
        passed = len(cases) - len(failures)
        head = f"{passed}/{len(cases)} recorded oracle cases match."
        if not failures:
            return head
        shown = "\n".join(failures[:MAX_REPORTED_FAILURES])
        more = (
            f"\n... and {len(failures) - MAX_REPORTED_FAILURES} more" if len(failures) > MAX_REPORTED_FAILURES else ""
        )
        return f"{head}\nFirst mismatches:\n{shown}{more}"
