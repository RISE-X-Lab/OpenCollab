from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest
import typer
from click import unstyle
from typer.testing import CliRunner

import opencollab.adapters.cli.main as cli_main
import opencollab.adapters.tui as tui_mod
import opencollab.bootstrap as bootstrap
from tests.support.asyncio_test_support import assert_cancel_reason
from tests.support.paths import PACKAGE_ROOT, REPO_ROOT


@pytest.mark.parametrize("config_line", [
    "OPENCOLLAB_API_KEY={key}",
    "  OPENCOLLAB_API_KEY = {key}",
    "\tOPENAI_API_KEY\t = {key}",
    " ANTHROPIC_API_KEY\t={key}",
    "DASHSCOPE_API_KEY = {key}",
    "  OPENCOLLAB_API_KEY =\nOPENCOLLAB_API_KEY={key}",
    "OPENCOLLAB_API_KEY=\n  OPENCOLLAB_API_KEY = {key}",
    "OPENCOLLAB_API_KEY={key}\n  OPENCOLLAB_API_KEY =",
    "  OPENCOLLAB_API_KEY = {key}\nOPENCOLLAB_API_KEY=",
    "# OPENCOLLAB_API_KEY={key}",
    "OPENCOLLAB_API_KEY=",
])
def test_repository_launcher_resolves_symlinked_checkout_to_physical_root(tmp_path, config_line):
    physical_parent = tmp_path / "physical"
    physical_root = physical_parent / "OpenCollab"
    scripts_dir = physical_root / "scripts"
    config_dir = physical_root / "configs"
    cli_dir = physical_root / ".venv" / "bin"
    scripts_dir.mkdir(parents=True)
    config_dir.mkdir()
    cli_dir.mkdir(parents=True)

    source_launcher = REPO_ROOT / "scripts" / "start_opencollab.sh"
    launcher = scripts_dir / "start_opencollab.sh"
    launcher.write_bytes(source_launcher.read_bytes())
    launcher.chmod(0o755)
    provider_config = ""
    if "ANTHROPIC_API_KEY" in config_line:
        provider_config = "OPENCOLLAB_PROVIDER=anthropic\n"
    elif "DASHSCOPE_API_KEY" in config_line:
        provider_config = "OPENCOLLAB_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1\n"
    (config_dir / ".env").write_text(
        provider_config + config_line.format(key="test-key") + "\n", encoding="utf-8",
    )
    cli = cli_dir / "opencollab"
    cli.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m opencollab "$@"\n', encoding="utf-8",
    )
    cli.chmod(0o755)

    logical_parent = tmp_path / "logical"
    logical_parent.symlink_to(physical_parent, target_is_directory=True)
    logical_root = logical_parent / "OpenCollab"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'cd "$1" && ./scripts/start_opencollab.sh --no-worktrees',
            "launcher-test",
            str(logical_root),
        ],
        capture_output=True,
        input="exit\n",
        text=True,
        check=False,
        timeout=30,
        env={key: value for key, value in os.environ.items()
             if not key.startswith(("OPENCOLLAB_", "OPENAI_", "ANTHROPIC_", "DASHSCOPE_"))} | {
            "PYTHONPATH": str(PACKAGE_ROOT), "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "240", "TERMINAL_WIDTH": "240",
        },
    )

    if config_line.startswith("#") or config_line.endswith("="):
        assert result.returncode == 1
        assert "Missing API key" in result.stdout
        assert str(physical_root) not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    assert str(physical_root) in result.stdout
    assert str(logical_root) not in result.stdout

@pytest.mark.parametrize("kind", ["fifo", "symlink", "oversized"])
def test_cli_prompt_file_rejects_unsafe_or_oversized_input(
    tmp_path,
    monkeypatch,
    kind,
):
    prompt = tmp_path / "prompt.txt"
    if kind == "fifo":
        os.mkfifo(prompt)
    elif kind == "symlink":
        real = tmp_path / "real.txt"
        real.write_text("secret", encoding="utf-8")
        prompt.symlink_to(real)
    else:
        prompt.write_text("x" * 65, encoding="utf-8")
        monkeypatch.setattr(cli_main, "MAX_CLI_PROMPT_FILE_BYTES", 64)

    with pytest.raises(typer.BadParameter, match="Cannot read --prompt-file"):
        cli_main._resolve_one_shot_prompt(None, str(prompt))

