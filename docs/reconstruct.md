# Reconstruct: a hidden program from input/output behaviour

`reconstruct` is a built-in workflow for black-box program reconstruction: a
hidden program can only be queried with inputs, and the agent must write a
program that behaves the same way. The workflow implements the active-exploration
protocol of the FromIO paper ([arXiv 2605.15334](https://arxiv.org/abs/2605.15334),
Section 4.6) and adds optional verification disciplines borrowed from
[rea](https://github.com/morluto/rea).

## Protocol

1. The workflow obtains `initial_batch` observed examples (default 2).
2. Each iteration starts one coding-agent session with every observed example
   and the previous feedback; the agent writes `candidate.py` in the workspace.
3. The workflow runs the candidate on every observed example. A full pass is a
   *promotion*; a failing candidate gets the failures as feedback and no new
   examples.
4. After a promotion the workflow asks the agent to propose the next batch of
   inputs (`batch_step` more than the previous batch), validates the proposal
   (exact count, no repeats, accepted by the oracle; a rejected proposal is
   retried up to `propose_attempts` times) and queries the hidden program.
5. `early_stop` consecutive promotions, `max_iterations` iterations, a failed
   proposal or an exhausted token budget end the loop. The budget check runs
   after the current candidate has been evaluated and archived, so the last
   program the agent wrote is never lost.
6. Every iteration's candidate is archived in `<workspace>/.oc_candidates/`; the
   final `candidate.py` is the program archived by this run with the best stage
   score on the final example set (accuracy minus the paper's complexity and
   hard-coding penalties). Files left in that directory by an earlier run are
   ignored.

Runs on the same host and user account that target the same candidate path take
turns writing and selecting it. Choose distinct candidate paths for parallel
runs. The archive returned by each run retains its selected version.

The workflow queries the hidden program; the agent never does. One coding
session replaces one DIO-Agent evolution iteration of the paper.

## Disciplines

| argument | default | rule |
|---|---|---|
| `random_share` | `0.0` | this fraction of every batch comes from `ReconstructionTask.random_inputs` (a source independent of the agent, such as the benchmark's input generator) instead of the agent |
| `coverage_gate` | `false` | a promotion counts towards early stop only once the observed inputs cover the structural case categories for the task's input kind (empty, short, long, zero, negative, repeated ...); missing categories are requested from the agent; after three batches on the same missing set they stop blocking |
| `memorisation_gate` | `false` | a candidate that embeds three or more observed inputs verbatim is not a verified pass: it is asked to rewrite on the same evidence, twice, before a batch is granted anyway |
| `complexity_gate` | `false` | a pass by a candidate whose complexity penalty is at least 0.8 is granted its batch but not counted as a promotion, up to three times |
| `domain_check` | `false` | proposed inputs with numbers outside `[lo, hi]` are rejected and the range is stated in the prompt |

On IO2CodeBench with `gpt-6-luna`, the plain protocol solved 104 of 115 tasks and
`random_share=0.5` with `coverage_gate` solved 113; the other three disciplines
fixed two tasks and lost two others at a much higher token cost. See the
[IO2Code example](../examples/io2code_oc/README.md).

## Binding a hidden program

The binding is a `ReconstructionTask`:

```python
from opencollab.builtin_workflows import ReconstructionTask

task = ReconstructionTask(
    input_type="list of integers",
    input_constraints="Valid input is a list of integers.",
    function_name="solve",                 # candidate.py must define solve(input_data)
    workspace=workspace,                    # the agent's workspace (candidate.py lives here)
    oracle=hidden_program,                  # input -> output; raise for an invalid input
    evaluate=run_candidate,                 # async (program_path, inputs) -> [{"ok", "output"|"error"}]
    tools=[*builtin_tools("bash", "file_read", "file_write", "apply_patch"), check_candidate],
    random_inputs=generator,                # (k, exclude) -> fresh inputs; needed for random_share
    on_example=record,                      # (input, output, source) for the caller's own log
    kind="list", lo=-1000, hi=1000,         # input kind and numeric range for the gates
)
```

`evaluate` receives a temporary copy of the archived candidate with the same
filename and permissions. Each evaluation also receives its own copies of
regular files beside the candidate that share its stem, such as `candidate.state.json`.
Relative same-stem links that stay in the staged tree retain their link chain
and use an evaluation-local copy of the regular file target.
The staged workspace preserves the package layout and linked resource destinations.
It projects ordinary directories for recursive discovery and copies Git-tracked
regular files with their metadata. Treat links into the source checkout as
read-only during evaluation. Each evaluation keeps its own Git references, index, shallow
boundary and newly written objects. Git reads existing objects from the source
repository through an alternate. Git config
includes preserve their order and Git directory selection. Branch conditions
continue to follow the staged checkout's branch. When the workspace is a
subdirectory of a Git checkout, native staging includes the containing checkout
and preserves the workspace's Git path prefix. Staging
excludes other evaluations' temporary checkouts and uses the workspace root
when writable, then the candidate's parent, then the archive directory.
Run the copy in the agent's execution environment, never in the harness process.
The staging directory is removed when the evaluation ends.

For a Python package, use the module's configured name and start the
subprocess in the staged Python import root. The callback path can be under
any of the staging locations above. A temporary directory name can include
a dot. Module execution may use an alias path to the same staged file.
Standalone files use the ordinary staging directory when the filesystem
cannot create the alias. The final path components match
`candidate_file` relative to the Python import root. This example assumes a
local agent environment and a module that takes a JSON input list and prints
a JSON output list.

```python
import asyncio
import json
import sys
from pathlib import Path

candidate_file = "src/catalog/pricing/offer.py"
module_path = Path(candidate_file).relative_to("src")
module_name = ".".join(module_path.with_suffix("").parts)

async def run_candidate(program_path, inputs):
    import_root = program_path.parents[len(module_path.parts) - 1]
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", module_name, json.dumps(inputs),
        cwd=import_root,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode:
        return [{"ok": False, "error": stderr.decode().strip()} for _ in inputs]
    return [{"ok": True, "output": value} for value in json.loads(stdout)]
```

Set `module_path = Path(candidate_file)` when the workspace root is the project's
Python import root. The subprocess imports the staged file under its usual
package name, so relative and absolute imports share the same package.

Native staging redirects absolute directory links that target the checkout
into the staged copy. Absolute file links retain their literal targets by default.
Set `relocate_absolute_file_links=True` on the task when a native evaluator
edits a staged file that the candidate reads through an absolute link.
Git reports changes to tracked links whose targets
were rewritten. Use a private container at the original path when evaluation
depends on the literal links or the original Git status. This preserves the
link bytes and resolves the archived candidate within that container. The copy
includes alternate spellings that the source filesystem resolves for internal
links and the candidate path. When tracked entries resolve under a single
indexed spelling, the copy stores their content at that spelling. Git can list
the additional paths as untracked entries. A linked Git worktree carries its
private index and the shared repository data into the evaluation container.
When Git is available, both staging modes refresh file stats in the private
index for paths with an unset or unspecified `filter` attribute. This lets Git
drop clean files when narrowing the checkout and retain local edits.
An initialized Git submodule can serve as the workspace and carries its own
repository metadata. When Git metadata is relocated, location conditions retain
their source checkout decisions. Included files in the archive use their copied
paths.
For a local shared object store, the archive includes the locally available
objects used by the checkout's references and index. Partial clones retain
their Git metadata for objects promised by their remotes.
Use an image that contains the evaluator's tools and dependencies.

```python
import json
import shlex

from opencollab.environments import docker_evaluation_workspace

async def run_candidate(program_path, inputs):
    async with docker_evaluation_workspace(
        workspace, program_path, candidate_file, image=evaluation_image,
    ) as (environment, candidate):
        result = await environment.exec_cmd(
            shlex.join(("python3", candidate, json.dumps(inputs))),
        )
        if result.returncode:
            return [{"ok": False, "error": result.stderr} for _ in inputs]
        return [{"ok": True, "output": value} for value in json.loads(result.stdout)]
```

Bind this callback with `evaluate=run_candidate` and `stage_workspace=False`.
Reconstruct supplies a fresh copy of the candidate file and the callback
prepares the same-path checkout. The copy lasts through the callback and
preserves the filename and file mode.

Set `execution_workspace` to the original absolute path written into the links
when it differs from the resolved host path. For an owned Docker agent container
with the host checkout bind-mounted, pass `source=agent_environment` in place of
`image` to carry over the agent's installed dependencies. Keep its dependencies
in the container or its workspace. The copy includes the checkout's files and
repository metadata. An evaluation image can provide additional files outside
the workspace.

`kind` is one of `list`, `two_lists`, `int`, `pair`, `string`, `points` or
`other`; `other` disables the coverage gate and the domain check.

Workflow arguments are recorded with the run's artifacts, so they must be
JSON-serializable: `args["task"]` is a handle to the binding, not the object.

### SDK

`register_task` keeps the binding in this process and returns a token that the
workflow consumes:

```python
from opencollab import OpenCollab
from opencollab.builtin_workflows import reconstruct, register_task

result = await OpenCollab(workspace, environment=container).workflow(
    reconstruct,
    {"task": register_task(task), "random_share": 0.5, "coverage_gate": True},
    budget=5_000_000, max_steps=100, artifacts=run_dir / "artifacts",
)
```

### CLI

`args["task"]` may name a factory as `module:callable`; it is called with
`args["task_args"]` and must return a `ReconstructionTask`:

```bash
uv run opencollab workflow run reconstruct \
  --args '{"task": "my_bench.binding:make_task", "task_args": {"name": "Abs_Current"}, "random_share": 0.5}'
```

## Result

| field | meaning |
|---|---|
| `stop_reason` | `early_stop`, `max_iterations`, `proposer_failed` or `budget_exhausted` |
| `iterations`, `promotions` | coding sessions run, full passes among them |
| `known_examples`, `random_inputs` | observed examples, how many came from `random_inputs` |
| `examples` | every observed `[input, output, source]` |
| `events` | per-iteration record: known, passed, score, promoted, uncovered categories, memorised inputs, complexity |
| `final_program`, `final_score` | the archived candidate copied to `candidate.py` and its stage score |
| `coverage_uncovered_at_end` | categories still missing when the loop ended |

Scoring against held-out tests is the caller's job; the workflow never sees them.
