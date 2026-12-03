# Weave workflow

Weave executes ordered groups of work in fresh agent sessions against the
same workspace. Each group receives a share of the available token, step and
time allowance. Executed checks provide the evidence for handoffs and determine
whether the final delivery passes. Failed checks can trigger a bounded sequence
of fresh repair sessions.

Weave is available in the current `main` source checkout, following the
`v0.9.3` release. Install that checkout with `uv sync --locked` or
`python -m pip install -e .` from its repository root. The public SDK then
resolves `"weave"` by name, and `opencollab workflow list` displays it alongside
Duo. See the [package installation guide](../opencollab/README.md#install).

## Run a file task from the CLI

Prepare a small workspace and a verifier that checks the delivered behavior.
The verifier imports the module, calls its public function, and compares the
returned value with the requested greeting.

```bash
mkdir -p /tmp/weave-greeting
cat > /tmp/weave-greeting/check_greeting.py <<'PY'
from greeting import greet

assert greet("Ada") == "Hello, Ada!"
assert greet("Lin") == "Hello, Lin!"
print("GREETING_CHECK_PASSED")
PY

cat > /tmp/weave-greeting/flow.json <<'JSON'
{
  "groups": [
    {
      "id": "greeting",
      "prompt": "Create greeting.py with greet(name) returning Hello, followed by the supplied name and an exclamation mark. For example, greet('Ada') returns 'Hello, Ada!'.",
      "resources": ["greeting.py"]
    },
    {
      "id": "command",
      "prompt": "Add a command-line entry to greeting.py. Running python greeting.py Ada must print Hello, Ada! Keep the greet(name) function working.",
      "dependencies": ["greeting"],
      "resources": ["greeting.py"]
    }
  ],
  "check_commands": [
    {"command": "python check_greeting.py", "expected_output": "GREETING_CHECK_PASSED"},
    {"command": "python greeting.py Ada", "expected_output": "Hello, Ada!"}
  ],
  "config": {"max_repair_rounds": 2}
}
JSON

uv run opencollab workflow run weave \
  --workspace /tmp/weave-greeting \
  --args "$(cat /tmp/weave-greeting/flow.json)" \
  --budget 30000 --agent-profile single2

cd /tmp/weave-greeting
python check_greeting.py
python greeting.py Ada
```

Configure the provider and model through the usual
[configuration files](../configs/README.md). The commands run from the workspace
supplied with `--workspace`. Use the Python environment containing the task's
runtime dependencies in each check command.

The JSON result's `delivery_ok` field records whether the final executed checks
passed. Group generation, command completion and delivery verification have
separate results. A check that runs without evidence of a pass or failure leaves
the delivery unverified. Other checks with confirmed failures can still trigger
repairs. A check command can use parser-backed pytest, Go or Django
test output. An executable probe uses a `command` and its `expected_output`, as
shown above. Include assertions in the probe so the expected output follows
the behavior being checked.

Weave adds `-rap` to recognized pytest invocations to retain executed test
nodes and report the captured output of failures. For checks with
`expected_output` or explicit reporting, capture display, or configuration
override flags, it adds `-rA`. See [native test evidence](test-evidence.md) for
tests that launch another pytest process. The verification report keeps the
supplied `command` and records `executed_command` when reporting flags were
added. Shell combinations outside the supported test parser require an
application verifier or an assertion script with `expected_output`.

Pytest reads its selected configuration during the check. To include captured
output from passing tests in the verification report, use a reporting flag in
the check command or specify `expected_output`.

## Run through the public SDK

This script uses the installed package, creates ordinary files, and verifies
the module through the same interpreter running the SDK.

```python
import asyncio
import shlex
import sys
from pathlib import Path

from opencollab import OpenCollab


async def main():
    workspace = Path("/tmp/weave-sdk-greeting")
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "check_greeting.py").write_text(
        "from greeting import greet\n"
        "assert greet('Ada') == 'Hello, Ada!'\n"
        "print('GREETING_CHECK_PASSED')\n",
        encoding="utf-8",
    )
    result = await OpenCollab(workspace).workflow(
        "weave",
        {
            "groups": [
                {
                    "id": "greeting",
                    "prompt": "Create greeting.py with greet(name) returning 'Hello, ' plus name plus '!'.",
                    "resources": ["greeting.py"],
                }
            ],
            "check_commands": [
                {
                    "command": f"{shlex.quote(sys.executable)} check_greeting.py",
                    "expected_output": "GREETING_CHECK_PASSED",
                }
            ],
            "config": {"max_repair_rounds": 2},
        },
        budget=30000,
        limit_mode="explicit",
        agent_profile="single2",
    )
    result.raise_for_status()
    assert result.output["delivery_ok"], result.output
    print(result.output)


asyncio.run(main())
```

`limit_mode="explicit"` keeps the SDK allowance finite even when the environment
selects unbounded limits. The SDK derives the workflow's default allowance from
its current remaining budget. `config.main_budget` can set the initial soft
allowance, while the actual hard allowance remains bounded by the SDK grant.
Completed native edits and observed passing tests can support soft allowance
extensions during a session. `config.output_reserve_tokens` reserves room for a
response when deciding whether to extend a soft allowance. Configure the actual
per-response output limit through the model client
(`OpenCollab(config={"max_output_tokens": ...})`). The persisted usage records keep cumulative tokens
and steps for continuation.

## Groups and custom verification

Each group has a unique `id` and a nonempty `prompt`. `weight` defaults to one.
`dependencies` order groups by their ids or target ids, and `resources` identify
shared files or other affected resources. `targets` defaults to the group id.
Groups in a dependency cycle share one session. Later groups can read edits
made by earlier groups while starting with fresh conversation histories.
`plan_weave_groups(groups)` returns the ordered groups with cycles combined
and dependencies expressed as target ids. Application loaders can pass that
plan directly to `run_weave`.

For application-specific checks, call `run_weave` from a wrapper workflow
and supply a `WeaveAdapter`. The public types are exported from
`opencollab.builtin_workflows`.

```python
from opencollab.builtin_workflows import (
    WeaveAdapter,
    WeaveCheck,
    WeaveGroup,
    run_weave,
)


class ApplicationChecks(WeaveAdapter):
    async def verify(self, ctx, targets, seconds):
        report = await run_application_checks(ctx, targets, timeout=seconds)
        return WeaveCheck(
            ok=report["passed"],
            executed=report["executed"],
            report=report,
            repair_targets=tuple(report["failed_targets"]),
            progress_markers=tuple(report["passed_targets"]),
        )


async def application_workflow(ctx, args):
    return await run_weave(
        ctx,
        [WeaveGroup("greeting", "Implement the greeting function")],
        adapter=ApplicationChecks(),
    )
```

`run_application_checks` is the application's executable verifier. Its report
should describe the checks that ran and the behavior they observed. Weave
requires both `ok` and `executed` for a passing check. Repair targets select the
remaining work, and progress markers provide measured improvement between
rounds. `max_repair_rounds` and `stagnant_round_limit` bound repair attempts.

An adapter's `save_state(data)` hook receives independent JSON snapshots for
storage. Supply a saved snapshot as the JSON `state` input or through
`WeaveState(saved_snapshot)` with `run_weave`. Reuse the saved `run_id`
when calling the SDK or pass it as `workflow run weave --run-id RUN_ID` through
the CLI. Generated groups and completed repair sessions continue at
verification. A repair round stays pending if some verification commands are
skipped, or if verification is inconclusive and yields no confirmed repair
targets. When all commands start, a confirmed failure can guide the next repair
even if another command times out. The report records both execution and timeout
for a command that starts and exceeds its deadline. The next invocation uses the
pre-repair check to measure progress for a pending round.
Checked groups retain their generation results, and started repair rounds
still count toward the limit. The saved group fields must agree with the
supplied groups.
