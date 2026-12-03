"""Exercise Reconstruct with a subprocess adapter that consumes JSON request fields."""

import asyncio
import errno
import importlib
import json
import os
import py_compile
import shlex
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.builtin_workflows import ReconstructionTask, register_task
from opencollab.tools import builtin_tools
from tests.support.worktree_delivery_support import git, make_repo

SOURCE = """import json
import sys

def solve(items):
    return sum(items)

if __name__ == "__main__":
    print(json.dumps([solve(items) for items in json.loads(sys.argv[1])]))
"""


class Model:
    def __init__(self, filename="candidate.py", sources=(SOURCE,)):
        self.filename = filename
        self.sources = iter(sources)

    async def complete(self, messages, **kwargs):
        program = None if any(message["role"] == "tool" for message in messages) else next(self.sources)
        if program is None:
            return LLMResponse(content="Candidate ready.", usage=Usage(4, 2), finish_reason="stop")
        return LLMResponse(
            tool_calls=[{
                "id": "write-candidate",
                "type": "function",
                "function": {
                    "name": "file_write",
                    "arguments": json.dumps({
                        "path": self.filename, "mode": "create", "overwrite": True, "content": program,
                    }),
                },
            }],
            usage=Usage(4, 2),
            finish_reason="tool_calls",
        )


async def execute(candidate, samples, workspace, *, as_module=False):
    relative = candidate.relative_to(workspace)
    entry = ["-m", ".".join(relative.with_suffix("").parts)] if as_module else [str(relative)]
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", *entry, json.dumps(samples),
        cwd=workspace, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    return json.loads(stdout)


@pytest.mark.parametrize("stage_workspace", [True, False], ids=["staged", "managed"])
async def test_reconstruct_delivers_after_evaluator_creates_read_only_cache(tmp_path, stage_workspace):
    workspace = make_repo(tmp_path / "workspace")
    shared = tmp_path / "shared-cache"
    shared.mkdir()
    shared_file = shared / "summary.txt"
    shared_file.write_text("caller cache\n", encoding="utf-8")
    shared.chmod(0o500)
    evaluated = []
    private_caches = []

    async def evaluate(candidate, inputs):
        outputs = await execute(candidate, inputs, workspace)
        evaluated.append(outputs)
        cache = candidate.parent / "inventory-test-cache"
        cache.mkdir()
        (cache / "summary.txt").write_text("evaluation cache\n", encoding="utf-8")
        (cache / "shared").symlink_to(shared, target_is_directory=True)
        private_caches.append(cache.resolve())
        cache.chmod(0o500)
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="list of integers", input_constraints="Sum the integers.", function_name="solve",
        workspace=workspace, oracle=sum, evaluate=evaluate, random_inputs=lambda *_: [[1, 2], [4, 5]],
        tools=builtin_tools("file_write"), stage_workspace=stage_workspace,
    )
    try:
        result = await OpenCollab(workspace, model="scripted-local-model").workflow(
            "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
            llm=Model(), budget=60_000, limit_mode="explicit", trace=False,
        )
        assert result.ok, result.error
        assert evaluated == [[3, 9], [3, 9]]
        assert result.output["final_program"] == "iter_001.py"
        archive = workspace / ".oc_candidates" / result.output["final_program"]
        assert set(archive.parent.iterdir()) == {archive}
        assert archive.read_text(encoding="utf-8") == SOURCE
        assert await execute(workspace / "candidate.py", [[7, 11]], workspace) == [18]
        assert not any(cache.exists() for cache in private_caches)
        assert not list(workspace.glob("_oc_evaluate_*"))
        assert stat.S_IMODE(shared.stat().st_mode) == 0o500
        assert shared_file.read_text(encoding="utf-8") == "caller cache\n"
    finally:
        for cache in private_caches:
            if cache.exists():
                cache.chmod(0o700)
        shared.chmod(0o700)