@pytest.mark.parametrize("prompt", ["", "   ", "\t\n"])
def test_cli_rejects_explicit_blank_prompt(prompt):
    with pytest.raises(typer.BadParameter, match="--prompt must not be empty"):
        cli_main._resolve_one_shot_prompt(prompt, None)

def test_cli_rejects_empty_prompt_file_path():
    with pytest.raises(typer.BadParameter, match="--prompt-file path must not be empty"):
        cli_main._resolve_one_shot_prompt(None, "")

def test_cli_rejects_both_prompt_inputs_even_when_prompt_is_empty(tmp_path):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("from file", encoding="utf-8")

    with pytest.raises(typer.BadParameter, match="mutually exclusive"):
        cli_main._resolve_one_shot_prompt("", str(prompt_file))

def test_cli_preserves_nonblank_unicode_prompt():
    assert cli_main._resolve_one_shot_prompt(" Grüß dich 🌍 ", None) == " Grüß dich 🌍 "

class FakeConsole:
    # Chrome lines are truncated to the console width, as a real Console has.
    width = 80

    def print(self, *args, **kwargs):
        return None

class FakeTUI:
    def __init__(self, *args, **kwargs):
        self.selected_aid = 0

    def print_welcome(self, **kwargs):
        return None

    def set_team_provider(self, provider):
        return None

    def select_agent(self, aid):
        self.selected_aid = aid
        return aid

    def record_user_message(self, aid, content):
        return None

    def reset(self):
        return None

    def set_redraw(self, redraw):
        return None

    def set_queued_turns(self, count):
        return None

    def status_ansi(self, width=None):
        return None

    def hud_ansi(self, width=None):
        return None

    def start_turn(self, aid):
        return None

    def settle_turn(self, **kwargs):
        return None

    def drained_partial_answer(self, aid):
        return False

    def print_stats(self, *args):
        return None

    def print_turn_divider(self):
        return None

class FakeTracer:
    path = "/tmp/trajectory.jsonl"
    run_id = "scheduler-test"

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

def install_cli_fakes(monkeypatch, scheduler, tracer):
    ctx = SimpleNamespace(tracer=tracer)
    monkeypatch.setattr(cli_main, "console", FakeConsole())
    monkeypatch.setattr(tui_mod, "TUI", FakeTUI)
    monkeypatch.setattr(tui_mod, "TuiAskUserPolicy", lambda **kwargs: object())
    monkeypatch.setattr(tui_mod, "TuiEventSink", lambda tui: object())
    monkeypatch.setattr(bootstrap, "build_runtime_context", lambda *a, **k: ctx)
    monkeypatch.setattr(bootstrap, "build_scheduler", lambda *a, **k: scheduler)

    async def prepare(ctx, *, builder, **kwargs):
        return builder(ctx, **kwargs)

    monkeypatch.setattr(bootstrap, "prepare_scheduler", prepare)
    return ctx

def config():
    return {
        "filter_messages": False,
        "model": "model",
        "provider": "provider",
        "budget": 100,
    }

@pytest.mark.parametrize("budget_source", ["default", "file", "environment", "argument"])
def test_cli_preserves_resolved_budget(monkeypatch, tmp_path, budget_source):
    settings = tmp_path / "settings.env"
    settings.write_text("OPENCOLLAB_API_KEY=fixture\n", encoding="utf-8")
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(settings))
    monkeypatch.delenv("OPENCOLLAB_BUDGET", raising=False)
    arguments = ["--workspace", str(tmp_path), "--prompt", "do work"]
    expected = 1_000_000
    if budget_source == "file":
        settings.write_text("OPENCOLLAB_API_KEY=fixture\nOPENCOLLAB_BUDGET=5000\n")  # pragma: allowlist secret
        expected = 5000
    elif budget_source == "environment":
        monkeypatch.setenv("OPENCOLLAB_BUDGET", "6000")
        expected = 6000
    elif budget_source == "argument":
        monkeypatch.setenv("OPENCOLLAB_BUDGET", "6000")
        arguments.extend(["--budget", "7000"])
        expected = 7000
    captured = {}

    async def receive_runtime_configuration(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli_main, "_run", receive_runtime_configuration)
    result = CliRunner().invoke(cli_main.app, arguments)

    assert result.exit_code == 0, result.output
    assert captured["cfg"]["budget"] == expected

