from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.application.scheduler import Scheduler
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo


@pytest.mark.parametrize(('outcome', 'pause'), [
    ('completed', 'trace'), ('deadline', 'trace'), ('caller', 'trace'), ('caller', 'publication'),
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
    captured = {}
    observation_entered = asyncio.Event()
    publication_allowed = asyncio.Event()
    observation = Scheduler._trace_worktree_changes
    publish = Scheduler._preserve_adoption_candidate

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
        captured.update(checkout=Path(scheduler._sessions[aid].env.workspace), diff=diff)
        observation_entered.set()
        await publication_allowed.wait()
        return await publish(scheduler, aid, diff)

    if pause == 'publication':
        monkeypatch.setattr(Scheduler, '_preserve_adoption_candidate', wait_to_publish)

    def respond(request):
        messages = json.loads(request.content)['messages']
        if any(message['role'] == 'tool' for message in messages):
            requests.append('answer')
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
                timeout=12.0 if outcome == 'deadline' else None, cleanup_timeout=1.0,
            )
        except asyncio.CancelledError as exc:
            assert exc.args == ('caller stopped after the diff was captured',)
            raise

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(observation_entered.wait(), 20)
        if outcome == 'caller':
            task.cancel('caller stopped after the diff was captured')
            if pause == 'publication':
                done, _ = await asyncio.wait({task}, timeout=0.25)
                assert task not in done and captured['checkout'].is_dir()
                publication_allowed.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            result = None
        else:
            result = await task
    finally:
        publication_allowed.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    manifest = json.loads((artifacts / 'team.json').read_text())
    trajectory = [json.loads(line) for line in (artifacts / 'trajectory.jsonl').read_text().splitlines()]
    snapshot = client.read_session_snapshot(next(artifacts.glob('agent_0_*.json')))
    usage = [json.loads(line)['usage']['total_tokens'] for line in ledger.read_text().splitlines()]
    patches = list(artifacts.glob('agent_0_*.patch'))
    print(f'{outcome=} {requests=} {usage=} {manifest=}')
    print(f'output={getattr(result, "output", None)!r} tokens={getattr(result, "tokens", None)} '
          f'phase={snapshot["session_state"]["phase"]!r} patch_count={len(patches)} '
          f'checkout_exists={captured["checkout"].exists()}')
    assert requests == ['write', 'answer']
    assert usage == [4, 4]
    assert snapshot['messages'][-1]['content'] == answer
    assert snapshot['session_state']['used_tokens'] == sum(usage)
    assert manifest['run_id'] == snapshot['run_id'] == run_id
    assert {row['run_id'] for row in trajectory} == {run_id}
    assert '+print(42)' in captured['diff']
    assert not (source / 'solution.py').exists()
    assert not captured['checkout'].exists()
    patch, = patches
    assert patch.read_text() == captured['diff']
    if result is not None:
        assert result.metrics['run_id'] == run_id
        assert result.metrics['entry_patch'] == str(patch)
        assert result.metrics['execution_quiesced'] is True
        assert result.output == answer
        assert result.tokens == sum(usage)
        assert (result.status, result.reason) == (
            ('completed', None) if outcome == 'completed' else ('stopped', 'timeout')
        )
    subprocess.run(['git', '-C', str(source), 'apply', str(patch)], check=True, capture_output=True)
    executed = subprocess.run([sys.executable, str(source / 'solution.py')], check=True, capture_output=True, text=True)
    assert executed.stdout == '42\n'
