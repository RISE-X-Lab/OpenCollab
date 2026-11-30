from __future__ import annotations

import asyncio
import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.application.scheduler import Scheduler
from opencollab.bootstrap import scheduler_factory
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo


@pytest.mark.parametrize(('outcome', 'pause'), [
    ('completed', 'trace'), ('deadline', 'trace'), ('caller', 'trace'), ('caller', 'publication'),
    ('caller', 'late-publication'), ('deadline', 'late-publication'),
    ('caller', 'late-io-error'), ('deadline', 'late-io-error'),
    ('caller', 'model'), ('deadline', 'model'),
])
async def test_isolated_team_preserves_entry_patch_during_shutdown(tmp_path, monkeypatch, outcome, pause):
    source = make_repo(tmp_path / 'source')
    artifacts = tmp_path / 'artifacts'
    ledger = tmp_path / 'usage.jsonl'
    config = tmp_path / 'team.yaml'
    config.write_text('entry: lead\nroles:\n  lead:\n    prompt: Produce the answer.\n    tools: [file_write]\n')
    monkeypatch.setenv('OPENCOLLAB_API_USAGE_LOG', str(ledger))
    monkeypatch.setenv('OPENCOLLAB_BUDGET_NUDGE_MODE', 'off')
    monkeypatch.setenv('OPENCOLLAB_WRITE_NUDGE_MODE', 'off')
    monkeypatch.delenv('OPENCOLLAB_WORKFLOWS_DIR', raising=False)
    answer = 'The answer is ready.'
    solution = 'print(42)\n'
    run_id = 'checkout-delivery'
    requests = []
    failed_writes = []
    captured = {}
    late_publication = pause.startswith('late-')
    publication_fails = pause == 'late-io-error'
    observation_entered = asyncio.Event()
    publication_allowed = asyncio.Event()
    observation = Scheduler._trace_worktree_changes
    publish = Scheduler._preserve_adoption_candidate
    start_driver = Scheduler._start_agent_task
    model_cancelled = asyncio.Event()

    if pause == 'model':
        def observe_entry(scheduler, aid, session, **kwargs):
            if aid == 0:
                captured['checkout'] = Path(session.env.workspace)
            return start_driver(scheduler, aid, session, **kwargs)

        monkeypatch.setattr(Scheduler, '_start_agent_task', observe_entry)

    async def observe(scheduler, aid, role, env, *, diff):
        await observation(scheduler, aid, role, env, diff=diff)
        if pause != 'trace':
            return
        captured.update(checkout=Path(env.workspace), diff=diff)
        observation_entered.set()
        if outcome != 'completed':
            await asyncio.Event().wait()

    monkeypatch.setattr(Scheduler, '_trace_worktree_changes', observe)

    async def wait_to_publish(scheduler, aid, diff):
        env = scheduler._sessions[aid].env
        captured.update(checkout=Path(env.workspace), diff=diff, env=env, scheduler=scheduler)
        observation_entered.set()
        if pause != 'model':
            await publication_allowed.wait()
        return await publish(scheduler, aid, diff)

    if pause != 'trace':
        monkeypatch.setattr(Scheduler, '_preserve_adoption_candidate', wait_to_publish)
    if publication_fails:
        def fail_patch_write(path, data):
            failed_writes.append((Path(path), data))
            raise OSError(errno.EIO, 'cannot write candidate patch')

        monkeypatch.setattr(scheduler_factory, 'write_regular_bytes_atomic', fail_patch_write)

    async def respond(request):
        messages = json.loads(request.content)['messages']
        if any(message['role'] == 'tool' for message in messages):
            requests.append('answer')
            if pause == 'model':
                assert (captured['checkout'] / 'solution.py').read_text() == solution
                observation_entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    model_cancelled.set()
            return completion_http_response(request, text=answer)
        requests.append('write')
        payload = completion_http_response(request).json()
        choice = payload['choices'][0]
        choice['finish_reason'] = 'tool_calls'
        choice['message'].update(content=None, tool_calls=[{
            'id': 'write-answer', 'type': 'function', 'function': {
                'name': 'file_write', 'arguments': json.dumps({
                    'path': 'solution.py', 'mode': 'create', 'content': solution,
                }),
            },
        }])
        return http_response(request, 200, json=payload)

    install_sdk_transport(monkeypatch, 'openai', respond)
    client = OpenCollab(
        source, provider='openai', model='answer-fixture', api_key=tmp_path.name,
        base_url='https://fixture.invalid/v1',
        config={'llm_max_retries': 0, 'wire_protocol': 'chat_completions', 'llm_stream_chat': False},
    )

    async def run():
        try:
            return await client.team(
                'Write and report the answer.', config=config, artifacts=artifacts,
                trace=True, isolation='worktree', run_id=run_id, budget=20_000,
                timeout=12.0 if outcome == 'deadline' else None, cleanup_timeout=3.0 if pause == 'model' else 1.0,
            )
        except asyncio.CancelledError as exc:
            assert exc.args == ('caller stopped after the diff was captured',)
            raise

    task = asyncio.create_task(run())
    deferred_cleanup = None
    try:
        await asyncio.wait_for(observation_entered.wait(), 20)
        if outcome == 'caller':
            task.cancel('caller stopped after the diff was captured')
            if pause == 'publication':
                done, _ = await asyncio.wait({task}, timeout=0.25)
                assert task not in done and captured['checkout'].is_dir()
                publication_allowed.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            result = None
        else:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=20)
        if late_publication:
            scheduler = captured['scheduler']
            deferred_cleanup = scheduler._deferred_turn_cleanup
            assert captured['checkout'].is_dir()
            assert captured['env'].revoked
            assert deferred_cleanup is not None and not deferred_cleanup.done()
            assert not list(artifacts.glob('agent_0_*.patch'))
    finally:
        publication_allowed.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if deferred_cleanup is not None:
            await asyncio.wait_for(asyncio.shield(deferred_cleanup), timeout=10)

    manifest = json.loads((artifacts / 'team.json').read_text())
    trajectory = [json.loads(line) for line in (artifacts / 'trajectory.jsonl').read_text().splitlines()]
    snapshot = client.read_session_snapshot(next(artifacts.glob('agent_0_*.json')))
    usage_rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    usage = [row['usage']['total_tokens'] for row in usage_rows]
    patches = list(artifacts.glob('agent_0_*.patch'))
    print(f'{outcome=} {requests=} {usage=} {manifest=}')
    print(f'output={getattr(result, "output", None)!r} tokens={getattr(result, "tokens", None)} '
          f'phase={snapshot["session_state"]["phase"]!r} patch_count={len(patches)} '
          f'checkout_exists={captured["checkout"].exists()}')
    assert requests == ['write', 'answer']
    if pause == 'model':
        assert model_cancelled.is_set()
        assert usage == [4, 0]
        assert [row['status'] for row in usage_rows] == ['success', 'error']
        assert snapshot['messages'][-1]['role'] == 'tool'
    else:
        assert usage == [4, 4]
        assert snapshot['messages'][-1]['content'] == answer
    assert snapshot['session_state']['used_tokens'] == sum(usage)
    assert manifest['run_id'] == snapshot['run_id'] == run_id
    assert {row['run_id'] for row in trajectory} == {run_id}
    assert '+print(42)' in captured['diff']
    assert not (source / 'solution.py').exists()
    if result is not None:
        assert result.metrics['run_id'] == run_id
        assert result.metrics['execution_quiesced'] is not late_publication
        assert result.output == (None if pause == 'model' else answer)
        assert result.tokens == sum(usage)
        assert (result.status, result.reason) == (
            ('completed', None) if outcome == 'completed' else ('stopped', 'timeout')
        )
    if publication_fails:
        checkout = captured['checkout']
        (path, data), = failed_writes
        assert path.suffix == '.patch' and data == captured['diff'].encode('utf-8')
        assert captured['scheduler'].entry_patch_path == str(checkout)
        assert not patches
        executed = subprocess.run(
            [sys.executable, str(checkout / 'solution.py')], check=True, capture_output=True, text=True,
        )
        assert executed.stdout == '42\n'
        subprocess.run(['git', '-C', str(source), 'worktree', 'remove', '--force', str(checkout)],
                       check=True, capture_output=True)
        return
    assert not captured['checkout'].exists()
    patch, = patches
    assert patch.read_text() == captured['diff']
    if result is not None and not late_publication:
        assert result.metrics['entry_patch'] == str(patch)
    subprocess.run(['git', '-C', str(source), 'apply', str(patch)], check=True, capture_output=True)
    executed = subprocess.run([sys.executable, str(source / 'solution.py')], check=True, capture_output=True, text=True)
    assert executed.stdout == '42\n'