@pytest.mark.parametrize("allow_child_shell", [False, True])
def test_cli_forwards_explicit_team_config(monkeypatch, tmp_path, allow_child_shell):
    captured = {}
    team_config = tmp_path / "custom-team.yaml"
    resolved = {
        **config(),
        "api_key": "test-key",  # pragma: allowlist secret
        "base_url": None,
    }

    async def fake_run(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli_main, "resolve_config", lambda *args: resolved)
    monkeypatch.setattr(cli_main, "missing_api_key_for", lambda *args: False)
    monkeypatch.setattr(cli_main, "_run", fake_run)
    monkeypatch.setattr(
        cli_main,
        "run_with_bounded_shutdown",
        lambda coroutine, **_kwargs: asyncio.run(coroutine),
    )

    result = CliRunner().invoke(
        cli_main.app,
        [
            "--team-config",
            str(team_config),
            "--prompt",
            "do work",
            "--hold",
            *(["--allow-local-child-shell"] if allow_child_shell else []),
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["team_config_path"] == str(team_config)
    assert captured["hold_after_run"] is True
    assert captured["allow_local_child_shell"] is allow_child_shell

def test_cli_hold_requires_one_shot_prompt():
    result = CliRunner().invoke(cli_main.app, ["--hold"], color=True)

    assert result.exit_code == 2
    assert "--hold requires --prompt or --prompt-file" in unstyle(result.output)

@pytest.mark.asyncio
@pytest.mark.parametrize("allow_child_shell", [False, True])
async def test_cli_run_passes_team_config_path_to_scheduler(monkeypatch, tmp_path, allow_child_shell):
    captured = {}
    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, object(), tracer)
    team_config = tmp_path / "custom-team.yaml"
    team_config.write_text("roles:\n  custom:\n    prompt: Do work.\n", encoding="utf-8")

    def capture_build_scheduler(*args, **kwargs):
        captured.update(kwargs)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr(bootstrap, "build_scheduler", capture_build_scheduler)

    with pytest.raises(RuntimeError, match="stop after capture"):
        await cli_main._run(
            str(tmp_path),
            config(),
            None,
            True,
            True,
            False,
            team_config_path=str(team_config),
            allow_local_child_shell=allow_child_shell,
            one_shot_prompt="do work",
        )

    assert captured["team_config_path"] == str(team_config)
    assert captured["resolved_team_config"].entry == "custom"
    assert captured["allow_unisolated_child_shell"] is allow_child_shell
    assert captured["run_id"] == tracer.run_id
    assert tracer.closed is True

@pytest.mark.asyncio
async def test_cli_one_shot_failure_still_cleans_scheduler_and_closes_tracer(
    monkeypatch,
    tmp_path,
):
    cleanup_calls = 0

    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            assert aid == 0
            raise RuntimeError("scheduler failed")

        def agent_step_count(self, aid):
            return 0

        async def cleanup(self):
            nonlocal cleanup_calls
            cleanup_calls += 1

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)

    with pytest.raises(RuntimeError, match="scheduler failed"):
        await cli_main._run(
            str(tmp_path),
            config(),
            None,
            True,
            True,
            False,
            one_shot_prompt="do work",
            hold_after_run=True,
        )

    assert cleanup_calls == 1
    assert tracer.closed is True

@pytest.mark.asyncio
@pytest.mark.parametrize("hold_after_run", [False, True], ids=["one-shot", "hold-without-screen"])
async def test_cli_successful_one_shot_settles_then_cleans_up(monkeypatch, tmp_path, hold_after_run):
    events: list[str] = []

    class Scheduler:
        used_tokens = 7
        lead_session = SimpleNamespace(auto_save_path=None, step_count=1)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            assert (aid, line) == (0, "do work")
            assert isinstance(cancel_event, asyncio.Event)
            on_accepted()
            events.append("run")

        def agent_step_count(self, aid):
            assert aid == 0
            return 1

        async def cleanup(self):
            events.append("cleanup")

    class LifecycleTUI(FakeTUI):
        def settle_turn(self, **kwargs):
            events.append("settle")

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)
    monkeypatch.setattr(tui_mod, "TUI", LifecycleTUI)

    with open(os.devnull, encoding="utf-8") as stdin:
        monkeypatch.setattr(cli_main.sys, "stdin", stdin)
        await asyncio.wait_for(
            cli_main._run(
                str(tmp_path),
                config(),
                None,
                True,
                True,
                False,
                one_shot_prompt="do work",
                hold_after_run=hold_after_run,
            ),
            timeout=5,
        )

    assert events == ["run", "settle", "cleanup"]
    assert tracer.closed is True