@pytest.mark.parametrize("consumer", ["none", "evaluator", "observer"])
async def test_reconstruct_callbacks_cannot_rewrite_observed_examples(tmp_path: Path, consumer: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    observed = []
    analytics = []
    original = [{"items": [1, 3]}, {"items": [3, 5]}]

    def on_example(row, output, source):
        items = row.pop("items") if consumer == "observer" else row["items"]
        total = output.pop("total") if consumer == "observer" else output["total"]
        analytics.append({"items": items, "total": total, "source": source})

    async def evaluate(candidate, inputs):
        # The subprocess takes positional item lists. Consume the input field to
        # separate it from request metadata while building batch arguments.
        samples = [
            row.pop("items", []) if consumer == "evaluator" else row.get("items", [])
            for row in inputs
        ]
        outputs = await execute(candidate, samples, workspace)
        observed.append(outputs)
        return [{"ok": True, "output": {"total": output}} for output in outputs]

    task = ReconstructionTask(
        input_type="object", input_constraints="The items field is a list of integers.",
        function_name="solve", workspace=workspace, oracle=lambda row: {"total": sum(row["items"])},
        evaluate=evaluate, random_inputs=lambda count, exclude: original, on_example=on_example,
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1},
        llm=Model(), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    delivered = workspace / "candidate.py"
    assert delivered.read_text(encoding="utf-8") == SOURCE
    held_out = await execute(delivered, [[7, 11]], workspace)
    print(json.dumps({
        "consumer": consumer,
        "status": result.status,
        "examples": result.output["examples"],
        "analytics": analytics,
        "promotions": result.output["promotions"],
        "score": result.output["final_score"],
        "evaluations": observed,
        "held_out": held_out,
    }))
    assert held_out == [18]
    assert observed == [[4, 8], [4, 8]]
    assert analytics == [
        {"items": [1, 3], "total": 4, "source": "random"},
        {"items": [3, 5], "total": 8, "source": "random"},
    ]
    assert result.output["examples"] == [
        [original[0], {"total": 4}, "random"],
        [original[1], {"total": 8}, "random"],
    ]
    assert result.output["promotions"] == 1
    assert result.output["final_score"] == 0.997


@pytest.mark.parametrize("tracked", [False, True], ids=["untracked", "tracked"])
@pytest.mark.parametrize("access", ["direct", "relative-link", "absolute-directory"])
async def test_reconstruct_evaluation_has_private_candidate_sidecar(
    tmp_path: Path, tracked: bool, access: str,
) -> None:
    git(tmp_path, "init", "-q")
    state_file = tmp_path / "candidate.state.json"
    target = state_file
    linked = access == "relative-link"
    state_path = 'Path(__file__).with_suffix(".state.json")'
    if linked:
        folder = tmp_path / "state"
        folder.mkdir()
        target = folder / "runs.json"
        (folder / "active.json").symlink_to(target.name)
        state_file.symlink_to("state/active.json")
    elif access == "absolute-directory":
        resources = tmp_path / "resources"
        resources.mkdir()
        (tmp_path / "active").symlink_to(resources.resolve(), target_is_directory=True)
        state_path = 'Path(__file__).parent / "active" / ".." / "candidate.state.json"'
    target.write_text('{"runs": 0}', encoding="utf-8")
    target.chmod(0o640)
    if linked:
        os.link(target, target.with_name("alias.json"))
    reference = tmp_path / "reference.json"
    reference.write_text("{}", encoding="utf-8")
    if tracked:
        git(tmp_path, "add", state_file.name)
        if linked:
            git(tmp_path, "add", "state")
        elif access == "absolute-directory":
            git(tmp_path, "add", "active")
        git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Add initial batch state")
    program = f'''import json
import sys
from pathlib import Path

state_file = {state_path}
state = json.loads(state_file.read_text()) if state_file.exists() else {{"runs": 0}}

def solve(value):
    return value + state["runs"]

if __name__ == "__main__":
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
    state["runs"] += 1
    state_file.write_text(json.dumps(state))
'''
    outputs = []
    sidecars = []

    async def evaluate(candidate, inputs):
        staged_state = candidate.with_suffix(".state.json")
        assert stat.S_IMODE(staged_state.stat().st_mode) == 0o640
        assert candidate.with_name(reference.name).samefile(reference)
        if linked:
            assert staged_state.readlink() == Path("state/active.json")
            assert (candidate.parent / "state" / "active.json").readlink() == Path("runs.json")
            staged_alias = candidate.parent / "state" / "alias.json"
            assert staged_state.samefile(staged_alias)
        values = await execute(candidate, inputs, tmp_path)
        outputs.append(values)
        sidecars.append(staged_state)
        assert json.loads(staged_state.read_text()) == {"runs": 1}
        if linked:
            assert json.loads(staged_alias.read_text()) == {"runs": 1}
        return [{"ok": True, "output": value} for value in values]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=tmp_path, oracle=lambda value: value, evaluate=evaluate,
        random_inputs=lambda *_: [4, 8], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[program]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert outputs == [[4, 8], [4, 8]]
    assert result.output["promotions"] == 1
    assert result.output["final_score"] == result.output["events"][-1]["score"]
    assert json.loads(state_file.read_text()) == {"runs": 0}
    assert len(set(sidecars)) == 2 and all(not sidecar.exists() for sidecar in sidecars)


@pytest.mark.parametrize("reference", ["relative", "absolute", "external", "literal"])
async def test_reconstruct_uses_evaluation_configuration_through_file_links(tmp_path: Path, reference: str) -> None:
    workspace = make_repo(tmp_path / "workspace")
    settings = workspace / "rates.txt"
    settings.write_text("2\n")
    external = tmp_path / "external-rate.txt"
    external.write_text("7\n")
    link = workspace / "active-rate.txt"
    target = {"relative": Path(settings.name), "absolute": settings, "external": external,
              "literal": settings}[reference]
    link.symlink_to(target)
    git(workspace, "add", settings.name, link.name)
    git(workspace, "-c", "commit.gpgsign=false", "commit", "-qm", "Add rate configuration")
    git(workspace, "tag", "inventory-v1")
    program = '''import json
import sys
from pathlib import Path

def solve(value):
    return value * int(Path("active-rate.txt").read_text())

if __name__ == "__main__":
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
'''
    observations = []
    evaluations = []

    async def evaluate(candidate, inputs):
        staged = candidate.parent
        if reference == "literal":
            assert (staged / link.name).readlink() == settings
            assert git(staged, "describe", "--tags", "--always", "--dirty").strip() == "inventory-v1"
        else:
            (staged / settings.name).write_text("7\n")
        values = await execute(candidate, inputs, staged)
        observations.append(values)
        evaluations.append(staged)
        assert settings.read_text() == "2\n"
        return [{"ok": True, "output": value} for value in values]

    rate = 2 if reference == "literal" else 7
    task = ReconstructionTask(
        input_type="integer", input_constraints="Positive integers.", function_name="solve",
        workspace=workspace, oracle=lambda value: value * rate, evaluate=evaluate,
        random_inputs=lambda *_: [4, 6], tools=builtin_tools("file_write"),
        relocate_absolute_file_links=reference != "literal",
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[program]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert observations == [[4 * rate, 6 * rate], [4 * rate, 6 * rate]]
    assert result.output["promotions"] == 1
    assert result.output["final_score"] == result.output["events"][-1]["score"] == 0.997
    assert len(set(evaluations)) == 2 and all(not stage.exists() for stage in evaluations)
    assert (workspace / "candidate.py").read_text() == program
    assert settings.read_text() == "2\n"
    assert external.read_text() == "7\n"
    assert link.readlink() == target


@pytest.mark.parametrize("absolute", [False, True], ids=["relative-directory", "absolute-directory"])
@pytest.mark.parametrize("fallback", [False, True], ids=["projected-layout", "without-module-alias"])
def test_reconstruct_stages_one_archived_candidate_through_directory_aliases(
    tmp_path: Path, monkeypatch, absolute: bool, fallback: bool,
) -> None:
    package = tmp_path / "package"
    package.mkdir()
    candidate = package / "candidate.py"
    candidate.write_text("print('editable candidate')\n", encoding="utf-8")
    state = package / "candidate.state.json"
    state.write_text('{"runs": 0}', encoding="utf-8")
    alias = tmp_path / "active"
    alias.symlink_to(package.resolve() if absolute else f"./{package.name}", target_is_directory=True)
    candidates = tmp_path / ".oc_candidates"
    candidates.mkdir()
    archived = candidates / "iter_001.py"
    archived.write_text("print('archived candidate')\n", encoding="utf-8")
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    if fallback:
        symlink_to = Path.symlink_to

        def limited_symlink_to(path, destination, **kwargs):
            if path.name == "copy" and path.parent.name == "workspace":
                raise OSError(errno.ENOTSUP, "temporary package alias unavailable")
            return symlink_to(path, destination, **kwargs)

        monkeypatch.setattr(Path, "symlink_to", limited_symlink_to)

    with module._evaluation_directory(archived, alias / candidate.name, tmp_path) as staged:
        canonical = staged.parents[1] / package.name / candidate.name
        assert staged.parent.name == alias.name
        if not absolute:
            assert os.readlink(staged.parent) == f"./{package.name}"
        assert canonical.read_text(encoding="utf-8") == archived.read_text(encoding="utf-8")
        assert staged.samefile(canonical)
        staged_state = staged.with_suffix(".state.json")
        assert staged_state.samefile(canonical.with_suffix(".state.json"))
        assert not staged_state.samefile(state)
        staged_state.write_text('{"runs": 1}', encoding="utf-8")
        assert canonical.with_suffix(".state.json").read_text(encoding="utf-8") == '{"runs": 1}'

    assert candidate.read_text(encoding="utf-8") == "print('editable candidate')\n"
    assert state.read_text(encoding="utf-8") == '{"runs": 0}'


@pytest.mark.parametrize("absolute", [False, True], ids=["relative-chain", "absolute-ancestor-alias"])
def test_reconstruct_stages_alias_chain_using_actual_directory_spelling(tmp_path: Path, absolute: bool) -> None:
    workspace = tmp_path / "Checkout"
    workspace.mkdir()
    lower = workspace / "rates"
    lower.mkdir()
    upper = workspace / "RATES"
    if not upper.exists():
        upper.mkdir()
        (lower / "candidate.py").write_text("other package", encoding="utf-8")
    physical = lower if upper.samefile(lower) else upper
    source = physical / "candidate.py"
    source.write_text("editable candidate", encoding="utf-8")
    other_spelling = workspace.with_name("CHECKOUT")
    link_root = other_spelling if other_spelling.is_dir() else workspace
    (workspace / "chosen").symlink_to(link_root / upper.name if absolute else upper.name, target_is_directory=True)
    (workspace / "active").symlink_to("chosen", target_is_directory=True)
    candidates = workspace / ".oc_candidates"
    candidates.mkdir()
    archive = candidates / "iter_001.py"
    archive.write_text("archived candidate", encoding="utf-8")
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")

    with module._evaluation_directory(archive, workspace / "active" / source.name, workspace) as staged:
        root = staged.parents[1]
        canonical = root / physical.name / source.name
        assert staged.samefile(canonical)
        assert canonical.read_text(encoding="utf-8") == "archived candidate"
        assert os.readlink(root / "active") == "chosen"
        if not absolute:
            assert os.readlink(root / "chosen") == upper.name
        assert not canonical.samefile(source)
        if physical == upper:
            assert (root / lower.name / source.name).read_text(encoding="utf-8") == "other package"
    assert source.read_text(encoding="utf-8") == "editable candidate"


@pytest.mark.parametrize("linked", [False, True], ids=["ordinary-candidate", "candidate-link"])
def test_reconstruct_stages_case_aliases_without_replacing_the_editable_file(tmp_path: Path, linked: bool) -> None:
    package = tmp_path / "rates"
    package.mkdir()
    candidate = package / "candidate.py"
    editable = package / "implementation.py" if linked else candidate
    editable.write_text("editable candidate", encoding="utf-8")
    if linked:
        candidate.symlink_to(editable.name)
    state = package / "candidate.state.json"
    state.write_text('{"runs": 0}', encoding="utf-8")
    requested = tmp_path / "RATES" / "CANDIDATE.py"
    if not requested.is_file():
        pytest.skip("candidate spelling aliases require a case-insensitive filesystem")
    candidates = tmp_path / ".oc_candidates"
    candidates.mkdir()
    archive = candidates / "iter_001.py"
    archive.write_text("archived candidate", encoding="utf-8")
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")

    with module._evaluation_directory(archive, requested, tmp_path) as staged:
        assert staged.name == requested.name
        canonical = staged.parents[1] / package.name / candidate.name
        assert candidate.name in os.listdir(canonical.parent)
        assert staged.samefile(canonical)
        assert staged.read_text(encoding="utf-8") == "archived candidate"
        assert not staged.samefile(candidate)
        staged_state = staged.with_suffix(".state.json")
        assert not staged_state.samefile(state)
    assert editable.read_text(encoding="utf-8") == "editable candidate"
    assert candidate.is_symlink() == linked


@pytest.mark.parametrize("fallback", [False, True], ids=["absolute-link", "module-alias-unavailable"])
def test_reconstruct_preserves_sidecar_alias_equivalence(tmp_path: Path, monkeypatch, fallback: bool) -> None:
    state = tmp_path / "state"
    state.mkdir()
    target = state / "runs.json"
    target.write_text('{"runs": 0}', encoding="utf-8")
    os.link(target, state / "alias.json")
    (state / "active.json").symlink_to("runs.json" if fallback else target.resolve())
    (tmp_path / "candidate.state.json").symlink_to("state/active.json")
    program = tmp_path / "candidate.py"
    program.write_text(SOURCE, encoding="utf-8")
    candidates = tmp_path / ".oc_candidates"
    candidates.mkdir()
    archive = candidates / "iter_001.py"
    archive.write_text(SOURCE, encoding="utf-8")
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    if fallback:
        symlink_to = Path.symlink_to

        def limited_symlink_to(path, destination, **kwargs):
            if path.name == "copy" and path.parent.name == "workspace":
                raise OSError(errno.ENOTSUP, "temporary package alias unavailable")
            symlink_to(path, destination, **kwargs)

        monkeypatch.setattr(Path, "symlink_to", limited_symlink_to)

    with module._evaluation_directory(archive, program, tmp_path) as staged:
        staged_state = staged.with_suffix(".state.json")
        staged_alias = staged.parent / "state" / "alias.json"
        assert staged_state.samefile(staged_alias)
        if fallback:
            assert staged_state.readlink() == Path("state/active.json")
            assert not staged_state.samefile(target)
            staged_alias.write_text('{"runs": 1}', encoding="utf-8")
            assert staged_state.read_text(encoding="utf-8") == '{"runs": 1}'
            assert target.read_text(encoding="utf-8") == '{"runs": 0}'


@pytest.mark.parametrize("layout", ["ordinary", "linked", "gitdir-alias"])
async def test_reconstruct_preserves_git_configuration_semantics(tmp_path: Path, layout: str) -> None:
    origin = make_repo(tmp_path / "origin")
    workspace = origin
    if layout == "linked":
        workspace = tmp_path / "linked checkout"
        git(origin, "worktree", "add", "-q", "-b", "review", str(workspace))
    if layout == "gitdir-alias":
        relocated = tmp_path / "administrative data"
        (workspace / ".git").rename(relocated)
        (workspace / ".git").symlink_to(relocated, target_is_directory=True)
    git(workspace, "branch", "alternate")
    branch = git(workspace, "symbolic-ref", "--short", "HEAD").strip()
    admin = Path(git(workspace, "rev-parse", "--absolute-git-dir").strip())
    common = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    config = common / "config"
    (common / "defaults.inc").write_text("[reports]\n\ttier = included\n", encoding="utf-8")
    (common / "rate.inc").write_text("[reports]\n\trate = 3\n", encoding="utf-8")
    (common / "current.inc").write_text("[reports]\n\tbranch = current\n", encoding="utf-8")
    (common / "alternate.inc").write_text("[reports]\n\tbranch = alternate\n", encoding="utf-8")
    (common / "unused.inc").write_text("[reports]\n\trate = 99\n", encoding="utf-8")
    directory = workspace / ".git" if layout == "gitdir-alias" else admin
    git(workspace, "config", "--file", str(common / "selection.inc"), "--add",
        f"includeIf.gitdir:{directory}.path", "./rate.inc")
    with config.open("a", encoding="utf-8") as stream:
        stream.write(f'''
[include]
    path = ./defaults.inc
[reports]
    tier = local middle
[include]
    path = ./defaults.inc
    path = ./selection.inc
[includeIf "onbranch:{branch}"]
    path = ./current.inc
[includeIf "onbranch:alternate"]
    path = ./alternate.inc
[includeIf "gitdir:**/_oc_evaluate_*/"]
    path = ./unused.inc
''')
    source_metadata = config.read_bytes()
    source_config = git(workspace, "config", "--get-all", "reports.tier").splitlines()
    assert source_config == ["included", "local middle", "included"]
    assert git(workspace, "config", "--get", "reports.rate").strip() == "3"

    program = """
import json
import subprocess
import sys
from pathlib import Path

def solve(value):
    rate = subprocess.check_output(
        ["git", "config", "--get", "reports.rate"], cwd=Path(__file__).parent, text=True,
    )
    return value + int(rate)

if __name__ == "__main__":
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
"""
    observed = []

    async def evaluate(candidate, inputs):
        root = candidate.parent
        head = git(root, "symbolic-ref", "HEAD").strip()
        order = git(root, "config", "--get-all", "reports.tier").splitlines()
        original = git(root, "config", "--get", "reports.branch").strip()
        git(root, "symbolic-ref", "HEAD", "refs/heads/alternate")
        try:
            alternate = git(root, "config", "--get", "reports.branch").strip()
        finally:
            git(root, "symbolic-ref", "HEAD", head)
        observed.append((order, original, alternate))
        return [{"ok": True, "output": output} for output in await execute(candidate, inputs, workspace)]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Add the configured rate.", function_name="solve",
        workspace=workspace, oracle=lambda value: value + 3, evaluate=evaluate, random_inputs=lambda *_: [1, 2],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[program]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert observed == [(source_config, "current", "alternate")] * 2
    assert result.output["promotions"] == 1
    assert config.read_bytes() == source_metadata
    assert git(workspace, "symbolic-ref", "--short", "HEAD").strip() == branch


@pytest.mark.parametrize("layout", ["ordinary", "linked"])
@pytest.mark.parametrize("metadata", ["split-index", "shallow"])
async def test_reconstruct_holds_git_view_during_source_updates(tmp_path: Path, layout: str, metadata: str) -> None:
    origin = make_repo(tmp_path / "origin")
    (origin / "initial.txt").write_text("recent\n", encoding="utf-8")
    git(origin, "add", "initial.txt")
    git(origin, "-c", "commit.gpgsign=false", "commit", "-qm", "Update inventory")
    repository = origin
    if metadata == "shallow":
        repository = tmp_path / "shallow"
        git(tmp_path, "-c", "protocol.file.allow=always", "clone", "-q", "--depth=1",
            origin.as_uri(), str(repository))
    workspace = repository
    if layout == "linked":
        workspace = tmp_path / "linked checkout"
        git(repository, "worktree", "add", "-q", "--detach", str(workspace))
    if metadata == "split-index":
        (workspace / "initial.txt").write_text("staged\n", encoding="utf-8")
        git(workspace, "add", "initial.txt")
        git(workspace, "update-index", "--split-index")
        shared = Path(git(workspace, "rev-parse", "--path-format=absolute", "--shared-index-path").strip())
        assert shared.is_file()

    def state(root):
        if metadata == "split-index":
            return git(root, "show", ":initial.txt").strip(), "published.txt" in git(root, "ls-files").splitlines()
        return (
            git(root, "rev-list", "--count", "HEAD").strip(),
            git(root, "rev-parse", "--is-shallow-repository").strip(),
        )

    observed = []

    async def evaluate(candidate, inputs):
        before = state(candidate.parent)
        if not observed:
            if metadata == "split-index":
                git(workspace, "update-index", "--no-split-index")
                os.utime(shared, (0, 0))
                (workspace / "published.txt").write_text("new source entry\n", encoding="utf-8")
                git(workspace, "add", "published.txt")
                git(workspace, "-c", "splitIndex.sharedIndexExpire=now", "update-index", "--split-index")
                assert not shared.exists()
            else:
                git(workspace, "-c", "protocol.file.allow=always", "fetch", "-q", "--unshallow")
        observed.append((before, state(candidate.parent)))
        return [{"ok": True, "output": output} for output in await execute(candidate, inputs, workspace)]

    task = ReconstructionTask(
        input_type="list of integers", input_constraints="Sum the integers.", function_name="solve",
        workspace=workspace, oracle=sum, evaluate=evaluate, random_inputs=lambda *_: [[1, 2], [4, 5]],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(), budget=60_000, limit_mode="explicit", trace=False,
    )
    original, updated = (("staged", False), ("staged", True)) if metadata == "split-index" else (
        ("1", "true"), ("2", "false"),
    )
    print(json.dumps({"layout": layout, "metadata": metadata, "observed": observed, "source": state(workspace)}))
    assert result.ok, result.reason
    assert observed == [(original, original), (updated, updated)]
    assert state(workspace) == updated
    assert result.output["promotions"] == 1


def test_reconstruct_projects_a_chain_of_git_alternates_at_the_supported_depth(tmp_path: Path) -> None:
    workspace = make_repo(tmp_path / 'Inventory "\u6e90"')
    for depth in range(6):
        previous = workspace
        workspace = tmp_path / f"shared {depth}"
        git(previous, "clone", "--quiet", "--shared", str(previous), str(workspace))
        objects = workspace / ".git" / "objects"
        (objects / "info" / "alternates").write_text(
            os.path.relpath(previous / ".git" / "objects", objects) + "\n", encoding="utf-8",
        )
    assert git(workspace, "cat-file", "-t", "HEAD") == "commit\n"
    archive = tmp_path / "archive.py"
    archive.write_text(SOURCE, encoding="utf-8")
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    with module._evaluation_directory(archive, workspace / "candidate.py", workspace) as candidate:
        lookup = subprocess.run(
            ["git", "-C", str(candidate.parent), "cat-file", "-t", "HEAD"], text=True, capture_output=True,
        )
        assert (lookup.returncode, lookup.stdout, lookup.stderr) == (0, "commit\n", "")
        assert git(candidate.parent, "show", "HEAD:initial.txt") == "initial\n"


@pytest.mark.parametrize(
    "case", ["large_int", "rounded_int", "declared_encoding", "invalid_encoding", "non_text_codec"],
)
async def test_reconstruct_scores_python_candidate_and_recovers(tmp_path: Path, case: str) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    candidate = tmp_path / "candidate.py"
    latin1_program = SOURCE.replace('return sum(items)', 'return f"café {sum(items)}"')
    precise_program = SOURCE.replace('return sum(items)', 'return sum(items) / 2')
    original_bytes = None

    if case == "large_int":
        programs = (SOURCE.replace('return sum(items)', 'return 10**400'), precise_program)

        def oracle(items):
            return sum(items) / 2
    elif case == "rounded_int":
        programs = (
            SOURCE.replace("return sum(items)", "return sum(items) * 10**16 + 1"),
            SOURCE.replace("return sum(items)", "return float(sum(items) * 10**16)"),
        )

        def oracle(items):
            return float(sum(items) * 10**16)
    elif case == "declared_encoding":
        original_bytes = ("# coding: latin-1\n" + latin1_program).encode("latin-1")
        candidate.write_bytes(original_bytes)
        programs = (None,)

        def oracle(items):
            return f"café {sum(items)}"
    else:
        invalid_source = (latin1_program.encode("latin-1") if case == "invalid_encoding"
                          else b"# coding: base64\n" + SOURCE.encode("ascii"))
        candidate.write_bytes(invalid_source)
        programs = (None, SOURCE)
        oracle = sum

    async def evaluate(staged, samples):
        try:
            outputs = await execute(staged, samples, tmp_path)
        except AssertionError as error:
            assert case in {"invalid_encoding", "non_text_codec"} and "SyntaxError" in str(error)
            return [{"ok": False, "error": str(error)} for _ in samples]
        return [{"ok": True, "output": value} for value in outputs]

    task = ReconstructionTask(
        input_type="list of integers", input_constraints="Any list of integers.",
        function_name="solve", workspace=tmp_path, oracle=oracle, evaluate=evaluate,
        random_inputs=lambda count, exclude: [[1, 3], [3, 5]], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct",
        {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 2},
        llm=Model(sources=programs), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    accepted_round = 1 if case == "declared_encoding" else 2
    assert result.output["iterations"] == accepted_round
    assert result.output["promotions"] == 1
    assert result.output["final_program"] == f"iter_{accepted_round:03d}.py"
    assert [event["passed"] for event in result.output["events"] if "passed" in event] == (
        [2] if accepted_round == 1 else [0, 2]
    )
    assert await execute(candidate, [[7, 11]], tmp_path) == [oracle([7, 11])]
    if original_bytes is not None:
        assert candidate.read_bytes() == original_bytes


async def test_reconstruct_evaluation_preserves_plugin_discovery(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "__init__.py").write_text(
        """from importlib import import_module
from pkgutil import iter_modules

def apply_plugins(value):
    for plugin in iter_modules(__path__, prefix=__name__ + "."):
        value = import_module(plugin.name).adjust(value)
    return value
""", encoding="utf-8",
    )
    entry = """
if __name__ == "__main__":
    import json, sys
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
"""
    correct = """from . import apply_plugins

def adjust(value):
    return value + 1

def solve(value):
    return apply_plugins(value)
""" + entry
    fallback = """def adjust(value):
    return value + 1 if value >= 0 else value

solve = adjust
""" + entry
    filename = "plugins/greeting.py"

    async def evaluate(candidate, inputs):
        outputs = await execute(candidate, inputs, tmp_path, as_module=True)
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=tmp_path, candidate_file=filename, oracle=lambda value: value + 1,
        evaluate=evaluate, random_inputs=lambda count, exclude: [1, 2],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct",
        {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 2},
        llm=Model(filename, [correct, fallback]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert await execute(tmp_path / filename, [-5, 12], tmp_path, as_module=True) == [-4, 13]
    assert result.output["iterations"] == 1 and result.output["promotions"] == 1
    assert (tmp_path / filename).read_text(encoding="utf-8") == correct
    assert not list(tmp_path.glob("_oc_evaluate_*"))


async def test_reconstruct_preserves_git_precomposed_resource(tmp_path: Path) -> None:
    decomposed = "e\u0301tat.txt"
    composed = "\u00e9tat.txt"
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "core.precomposeunicode", "true")
    (tmp_path / decomposed).write_text("inventory\n", encoding="utf-8")
    git(tmp_path, "add", "--", decomposed)
    git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Add inventory resource")
    indexed = git(tmp_path, "ls-files", "--cached", "-z").removesuffix("\0")
    actual = next(entry.name for entry in tmp_path.iterdir() if entry.suffix == ".txt")
    if sys.platform == "darwin" and (tmp_path / composed).exists():
        assert indexed == composed and actual != indexed
    assert (tmp_path / actual).samefile(tmp_path / indexed)
    (tmp_path / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    source = f'''import json
import subprocess
import sys
from pathlib import Path

def solve(value):
    root = Path(__file__).resolve().parent
    status = subprocess.check_output(
        ["git", "--no-optional-locks", "status", "--porcelain", "--", {indexed!r}], cwd=root, text=True,
    )
    assert not status, status
    return f"{{(root / {indexed!r}).read_text().strip()}} {{value}}"

if __name__ == "__main__":
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
'''
    calls = []

    async def evaluate(candidate, inputs):
        assert stat.S_ISREG(candidate.with_name(actual).lstat().st_mode)
        assert candidate.with_name("untracked.txt").is_symlink()
        values = await execute(candidate, inputs, tmp_path)
        calls.append(values)
        return [{"ok": True, "output": value} for value in values]

    task = ReconstructionTask(
        input_type="text", input_constraints="A label.", function_name="solve", workspace=tmp_path,
        oracle=lambda label: f"inventory {label}", evaluate=evaluate,
        random_inputs=lambda *_: ["east", "west"], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[source]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert calls == [["inventory east", "inventory west"]] * 2
    assert result.tokens == 12 and result.output["final_program"] == "iter_001.py"
    assert await execute(tmp_path / "candidate.py", ["north"], tmp_path) == ["inventory north"]


def test_reconstruct_keeps_distinct_git_case_entries(tmp_path: Path) -> None:
    tracked = tmp_path / "resource.txt"
    untracked = tmp_path / "RESOURCE.txt"
    tracked.write_text("inventory\n", encoding="utf-8")
    if untracked.exists():
        pytest.skip("requires case-sensitive directory entries")
    os.link(tracked, untracked)
    assert untracked.samefile(tracked)
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "core.ignorecase", "false")
    git(tmp_path, "add", "--", tracked.name)
    assert git(tmp_path, "ls-files", "--cached", "-z") == tracked.name + "\0"
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    program = tmp_path / "candidate.py"
    program.write_text(SOURCE, encoding="utf-8")
    archives = tmp_path / ".oc_candidates"
    archives.mkdir()
    archive = module._archive_candidate(program, archives, 1)
    with module._evaluation_directory(archive, program, tmp_path) as candidate:
        staged_tracked = candidate.with_name(tracked.name)
        staged_untracked = candidate.with_name(untracked.name)
        assert stat.S_ISREG(staged_tracked.lstat().st_mode)
        assert staged_untracked.is_symlink()
        assert staged_untracked.read_bytes() == staged_tracked.read_bytes() == b"inventory\n"


@pytest.mark.parametrize("layout", ["repository", "linked-worktree", "submodule", "shared-objects"])
async def test_reconstruct_keeps_tracked_mutations_and_git_objects_in_evaluation(tmp_path: Path, layout: str) -> None:
    origin = make_repo(tmp_path / "origin")
    workspace = origin
    if layout == "linked-worktree":
        workspace = tmp_path / "linked"
        git(origin, "worktree", "add", "-qb", "rates", str(workspace))
    elif layout == "submodule":
        parent = make_repo(tmp_path / "parent")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(origin), "inventory")
        workspace = parent / "inventory"
    elif layout == "shared-objects":
        workspace = tmp_path / "shared"
        git(origin, "clone", "--quiet", "--shared", str(origin), str(workspace))
        objects = workspace / ".git" / "objects"
        alternate = os.path.relpath(origin / ".git" / "objects", objects)
        (objects / "info" / "alternates").write_text(alternate + "\n")

    resource = workspace / "initial.txt"
    alias = resource.with_name("rate-alias.txt")
    os.link(resource, alias)
    git(workspace, "add", "--", alias.name)
    index = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    index_before = index.read_bytes()
    staged_objects = []
    observations = []
    program = """import json
import sys
from pathlib import Path

rate = Path(__file__).with_name("initial.txt").read_text().strip()
print(json.dumps([f"{rate} {value}" for value in json.loads(sys.argv[1])]))
"""

    async def evaluate(candidate, inputs):
        root = candidate.parent
        temporary_rate = root / resource.name
        observations.append(await execute(candidate, inputs, workspace))
        temporary_rate.write_text(f"temporary rate {len(observations)}\n", encoding="utf-8")
        assert temporary_rate.samefile(root / alias.name)
        git(root, "add", "--", resource.name)
        assert git(root, "show", f":{resource.name}") == temporary_rate.read_text()
        staged_objects.append(git(root, "rev-parse", f":{resource.name}").strip())
        return [{"ok": True, "output": value} for value in observations[-1]]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=workspace, oracle=lambda value: f"initial {value}", evaluate=evaluate,
        random_inputs=lambda *_: [4, 8], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[program]), budget=60_000, limit_mode="explicit", trace=False,
    )

    assert result.ok, result.reason
    assert observations == [["initial 4", "initial 8"]] * 2
    assert resource.read_text() == alias.read_text() == "initial\n"
    assert index.read_bytes() == index_before
    assert git(workspace, "show", f":{resource.name}") == "initial\n"
    for object_id in staged_objects:
        existing = subprocess.run(["git", "cat-file", "-e", object_id], cwd=workspace, capture_output=True)
        assert existing.returncode != 0
    assert result.output["promotions"] == 1


@pytest.mark.parametrize(
    ("archive_fallback", "tracked_project"),
    [(False, False), (True, False), (False, True)],
    ids=["workspace", "archive", "tracked-project"],
)
async def test_reconstruct_evaluation_preserves_recursive_resource_discovery(
    tmp_path: Path, monkeypatch, archive_fallback: bool, tracked_project: bool,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'inventory'\n", encoding="utf-8")
    batches = {"east": "E-123", "west": "W-456", "north": "N-789"}
    for name, batch in batches.items():
        folder = tmp_path / "inventory" / name
        folder.mkdir(parents=True)
        (folder / f"{name}.batch.json").write_text(json.dumps(batch), encoding="utf-8")
    if tracked_project:
        git(tmp_path, "init", "-q")
        git(tmp_path, "add", "pyproject.toml", "inventory")
        git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Add inventory fixtures")
    if archive_fallback:
        module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
        allocate = module._allocate_evaluation_directory

        def allocate_in_archive(parent):
            if parent == tmp_path:
                raise PermissionError(errno.EACCES, "staging directory creation denied")
            return allocate(parent)

        monkeypatch.setattr(module, "_allocate_evaluation_directory", allocate_in_archive)

    source = '''import json
import sys
from pathlib import Path

def solve(region):
    root = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
    batches = {path.stem: json.loads(path.read_text()) for path in root.rglob("*.batch.json")}
    return batches.get(region + ".batch", "unknown")

if __name__ == "__main__":
    print(json.dumps([solve(region) for region in json.loads(sys.argv[1])]))
'''
    if tracked_project:
        source = source.replace("import sys\n", "import sys\nimport subprocess\n").replace(
            "    batches = ",
            '    status = subprocess.check_output(\n'
            '        ["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain", "--",\n'
            '         "pyproject.toml", "inventory"], text=True,\n'
            '    ).strip()\n'
            '    if status:\n'
            '        return "project metadata changed: " + status\n'
            '    batches = ',
        )
    fallback = '''import json
import sys

def solve(region):
    return {"east": "E-123", "west": "W-456"}.get(region, "unknown")

if __name__ == "__main__":
    print(json.dumps([solve(region) for region in json.loads(sys.argv[1])]))
'''
    observed = []

    async def evaluate(candidate, inputs):
        values = await execute(candidate, inputs, tmp_path)
        observed.append(values)
        return [{"ok": True, "output": value} for value in values]

    task = ReconstructionTask(
        input_type="text", input_constraints="A region name.", function_name="solve", workspace=tmp_path,
        oracle=batches.__getitem__, evaluate=evaluate, random_inputs=lambda *_: ["east", "west"],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 2},
        llm=Model(sources=[source, fallback]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert await execute(tmp_path / "candidate.py", ["north"], tmp_path) == ["N-789"]
    assert observed == [["E-123", "W-456"]] * 2
    assert result.tokens == 12 and result.output["final_program"] == "iter_001.py"
    assert not list(tmp_path.rglob("_oc_evaluate_*"))


async def test_reconstruct_cancellation_during_evaluation_preparation_removes_stage(
    tmp_path: Path, monkeypatch,
) -> None:
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    allocate = module._allocate_evaluation_directory
    loop = asyncio.get_running_loop()
    allocated = asyncio.Event()
    finish_preparation = Event()
    spawn_paths = []

    def allocate_stage(parent):
        stage = allocate(parent)
        spawn_paths.extend(stage)
        loop.call_soon_threadsafe(allocated.set)
        assert finish_preparation.wait(10)
        return stage

    monkeypatch.setattr(module, "_allocate_evaluation_directory", allocate_stage)

    async def evaluate(candidate, inputs):
        pytest.fail("evaluation began after cancellation")

    task = ReconstructionTask(
        input_type="integer list", input_constraints="A list of integers.", function_name="solve",
        workspace=tmp_path, oracle=sum, evaluate=evaluate, random_inputs=lambda *_: [[1, 2], [2, 3]],
        tools=builtin_tools("file_write"),
    )
    run = asyncio.create_task(OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1},
        llm=Model(), budget=60_000, limit_mode="explicit", trace=False,
    ))
    try:
        await asyncio.wait_for(allocated.wait(), timeout=5)
        run.cancel()
    finally:
        finish_preparation.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert spawn_paths and all(not path.exists() for path in spawn_paths)
    assert not list((tmp_path / ".oc_candidates").iterdir())
    assert (tmp_path / "candidate.py").read_text(encoding="utf-8") == SOURCE
    assert await execute(tmp_path / "candidate.py", [[7, 11]], tmp_path) == [18]


@pytest.mark.parametrize("placement", ["workspace", "nested-fallback", "mixed-fallback"])
async def test_overlapping_reconstruct_evaluations_keep_test_discovery_in_one_checkout(
    tmp_path: Path, monkeypatch, placement: str,
) -> None:
    workspace = tmp_path / "workspace"
    tests = workspace / "tests"
    tests.mkdir(parents=True)
    (tests / "test_invoice_migration.py").write_text(
        """import json
import os
import runpy
import sqlite3


def test_invoice_migration():
    solve = runpy.run_path(os.environ["OC_TEST_CANDIDATE"])["solve"]
    inputs = json.loads(os.environ["OC_TEST_INPUTS"])
    with sqlite3.connect(os.environ["OC_TEST_DATABASE"]) as db:
        db.execute("CREATE TABLE invoices (total INTEGER)")
        db.executemany("INSERT INTO invoices VALUES (?)", [(solve(value),) for value in inputs])
""",
        encoding="utf-8",
    )
    first_staged = asyncio.Event()
    second_finished = asyncio.Event()
    receipts: dict[str, list[tuple[int, str]]] = {"first": [], "second": []}
    filenames = {name: Path(f"{name}.py") for name in receipts}
    if placement != "workspace":
        filenames = {"first": Path("balances/first.py"), "second": Path("invoices/second.py")}
        for filename in filenames.values():
            (workspace / filename.parent).mkdir()
        (workspace / "balances_alias").symlink_to("balances", target_is_directory=True)
        reconstruct_module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
        allocate = reconstruct_module._allocate_evaluation_directory
        denied = {workspace}
        if placement == "mixed-fallback":
            denied.add(workspace / "invoices")

        def allocate_allowed(parent):
            if parent in denied:
                raise PermissionError(errno.EACCES, "staging directory creation denied")
            return allocate(parent)

        monkeypatch.setattr(reconstruct_module, "_allocate_evaluation_directory", allocate_allowed)

    helpers = workspace / "_oc_evaluate_stage_helpers"
    helpers.mkdir()
    (helpers / "__init__.py").write_text("def invoice(value):\n    return value + 5\n", encoding="utf-8")
    program = "from _oc_evaluate_stage_helpers import invoice\n\ndef solve(value):\n    return invoice(value)\n"

    async def evaluate(label, candidate, inputs):
        if label == "first" and not receipts[label]:
            first_staged.set()
            await asyncio.wait_for(second_finished.wait(), timeout=35)
        database = tmp_path / f"{label}-{len(receipts[label])}.sqlite"
        root = (workspace if candidate.parent.name == ".oc_candidates"
                else candidate.parents[len(filenames[label].parts) - 1])
        if placement != "workspace":
            assert (root / "balances_alias").is_dir()
        runner = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "OC_TEST_CANDIDATE": str(candidate),
                "OC_TEST_INPUTS": json.dumps(inputs),
                "OC_TEST_DATABASE": str(database),
            },
        )
        try:
            stdout, _ = await asyncio.wait_for(runner.communicate(), timeout=10)
            report = stdout.decode()
        except asyncio.TimeoutError:
            if runner.returncode is None:
                runner.kill()
            await runner.communicate()
            report = "Pytest did not complete within the subprocess check window."
        receipts[label].append((runner.returncode, report))
        if runner.returncode:
            return [{"ok": False, "error": report} for _ in inputs]
        with closing(sqlite3.connect(database)) as connection:
            rows = connection.execute("SELECT total FROM invoices ORDER BY rowid")
            return [{"ok": True, "output": row[0]} for row in rows]

    async def run(label):
        filename = filenames[label].as_posix()

        async def verify(candidate, inputs):
            return await evaluate(label, candidate, inputs)

        task = ReconstructionTask(
            input_type="integer", input_constraints="Any integer.", function_name="solve", workspace=workspace,
            oracle=lambda value: value + 5, evaluate=verify, candidate_file=filename,
            random_inputs=lambda count, exclude: [1, 2], tools=builtin_tools("file_write"),
        )
        return await OpenCollab(workspace, model="scripted-local-model").workflow(
            "reconstruct",
            {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
            llm=Model(filename, [program]), budget=60_000, limit_mode="explicit", trace=False,
        )

    async def run_second():
        await asyncio.wait_for(first_staged.wait(), timeout=20)
        try:
            return await run("second")
        finally:
            second_finished.set()

    first, second = await asyncio.gather(run("first"), run_second())
    for result, label in ((first, "first"), (second, "second")):
        assert result.ok, result.reason
        assert len(receipts[label]) == 2
        for exit_code, report in receipts[label]:
            assert exit_code == 0, report
            assert "1 passed" in report, report
        assert result.output["final_score"] == 1.0
        assert (workspace / filenames[label]).read_text(encoding="utf-8") == program
    assert set(workspace.rglob("_oc_evaluate_*")) == {helpers}
    assert not list(workspace.rglob("._oc_evaluate_*.reconstruct-stage"))


@pytest.mark.parametrize(
    ("archive_fallback", "copy_files"),
    [(False, False), (True, False), (True, True)],
    ids=["workspace", "same-filesystem-fallback", "copy-fallback"],
)
async def test_reconstruct_preserves_dependency_git_metadata(tmp_path, monkeypatch, archive_fallback, copy_files):
    projects = tmp_path / "projects"
    projects.mkdir()
    external = projects / "external_rules"
    external.mkdir()
    (external / "rates.txt").write_text("1\n", encoding="utf-8")
    (external / "edition").mkdir()
    (projects / "current_catalog").symlink_to("external_rules/edition", target_is_directory=True)
    workspace = projects / "workspace"
    workspace.mkdir()
    if copy_files:
        alias = tmp_path / "workspace_link"
        alias.symlink_to(workspace, target_is_directory=True)
        workspace = alias
    package = workspace / "src" / "solver"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").touch()
    repository = make_repo(workspace / "inventory_rules")
    rules = repository / "rules.txt"
    rules.write_text("5\n", encoding="utf-8")
    rules.chmod(0o755)
    (repository / "current_rules.txt").symlink_to("./rules.txt")
    (workspace / "shared_rules.txt").write_text("2\n", encoding="utf-8")
    (repository / "shared_rules.txt").symlink_to("../shared_rules.txt")
    (repository / "external_rates.txt").symlink_to("../../external_rules/rates.txt")
    (repository / "catalog").symlink_to(external, target_is_directory=True)
    (repository / "published_rates.txt").symlink_to("../../current_catalog/../rates.txt")
    workspace_release = workspace / "workspace_release"
    (workspace_release / "edition").mkdir(parents=True)
    (workspace_release / "rates.txt").write_text("1\n", encoding="utf-8")
    (projects / "workspace_catalog").symlink_to(workspace_release / "edition", target_is_directory=True)
    (repository / "workspace_rates.txt").symlink_to("../../workspace_catalog/../rates.txt")
    package_release = repository / "releases"
    (package_release / "edition").mkdir(parents=True)
    (package_release / "rates.txt").write_text("1\n", encoding="utf-8")
    (repository / "active_edition").symlink_to("releases/edition", target_is_directory=True)
    (repository / "package_rates.txt").symlink_to("active_edition/../rates.txt")
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "Record inventory rules")
    git(repository, "-c", "tag.gpgsign=false", "tag", "v1.2.3")

    reconstruct_module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    allocate = reconstruct_module._allocate_evaluation_directory

    def allocate_allowed(parent):
        if archive_fallback and parent == workspace:
            raise PermissionError(errno.EACCES, "staging directory creation denied")
        return allocate(parent)

    monkeypatch.setattr(reconstruct_module, "_allocate_evaluation_directory", allocate_allowed)
    if copy_files:
        link = os.link

        def cross_device(source, destination, *args, **kwargs):
            if "dependencies" in Path(destination).parts:
                raise OSError(errno.EXDEV, "source and stage use different filesystems")
            return link(source, destination, *args, **kwargs)

        monkeypatch.setattr(os, "link", cross_device)

    filename = "src/solver/candidate.py"
    program = """import json, subprocess, sys
from pathlib import Path

def solve(value):
    repository = Path.cwd() / "inventory_rules"
    tag = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(repository), "describe", "--tags", "--dirty"],
        text=True,
    ).strip()
    adjustment = sum(int((repository / name).read_text()) for name in (
        "current_rules.txt", "shared_rules.txt", "external_rates.txt", "catalog/rates.txt", "published_rates.txt",
        "workspace_rates.txt", "package_rates.txt",
    ))
    return [value + adjustment, tag]

if __name__ == "__main__":
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
"""

    async def evaluate(candidate, inputs):
        staged = candidate.parents[2]
        outputs = await execute(candidate, inputs, staged, as_module=True)
        dependency = staged / repository.name
        assert git(dependency, "--no-optional-locks", "status", "--porcelain") == ""
        assert (dependency / "rules.txt").stat().st_mode & 0o777 == 0o755
        assert os.readlink(dependency / "current_rules.txt") == "./rules.txt"
        assert (dependency / "shared_rules.txt").readlink() == Path("../shared_rules.txt")
        assert (dependency / "external_rates.txt").readlink() == Path("../../external_rules/rates.txt")
        assert (dependency / "catalog").readlink() == external
        assert (dependency / "published_rates.txt").readlink() == Path("../../current_catalog/../rates.txt")
        assert (dependency / "workspace_rates.txt").readlink() == Path("../../workspace_catalog/../rates.txt")
        assert (dependency / "package_rates.txt").readlink() == Path("active_edition/../rates.txt")
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve", workspace=workspace,
        oracle=lambda value: [value + 12, "v1.2.3"], evaluate=evaluate, candidate_file=filename,
        random_inputs=lambda count, exclude: [1, 2], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct",
        {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(filename, [program]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert result.output["promotions"] == 1
    assert git(repository, "--no-optional-locks", "status", "--porcelain") == ""
    assert await execute(workspace / filename, [9], workspace, as_module=True) == [[21, "v1.2.3"]]


@pytest.mark.parametrize("layout", ["repository", "worktree", "submodule"])
@pytest.mark.parametrize("packed", [False, True], ids=["loose-refs", "packed-refs"])
def test_reconstruct_preserves_the_git_revision_during_evaluation(tmp_path: Path, layout: str, packed: bool) -> None:
    repository = make_repo(tmp_path / "repository")
    git(repository, "-c", "tag.gpgsign=false", "tag", "v1")
    workspace = repository
    if layout == "worktree":
        workspace = tmp_path / "linked"
        git(repository, "worktree", "add", "-b", "inventory", str(workspace))
    elif layout == "submodule":
        parent = make_repo(tmp_path / "parent")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(repository), "inventory")
        workspace = parent / "inventory"
        git(workspace, "switch", "-c", "regional")
    if packed:
        git(workspace, "pack-refs", "--all")
    git(workspace, "reset", "--soft", "HEAD")

    candidate = workspace / "candidate.py"
    candidate.write_text(SOURCE, encoding="utf-8")
    candidates = workspace / ".oc_candidates"
    candidates.mkdir()
    archive = candidates / "iter_001.py"
    archive.write_bytes(candidate.read_bytes())
    branch = git(workspace, "branch", "--show-current")
    stage = importlib.import_module("opencollab.builtin_workflows.reconstruct")._evaluation_directory

    with stage(archive, candidate, workspace) as staged:
        assert git(staged.parent, "branch", "--show-current") == branch
        assert git(staged.parent, "--no-optional-locks", "describe", "--tags", "--dirty").strip() == "v1"
        revision = git(staged.parent, "rev-parse", "HEAD")
        assert git(staged.parent, "reflog", "-1", "--format=%H", "HEAD") == revision
        assert git(staged.parent, "rev-parse", "ORIG_HEAD") == revision
        git(
            workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Release regional inventory",
        )
        git(workspace, "-c", "tag.gpgsign=false", "tag", "v2")
        git(workspace, "reset", "--soft", "HEAD")
        assert git(workspace, "describe", "--tags").strip() == "v2"
        assert git(workspace, "rev-parse", "ORIG_HEAD") != revision
        assert git(staged.parent, "--no-optional-locks", "describe", "--tags", "--dirty").strip() == "v1"
        assert git(staged.parent, "reflog", "-1", "--format=%H", "HEAD") == revision
        assert git(staged.parent, "rev-parse", "ORIG_HEAD") == revision

    with stage(archive, candidate, workspace) as staged:
        assert git(staged.parent, "--no-optional-locks", "describe", "--tags", "--dirty").strip() == "v2"


@pytest.mark.parametrize("layout", ["repository", "worktree", "submodule", "nested-submodule"])
async def test_reconstruct_evaluation_resolves_linked_git_metadata(tmp_path: Path, layout: str) -> None:
    repository = make_repo(tmp_path / "repository")
    git(repository, "-c", "tag.gpgsign=false", "tag", "v1.2.3")
    workspace = checkout = repository
    if layout == "worktree":
        workspace = checkout = tmp_path / "linked"
        git(repository, "worktree", "add", "--detach", str(workspace))
    elif layout in {"submodule", "nested-submodule"}:
        parent = make_repo(tmp_path / "parent")
        git(parent, "-c", "tag.gpgsign=false", "tag", "v9.0.0")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(repository), "inventory")
        checkout = parent / "inventory"
        workspace = parent if layout == "nested-submodule" else checkout
        assert (checkout / ".git").read_text(encoding="utf-8").startswith("gitdir: ../")
    marker = checkout / ".git"
    original = marker.read_bytes() if marker.is_file() else None
    live_gitdir = Path(git(checkout, "rev-parse", "--absolute-git-dir").strip())
    live_index = live_gitdir / "index"
    original_index = live_index.read_bytes()
    filename = (checkout / "version_report.py").relative_to(workspace).as_posix()
    labels = {"apple": "Apple", "pear": "Pear", "plum": "Plum"}
    label_data = json.dumps(labels)
    label_file = "labels.json"
    if layout in {"submodule", "nested-submodule"}:
        label_file = "regional-labels.json"
        config = checkout.parent / "labels.cfg"
        config.write_text(f"[reports]\n\tlabelFile = {label_file}\n", encoding="utf-8")
        gitdir = Path(git(checkout, "rev-parse", "--absolute-git-dir").strip())
        git(checkout, "config", "include.path", os.path.relpath(config, gitdir))
    git_source = """
import json
import subprocess
import sys
from pathlib import Path

def report(value):
    working_directory = Path(__file__).absolute().parent
    checkout = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], cwd=working_directory, text=True
    ).strip()
    configured_file = subprocess.run(
        ["git", "config", "--get", "reports.labelFile"],
        cwd=working_directory, capture_output=True, text=True,
    ).stdout.strip()
    labels = json.loads((Path(checkout) / (configured_file or "labels.json")).read_text())
    version = subprocess.check_output(
        ["git", "describe", "--tags", "--exact-match"], cwd=working_directory, text=True
    ).strip()
    return f"{labels[value]} [{version}]"

if __name__ == "__main__":
    print(json.dumps([report(value) for value in json.loads(sys.argv[1])]))
"""
    observed = []

    async def evaluate(candidate, inputs):
        staged = candidate.parent
        staged_marker = staged / ".git"
        assert staged_marker.is_dir() == marker.is_dir()
        staged_gitdir = Path(git(staged, "rev-parse", "--absolute-git-dir").strip())
        assert not (staged_gitdir / "index").samefile(live_index)
        assert git(staged, "status", "--porcelain", "--untracked-files=no") == ""
        candidate.with_name(label_file).write_text(label_data, encoding="utf-8")
        git(staged, "add", "--", label_file)
        assert git(staged, "diff", "--cached", "--name-only").splitlines() == [label_file]
        assert live_index.read_bytes() == original_index
        output = await execute(candidate, inputs, workspace)
        observed.append(output)
        return [{"ok": True, "output": value} for value in output]

    task = ReconstructionTask(
        input_type="text", input_constraints="Any label.", function_name="report",
        candidate_file=filename, workspace=workspace, oracle=lambda label: f"{labels[label]} [v1.2.3]",
        evaluate=evaluate, random_inputs=lambda *_: ["apple", "pear"], tools=builtin_tools("file_write"),
    )
    live_lock = live_gitdir / "index.lock"
    live_lock.write_text("Reserved by the source checkout\n", encoding="utf-8")
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(filename, [git_source]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert result.tokens == 12 and result.output["promotions"] == 1
    assert result.output["final_program"] == "iter_001.py"
    assert observed == [["Apple [v1.2.3]", "Pear [v1.2.3]"]] * 2
    assert live_index.read_bytes() == original_index
    assert live_lock.read_text(encoding="utf-8") == "Reserved by the source checkout\n"
    live_lock.unlink()
    assert not (checkout / label_file).exists()
    (checkout / label_file).write_text(label_data, encoding="utf-8")
    assert await execute(workspace / filename, ["plum"], workspace) == ["Plum [v1.2.3]"]
    assert (marker.read_bytes() if marker.is_file() else None) == original
    assert not list(workspace.rglob("_oc_evaluate_*"))


@pytest.mark.parametrize("linked", [False, True], ids=["ordinary", "linked"])
@pytest.mark.parametrize("update", ["candidate", "source"])
async def test_reconstruct_evaluation_isolates_sparse_checkout(tmp_path: Path, linked: bool, update: str) -> None:
    repository = make_repo(tmp_path / "repository")
    for folder in ("visible", "hidden", "spare"):
        directory = repository / folder
        directory.mkdir()
        (directory / "value.txt").write_text(f"{folder}\n", encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "Add inventory")
    info = repository / ".git" / "info"
    (info / "exclude").write_text("local-report.txt\n", encoding="utf-8")
    (info / "attributes").write_text("*.txt inventory\n", encoding="utf-8")

    workspace = repository
    if linked:
        git(repository, "sparse-checkout", "set", "--cone", "--sparse-index", "spare")
        workspace = tmp_path / "linked"
        git(repository, "worktree", "add", "--no-checkout", "--detach", str(workspace))
    git(workspace, "sparse-checkout", "set", "--cone", "--sparse-index", "visible")
    git(workspace, "checkout", "--force", "HEAD")
    patterns = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout").strip())
    index = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    original_patterns = patterns.read_bytes()
    original_index = index.read_bytes()
    lock = patterns.with_suffix(".lock")
    if update == "candidate":
        lock.write_bytes(b"Uncommitted source patterns\n")

    def sparse_view(checkout: Path) -> tuple[list[str], bool]:
        return git(checkout, "sparse-checkout", "list").splitlines(), (checkout / "hidden" / "value.txt").is_file()

    observed = []

    async def evaluate(candidate, inputs):
        staged = candidate.parent
        assert git(staged, "check-ignore", "local-report.txt").strip() == "local-report.txt"
        attribute = git(staged, "check-attr", "inventory", "visible/value.txt")
        assert attribute.strip() == "visible/value.txt: inventory: set"
        before = sparse_view(staged)
        if update == "candidate":
            git(staged, "sparse-checkout", "add", "hidden")
        elif not observed:
            git(workspace, "sparse-checkout", "add", "hidden")
        observed.append((before, sparse_view(staged)))
        return [{"ok": True, "output": output} for output in await execute(candidate, inputs, workspace)]

    task = ReconstructionTask(
        input_type="list of integers", input_constraints="Sum the integers.", function_name="solve",
        workspace=workspace, oracle=sum, evaluate=evaluate, random_inputs=lambda *_: [[1, 2], [4, 5]],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert result.output["promotions"] == 1
    initial = (["visible"], False)
    expanded = (["hidden", "visible"], True)
    if update == "candidate":
        assert observed == [(initial, expanded)] * 2
        assert sparse_view(workspace) == initial
        assert patterns.read_bytes() == original_patterns
        assert index.read_bytes() == original_index
        assert lock.read_bytes() == b"Uncommitted source patterns\n"
    else:
        assert observed == [(initial, initial), (expanded, expanded)]
        assert sparse_view(workspace) == expanded
    if linked:
        assert git(repository, "sparse-checkout", "list").strip() == "spare"


@pytest.mark.parametrize("layout", ["checkout", "split-worktree", "nested-submodule"])
def test_reconstruct_refreshes_private_sparse_checkout_stats(tmp_path, monkeypatch, layout) -> None:
    repository = make_repo(tmp_path / "repository")
    (repository / ".gitattributes").write_text("hidden/filtered.txt filter=fixture\nhidden/unset.txt -filter\n")
    for name, content in (
        ("visible/value.txt", "17"), ("hidden/clean.txt", "31"), ("hidden/edited.txt", "41"),
        ("hidden/filtered.txt", "61"), ("hidden/unset.txt", "71"),
    ):
        path = repository / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(content)
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "Record rates")
    workspace = checkout = repository
    shared_index = None
    if layout == "split-worktree":
        workspace = checkout = tmp_path / "linked"
        git(repository, "worktree", "add", "--detach", str(checkout))
        git(checkout, "update-index", "--split-index")
        shared_index = checkout / git(checkout, "rev-parse", "--shared-index-path").strip()
    elif layout == "nested-submodule":
        workspace = make_repo(tmp_path / "parent")
        git(workspace, "-c", "protocol.file.allow=always", "submodule", "add", str(repository), "nested")
        checkout = workspace / "nested"
    index = Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    edited = checkout / "hidden/edited.txt"
    os.utime(edited, (1000, 1000))
    visible = checkout / "visible/value.txt"
    visible.write_text("18")
    git(checkout, "add", "visible/value.txt")
    git(checkout, "update-index", "--refresh")
    visible.write_text("17")
    before = edited.stat()
    edited.write_text("51")
    os.utime(edited, ns=(before.st_atime_ns, before.st_mtime_ns))
    original_index = index.read_bytes()
    if shared_index is not None:
        os.utime(shared_index, (1000, 1000))
        shared_before = shared_index.stat()

    log = tmp_path / "git-programs.log"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name, body in (("fsmonitor", ""), ("clean", "cat\n"), ("post-index-change", "")):
        program = hooks / name
        program.write_text(f"#!/bin/sh\nprintf '%s\\n' {name} >> {shlex.quote(str(log))}\n" + body)
        program.chmod(0o755)
    git(checkout, "config", "filter.fixture.clean", shlex.quote(str(hooks / "clean")))
    git(checkout, "config", "core.hooksPath", str(hooks))
    git(checkout, "config", "core.fsmonitor", str(hooks / "fsmonitor"))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    archive = tmp_path / "archive.py"
    archive.write_text(SOURCE)
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    with module._evaluation_directory(archive, workspace / "candidate.py", workspace) as candidate:
        staged = candidate.parent / checkout.relative_to(workspace)
        assert not log.exists()
        assert git(staged, "show", ":visible/value.txt").strip() == "18"
        git(staged, "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
            "sparse-checkout", "set", "--cone", "visible")
        assert (staged / "visible/value.txt").read_text() == "17"
        assert not (staged / "hidden/clean.txt").exists()
        assert not (staged / "hidden/unset.txt").exists()
        assert (staged / "hidden/edited.txt").read_text() == "51"
    assert index.read_bytes() == original_index
    assert (checkout / "hidden/clean.txt").read_text() == "31"
    assert edited.read_text() == "51"
    if shared_index is not None:
        assert shared_index.stat().st_mtime_ns == shared_before.st_mtime_ns


@pytest.mark.parametrize("linked", [False, True], ids=["ordinary", "linked"])
def test_reconstruct_preserves_optional_git_excludes(tmp_path: Path, linked: bool) -> None:
    repository = make_repo(tmp_path / "repository")
    workspace = repository
    if linked:
        workspace = tmp_path / "linked"
        git(repository, "worktree", "add", "--detach", str(workspace))
    git(workspace, "sparse-checkout", "set", "--cone", "--sparse-index", "visible")
    exclude = repository / ".git" / "info" / "exclude"
    exclude.unlink()
    exclude.symlink_to("../local-excludes")
    archive = tmp_path / "archive.py"
    archive.write_text(SOURCE, encoding="utf-8")

    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    with module._evaluation_directory(archive, workspace / "candidate.py", workspace) as staged:
        checkout = staged.parent
        (checkout / "local-report.txt").touch()
        assert "?? local-report.txt" in git(checkout, "status", "--porcelain").splitlines()
        (repository / ".git" / "local-excludes").write_text("local-report.txt\n", encoding="utf-8")
        assert git(checkout, "check-ignore", "local-report.txt").strip() == "local-report.txt"


@pytest.mark.parametrize("archive_fallback", [False, True], ids=["workspace", "archive"])
@pytest.mark.parametrize("auto_launch", [False, True], ids=["canonical", "automatic"])
async def test_reconstruct_evaluates_archived_source_with_canonical_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_fallback: bool, auto_launch: bool,
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    source_directory = tmp_path if auto_launch else tmp_path / "src"
    package = source_directory / "catalog" / "pricing"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").write_text(
        """from dataclasses import dataclass
from importlib.resources import files

RATE = int(files(__name__).joinpath("rate.txt").read_text(encoding="utf-8"))

@dataclass(frozen=True)
class Offer:
    units: int
""", encoding="utf-8",
    )
    (package / "validator.py").write_text(
        """from . import Offer, RATE

def value_with_rate(offer):
    assert isinstance(offer, Offer)
    return offer.units + RATE
""", encoding="utf-8",
    )
    (package / "rate.txt").write_text("3\n", encoding="utf-8")
    entry = """
if __name__ == "__main__":
    import json, sys
    print(json.dumps([solve(value) for value in json.loads(sys.argv[1])]))
"""
    correct = """from . import Offer
from catalog.pricing.validator import value_with_rate

def solve(value):
    return value_with_rate(Offer(value))
""" + entry
    wrong = "def solve(value):\n    return value - 3\n" + entry
    delivered = package / "offer.py"
    filename = delivered.relative_to(tmp_path).as_posix()
    module_path = delivered.relative_to(source_directory)
    if archive_fallback:
        reconstruct_module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
        allocate = reconstruct_module._allocate_evaluation_directory

        def make_evaluation_directory(parent):
            if parent in {tmp_path, package}:
                raise PermissionError(errno.EACCES, "staging directory creation denied")
            return allocate(parent)

        monkeypatch.setattr(reconstruct_module, "_allocate_evaluation_directory", make_evaluation_directory)
    reevaluated = []

    async def evaluate(candidate, inputs):
        if archive_fallback:
            assert candidate.is_relative_to(tmp_path / ".oc_candidates")
        import_root = candidate.parents[len(module_path.parts) - 1]
        if auto_launch and all(
            part.isidentifier() for part in candidate.relative_to(tmp_path).with_suffix("").parts
        ):
            import_root = tmp_path
        outputs = await execute(candidate, inputs, import_root, as_module=True)
        if candidate.read_text(encoding="utf-8") == correct and delivered.read_text(encoding="utf-8") == wrong:
            reevaluated.append(outputs)
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=tmp_path, candidate_file=filename, oracle=lambda value: value + 3,
        evaluate=evaluate, random_inputs=lambda count, exclude: [1, 2] if not exclude else [3, 4, 5],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(tmp_path, model="scripted-local-model").workflow(
        "reconstruct",
        {"task": register_task(task), "random_share": 1, "batch_step": 1, "early_stop": 2, "max_iterations": 2},
        llm=Model(filename, [correct, wrong]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert result.output["iterations"] == 2 and result.output["promotions"] == 1
    assert reevaluated == [[4, 5, 6, 7, 8]]
    assert delivered.read_text(encoding="utf-8") == correct
    assert await execute(delivered, [-5, 12], source_directory, as_module=True) == [-2, 15]
    assert not list(tmp_path.rglob("_oc_evaluate_*"))


@pytest.mark.parametrize("stale_seconds", [0, 2], ids=["matching-header", "invalid-header"])
async def test_reconstruct_evaluation_uses_its_own_bytecode_cache(tmp_path: Path, stale_seconds: int) -> None:
    workspace = tmp_path / "workspace"
    package = workspace / "plugins"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    filename = "plugins/candidate.py"
    source = "def solve(value):\n    return value + 3\n"
    stale_source = tmp_path / "previous.py"
    stale_source.write_text("def solve(value):\n    return value + 7\n", encoding="utf-8")
    cache_name = f"candidate.{sys.implementation.cache_tag}.pyc"
    source_cache = package / "__pycache__" / cache_name
    source_cache.parent.mkdir()
    observations = []
    script = (
        "import importlib, json, sys;"
        "module = importlib.import_module(sys.argv[1]);"
        "print(json.dumps([module.solve(value) for value in json.loads(sys.argv[2])]))"
    )

    async def evaluate(candidate, inputs):
        timestamp = candidate.stat().st_mtime_ns - stale_seconds * 1_000_000_000
        os.utime(stale_source, ns=(timestamp, timestamp))
        py_compile.compile(
            str(stale_source), cfile=str(source_cache), dfile=str(workspace / filename), doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        before = source_cache.read_bytes()
        module = ".".join(candidate.relative_to(workspace).with_suffix("").parts)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-E", "-c", script, module, json.dumps(inputs),
            cwd=workspace, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        outputs = json.loads(stdout)
        stage_cache = candidate.parent / "__pycache__" / cache_name
        observations.append((outputs, stage_cache, stage_cache.read_bytes() != before))
        assert source_cache.read_bytes() == before
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=workspace, candidate_file=filename, oracle=lambda value: value + 3,
        evaluate=evaluate, random_inputs=lambda count, exclude: [1, 2],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct",
        {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(filename, [source]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, result.reason
    assert [outputs for outputs, _, _ in observations] == [[4, 5], [4, 5]]
    assert all(distinct and not cache.exists() for _, cache, distinct in observations)
    assert result.output["promotions"] == 1


@pytest.mark.parametrize("linked", [False, True], ids=["ordinary", "linked-worktree"])
async def test_reconstruct_preserves_git_prefix_for_workspace_subdirectory(tmp_path: Path, linked: bool) -> None:
    checkout = make_repo(tmp_path / "checkout")
    configuration = checkout / "packages" / "invoice" / "src" / "rate_card"
    configuration.mkdir(parents=True)
    (configuration / "__init__.py").touch()
    (configuration / "rate.txt").write_text("7\n", encoding="utf-8")
    git(checkout, "add", "packages")
    git(checkout, "commit", "-qm", "Add rate card package")
    if linked:
        worktree = tmp_path / "linked"
        git(checkout, "worktree", "add", "-qb", "invoice-review", str(worktree))
        checkout = worktree
    workspace = checkout / "packages" / "invoice"
    filename = "src/rate_card/candidate.py"
    resource = workspace / "src" / "rate_card" / "rate.txt"
    resource.write_text("11\n", encoding="utf-8")
    git(checkout, "add", str(resource))
    resource.write_text("13\n", encoding="utf-8")
    source = """import json
import subprocess
import sys
from importlib.resources import files

rate = int(files(__package__).joinpath("rate.txt").read_text(encoding="utf-8"))
indexed = int(subprocess.check_output(["git", "show", ":./rate_card/rate.txt"]))
print(json.dumps([units * 3 + rate + indexed for units in json.loads(sys.argv[1])]))
"""
    evaluated = []

    async def evaluate(candidate, inputs):
        evaluated.append(candidate)
        outputs = await execute(candidate, inputs, candidate.parents[1], as_module=True)
        return [{"ok": True, "output": output} for output in outputs]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=workspace, candidate_file=filename, oracle=lambda units: units * 3 + 24,
        evaluate=evaluate, random_inputs=lambda *_: [2, 4], tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(filename, [source]), budget=60_000, limit_mode="explicit", trace=False,
    )

    assert result.ok, result.reason
    assert result.output["promotions"] == 1
    assert result.output["examples"] == [[2, 30, "random"], [4, 36, "random"]]
    assert result.output["final_score"] == result.output["events"][-1]["score"]
    assert len(evaluated) == 2 and all(not path.exists() for path in evaluated)
    delivered = workspace / filename
    assert delivered.read_text(encoding="utf-8") == source
    assert (workspace / ".oc_candidates" / result.output["final_program"]).read_bytes() == delivered.read_bytes()
    assert await execute(delivered, [5], delivered.parents[1], as_module=True) == [39]
    assert resource.read_text(encoding="utf-8") == "13\n"
    assert git(workspace, "show", ":./src/rate_card/rate.txt") == "11\n"
