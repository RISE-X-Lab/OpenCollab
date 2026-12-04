"""Persist and resume Weave group checks through the public SDK."""

from __future__ import annotations

import json
import shlex
import sys

import pytest

from opencollab import OpenCollab
from opencollab.builtin_workflows import WeaveAdapter, WeaveConfig, WeaveGroup, WeaveState, run_weave
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


@pytest.mark.parametrize(
    "outcome", ["skipped", "timed-out", "truncated", "confirmed-failure", "legacy-partial", "legacy-timeout"],
)
async def test_incomplete_group_check_resumes_without_regenerating(tmp_path, monkeypatch, outcome):
    (tmp_path / "check_target.py").write_text(
        "from pathlib import Path\n"
        "import sys, time\n"
        "target, outcome = sys.argv[1:]\n"
        "assert Path('artifact.txt').read_text() == 'correct\\n'\n"
        "with Path('targets.log').open('a') as stream:\n"
        "    stream.write(target + '\\n')\n"
        "if target == 'first' and not Path('ready').exists():\n"
        "    if outcome in ('timed-out', 'legacy-partial', 'legacy-timeout'):\n"
        "        time.sleep(10)\n"
        "    if outcome == 'truncated':\n"
        "        print('check diagnostic ' * 90000)\n"
        "    if outcome == 'confirmed-failure':\n"
        "        raise SystemExit(1)\n"
        "if target == 'second' or outcome == 'legacy-timeout':\n"
        "    Path('handoff.txt').write_text('verified')\n"
        "print('TARGET_OK')\n",
        encoding="utf-8",
    )
    (tmp_path / "check_delivery.py").write_text(
        "from pathlib import Path\n"
        "assert Path('handoff.txt').read_text() == 'verified'\n"
        "print('DELIVERY_OK')\n",
        encoding="utf-8",
    )
    (tmp_path / "artifact.txt").write_text("correct\n", encoding="utf-8")

    calls = []
    install_sdk_transport(
        monkeypatch, "openai",
        lambda request: calls.append(request) or completion_http_response(request, text="ready"),
    )
    python = shlex.quote(sys.executable)
    groups = [WeaveGroup("delivery", "Inspect the existing artifact and report readiness")]
    targets_to_check = ("first",) if outcome == "legacy-timeout" else ("first", "second")

    class TargetChecks(WeaveAdapter):
        async def verify(self, ctx, targets, seconds):
            if targets is None:
                self.check_commands = ({"command": f"{python} check_delivery.py", "expected_output": "DELIVERY_OK"},)
            else:
                self.check_commands = tuple(
                    {"command": f"{python} check_target.py {target} {outcome}", "expected_output": "TARGET_OK"}
                    for target in targets_to_check
                )
            return await super().verify(ctx, targets, seconds)

        def save_state(self, data):
            (tmp_path / "state.json").write_text(json.dumps(data), encoding="utf-8")

    async def flow(ctx, args):
        return await run_weave(
            ctx, groups, adapter=TargetChecks(),
            config=WeaveConfig(group_check_timeout=args["seconds"], max_repair_rounds=0),
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    def client():
        return OpenCollab(
            tmp_path, model="offline", provider="openai", api_key="offline-unused",  # pragma: allowlist secret
            base_url="https://offline.invalid/v1", config={"max_output_tokens": 128},
        )

    settings = dict(budget=20_000, limit_mode="explicit", trace=False, run_id="resume-targeted-check")
    seconds = 5
    if outcome == "skipped":
        seconds = 1e-12
    elif outcome in {"timed-out", "legacy-partial", "legacy-timeout"}:
        seconds = 1
    first = await client().workflow(flow, {"seconds": seconds}, **settings)
    assert first.ok
    assert len(calls) == 1 and first.tokens == 4
    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    row = saved["groups"]["1"]
    original = row["result"]
    first_check, *remaining_checks = row["verification"]["report"]["checks"]
    assert first_check["executed"] is (outcome != "skipped")
    if remaining_checks:
        assert remaining_checks[0]["executed"] is (outcome in {"truncated", "confirmed-failure"})
    if outcome == "confirmed-failure":
        assert first_check["exit_code"] == 1
    elif outcome == "truncated":
        assert first_check["output_truncated"] and first_check["exit_code"] == 0
    elif outcome != "skipped":
        assert first_check["timed_out"]
    original_status = row["status"]
    if outcome.startswith("legacy-"):
        row["status"] = "checked"
    if outcome == "legacy-partial":
        row["verification"]["report"].pop("timed_out", None)
        row["verification"]["report"].pop("evidence_incomplete", None)
        first_check.pop("timed_out", None)
    (tmp_path / "ready").touch()
    resumed = await client().workflow(flow, {"seconds": 5, "state": saved}, **settings)
    assert resumed.ok
    assert len(calls) == 1 and resumed.tokens == 0 and resumed.output["total_tokens"] == 4
    resumed_group = resumed.output["groups"]["1"]
    assert resumed_group["result"] == original
    assert resumed_group["status"] == "checked"

    focused = resumed_group["verification"]
    targets = (tmp_path / "targets.log").read_text(encoding="utf-8").splitlines()
    assert resumed.output["delivery_ok"] is True
    if outcome == "confirmed-failure":
        assert focused == row["verification"]
        assert targets == ["first", "second"]
        assert original_status == "checked"
    else:
        assert focused["executed"] is True and focused["ok"] is True
        expected = {
            "skipped": ["first", "second"],
            "timed-out": ["first", "first", "second"],
            "legacy-partial": ["first", "first", "second"],
            "legacy-timeout": ["first", "first"],
            "truncated": ["first", "second", "first", "second"],
        }
        assert targets == expected[outcome]
        assert original_status == "generated"