@pytest.mark.asyncio
async def test_one_shot_prints_the_answer_even_if_focus_wandered_to_a_teammate(
    monkeypatch,
    tmp_path,
):
    """Drain the lead's unseen tail when a one-shot run ends with teammate focus."""
    from io import StringIO

    from rich.console import Console

    from opencollab.adapters.tui import TUI
    from opencollab.domain.events import SessionRuntimeEvent

    console = Console(file=StringIO(), width=100, color_system=None)
    holder: dict[str, TUI] = {}

    class OneShotTUI(TUI):
        def __init__(self, *args, **kwargs):
            super().__init__(console)
            holder["tui"] = self

    class Scheduler:
        used_tokens = 7
        lead_session = SimpleNamespace(auto_save_path=None, step_count=1)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            on_accepted()
            tui = holder["tui"]
            tui.event_handler(
                SessionRuntimeEvent("text_delta", {"content": "an early lead line", "aid": 0})
            )
            tui.event_handler(
                SessionRuntimeEvent("tool_start", {"tool": "bash", "args": {"command": "pwd"}, "aid": 0})
            )
            tui.event_handler(
                SessionRuntimeEvent("text_delta", {"content": "the final answer", "aid": 0})
            )
            tui.event_handler(
                SessionRuntimeEvent("text_delta", {"content": "teammate notes", "aid": 1})
            )
            tui.event_handler(
                SessionRuntimeEvent("tool_start", {"tool": "bash", "args": {"command": "ls"}, "aid": 1})
            )
            tui.select_agent(1)

        def agent_step_count(self, aid):
            return 1

        async def cleanup(self):
            return None

    install_cli_fakes(monkeypatch, Scheduler(), FakeTracer())
    monkeypatch.setattr(tui_mod, "TUI", OneShotTUI)

    await cli_main._run(
        str(tmp_path),
        config(),
        None,
        True,
        True,
        False,
        one_shot_prompt="do work",
    )

    scrollback = console.file.getvalue()
    assert "teammate notes" in scrollback
    assert scrollback.count("the final answer") == 1
    assert scrollback.count("an early lead line") == 1

@pytest.mark.asyncio
async def test_cli_warns_when_event_log_persistence_is_degraded(
    monkeypatch,
    tmp_path,
    capsys,
):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    monkeypatch.setenv(
        "OPENCOLLAB_EVENTS_FILE",
        str(blocker / "events.jsonl"),
    )

    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            assert (aid, line) == (0, "do work")
            on_accepted()

        def agent_step_count(self, aid):
            return 0

        async def cleanup(self):
            return None

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)

    await cli_main._run(
        str(tmp_path),
        config(),
        None,
        True,
        True,
        False,
        one_shot_prompt="do work",
    )

    warning = capsys.readouterr().err
    assert "event log persistence degraded" in warning
    assert "dropped events: 0" in warning
    assert str(blocker / "events.jsonl") in warning

@pytest.mark.asyncio
async def test_cli_double_cancel_waits_for_cleanup_then_closes_tracer(
    monkeypatch,
    tmp_path,
):
    run_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()

    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            assert aid == 0
            on_accepted()
            run_started.set()
            await asyncio.Event().wait()

        def agent_step_count(self, aid):
            return 0

        async def cleanup(self):
            cleanup_started.set()
            await release_cleanup.wait()

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)
    execution = asyncio.create_task(
        cli_main._run(
            str(tmp_path),
            config(),
            None,
            True,
            True,
            False,
            one_shot_prompt="do work",
        )
    )

    await run_started.wait()
    execution.cancel("first")
    await cleanup_started.wait()
    execution.cancel("second")
    await asyncio.sleep(0)
    assert execution.done() is False
    assert tracer.closed is False

    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await execution

    assert_cancel_reason(cancelled.value, "first")
    assert tracer.closed is True

@pytest.mark.asyncio
async def test_cli_team_provider_failure_still_cleans_scheduler_and_tracer(
    monkeypatch,
    tmp_path,
):
    cleanup_calls = 0

    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def cleanup(self):
            nonlocal cleanup_calls
            cleanup_calls += 1

    def fail_team_provider(self, provider):
        raise RuntimeError("team provider failed")

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)
    monkeypatch.setattr(FakeTUI, "set_team_provider", fail_team_provider)

    with pytest.raises(RuntimeError, match="team provider failed"):
        await cli_main._run(
            str(tmp_path), config(), None, True, True, False,
            one_shot_prompt="do work",
        )

    assert cleanup_calls == 1
    assert tracer.closed is True

@pytest.mark.asyncio
async def test_cli_scheduler_build_failure_still_closes_tracer(monkeypatch, tmp_path):
    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, object(), tracer)
    monkeypatch.setattr(
        bootstrap,
        "build_scheduler",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("scheduler build failed")
        ),
    )

    with pytest.raises(RuntimeError, match="scheduler build failed"):
        await cli_main._run(
            str(tmp_path), config(), None, True, True, False,
            one_shot_prompt="do work",
        )

    assert tracer.closed is True

@pytest.mark.asyncio
async def test_cli_trajectory_print_failure_does_not_mask_primary_error(
    monkeypatch,
    tmp_path,
):
    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def run_turn(self, aid, line, *, cancel_event=None, on_accepted=None):
            assert aid == 0
            raise RuntimeError("primary scheduler failure")

        def agent_step_count(self, aid):
            return 0

        async def cleanup(self):
            return None

    class PrintFailureConsole(FakeConsole):
        def print(self, *args, **kwargs):
            if args and "trajectory" in str(args[0]):
                raise OSError("console failed")

    tracer = FakeTracer()
    install_cli_fakes(monkeypatch, Scheduler(), tracer)
    monkeypatch.setattr(cli_main, "console", PrintFailureConsole())

    with pytest.raises(RuntimeError, match="primary scheduler failure") as raised:
        await cli_main._run(
            str(tmp_path), config(), None, True, True, False,
            one_shot_prompt="do work",
        )

    assert any("console failed" in note for note in raised.value.__notes__)

@pytest.mark.asyncio
@pytest.mark.parametrize("primary_kind", ["none", "error", "cancel"])
@pytest.mark.parametrize("cleanup_kind", ["none", "error", "cancel"])
@pytest.mark.parametrize("tracer_failed", [False, True])
async def test_cli_preserves_failure_priority_and_cleanup_order(
    monkeypatch, tmp_path, primary_kind, cleanup_kind, tracer_failed,
):
    events = []
    primary = {
        "none": None,
        "error": RuntimeError("turn failed"),
        "cancel": asyncio.CancelledError("turn cancelled"),
    }[primary_kind]
    cleanup = RuntimeError("cleanup failed") if cleanup_kind == "error" else None
    cancelled = asyncio.CancelledError("cleanup cancelled") if cleanup_kind == "cancel" else None
    tracer_failure = OSError("tracer failed") if tracer_failed else None

    class Scheduler:
        used_tokens = 0
        lead_session = SimpleNamespace(auto_save_path=None, step_count=0)

        def team_roster(self):
            return []

        async def run_turn(self, *args, **kwargs):
            events.append("turn")

        def agent_step_count(self, aid):
            return 0

        async def cleanup(self):
            events.append("cleanup")
            if cleanup is not None:
                raise cleanup

    class Tracer(FakeTracer):
        def close(self):
            events.append("tracer")
            super().close()
            if tracer_failure is not None:
                raise tracer_failure

    async def await_cleanup(scheduler):
        await scheduler.cleanup()
        return cancelled

    drive = cli_main._drive

    async def drive_then_fail(*args, **kwargs):
        await drive(*args, **kwargs)
        if primary is not None:
            raise primary

    install_cli_fakes(monkeypatch, Scheduler(), Tracer())
    monkeypatch.setattr(cli_main, "_await_scheduler_cleanup", await_cleanup)
    monkeypatch.setattr(cli_main, "_drive", drive_then_fail)
    monkeypatch.setattr(cli_main.sys.stdin, "isatty", lambda: False)
    expected = next(
        (error for error in (primary, cleanup, cancelled, tracer_failure) if error is not None),
        None,
    )
    execution = cli_main._run(
        str(tmp_path), config(), None, True, True, False,
        one_shot_prompt="do work",
    )
    if expected is None:
        await execution
    else:
        with pytest.raises(type(expected)) as raised:
            await execution
        assert raised.value is expected
        notes = []
        if primary is not None and cancelled is not None:
            notes.append("caller cancelled again during scheduler cleanup")
        if primary is not None and cleanup is not None:
            notes.append("scheduler cleanup also failed: RuntimeError: cleanup failed")
        if expected is not tracer_failure and tracer_failure is not None:
            notes.append("tracer close also failed: OSError: tracer failed")
        assert getattr(raised.value, "__notes__", []) == notes
    assert events == ["turn", "cleanup", "tracer"]
