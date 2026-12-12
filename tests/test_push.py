import asyncio
import json
from collections import deque
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.alive_events import EventName, MoodChanged, OwnerSignal, Sensor
from services.mind import push
from services.mind.moments import MomentPolicy
from services.mind.push import NudgeRequest, NudgeTarget
from services.mind.push_bandit import (
    ARMS, DAY_SECONDS, DISMISSED, SILENCE, STARTED, TASK, PushContext, Stage, stats, why,
)
from services.remote.context import origin_scope
from test_moments import allow, foundation


@pytest.fixture
def adaptive(foundation, monkeypatch):
    clock, store, bus, settings = foundation
    cfg = settings(sensors={'push': True, 'activity': True, 'affect': True},
                   policy={'daily_limit': 3, 'quiet_hours': None, 'cooldown_seconds': 0})
    lines = []
    policy = MomentPolicy(store, bus, cfg, deliver=lambda line, _: not lines.append(line), guard=allow)
    window = SimpleNamespace(value={'app': 'notepad', 'title': 'Notes'})
    monkeypatch.setattr(push, '_window', lambda: window.value)
    monkeypatch.setattr('services.automation.personality.is_on', lambda: True)
    monkeypatch.setattr(push, '_active', policy.push)
    return clock, store, bus, policy, window, lines, settings


def request(task=17, **fields):
    return NudgeRequest('Finish homework', NudgeTarget('task', task, 'Private task title'), **fields)


def choose(bandit, monkeypatch, arm):
    index = ARMS.index(arm)
    select = bandit.ledger.select
    monkeypatch.setattr(bandit.ledger, 'select',
                        lambda context, available, *rest: select(context, available & {index}, *rest))


def trial(store, ident):
    with store.connection() as db:
        return dict(db.execute('SELECT * FROM push_trials WHERE id=?', (ident,)).fetchone())


def _simulate_visible(ledger, selection):
    stamp = ledger.store.clock.now().timestamp()
    with ledger.store.connection() as db:
        anchor = db.execute('SELECT COALESCE(MAX(id),0) FROM foundation_event_log').fetchone()[0]
        db.execute('UPDATE push_trials SET stage=?,opened=?,anchor=?,expires=? WHERE id=?',
                   (Stage.VISIBLE, stamp, anchor, stamp + ledger.config.reward_minutes * 60, selection.id))


def test_thompson_explores_then_converges_to_dares(adaptive):
    clock, store, _, policy, *_ = adaptive
    bandit = policy.push
    ctx = PushContext('morning', 'study', 'content', 'stuck', 'close', 2)
    arms = set(range(len(ARMS))) - {ARMS.index('bet_hook')}
    choices = []
    for _ in range(320):
        selection = bandit.ledger.select(ctx, arms, TASK, 17)
        arm = ARMS[selection.arm]
        choices.append(arm)
        if selection.arm != SILENCE:
            _simulate_visible(bandit.ledger, selection)
        if arm == 'dare':
            clock.advance(seconds=12)
            bandit.signal(STARTED, expected=selection.id)
        else:
            clock.advance(minutes=6)
            bandit.reconcile()
    assert len(set(choices[:35])) >= 4
    assert choices[-100:].count('dare') >= 92
    table = stats(store, bandit.config).splitlines()
    assert 'morning, study, mood content, owner stuck, deadline pressure close, bond tier 2' in table[0]
    assert table[2].startswith('dare') and '+1.00' in table[2]


def test_evidence_halves_and_sparse_context_uses_global_prior(adaptive):
    clock, store, _, policy, *_ = adaptive
    ledger = policy.push.ledger
    dare = ARMS.index('dare')
    prior = ledger.config.prior_alpha
    before = ledger.select(PushContext('morning'), {dare}, TASK, 17)
    _simulate_visible(ledger, before)
    policy.push.signal(STARTED)
    clock.advance(days=ledger.config.decay_half_life_days)
    after = ledger.select(PushContext('evening'), {dare}, TASK, 17)
    with store.connection() as db:
        row = db.execute('SELECT * FROM push_draws WHERE trial=? AND arm=?', (after.id, dare)).fetchone()
        assert row['alpha'] == pytest.approx(prior + .5)
        assert row['local_weight'] == 0
    assert 'global evidence' in why(store)


def test_ack_remains_provisional_exact_task_action_wins(adaptive, monkeypatch):
    from services.mind.cognition import Cognition
    from services.mind.workspace import Workspace

    clock, store, bus, policy, _, lines, _ = adaptive
    bandit = policy.push
    choose(bandit, monkeypatch, 'dare')
    workspace = Workspace(Cognition(store.path))
    correct = workspace.start_task('Private task title')
    other = workspace.start_task('Unrelated task')
    selection = bandit.request(request(correct))
    assert trial(store, selection.id)['stage'] == Stage.VISIBLE and len(lines) == 1
    workspace.task_state(other, 'active')
    with origin_scope(True):
        workspace.task_state(correct, 'active')
        asyncio.run(push.observe_reply('stop'))
    clock.advance(minutes=1)
    asyncio.run(push.observe_reply('got it'))
    bandit.reconcile()
    assert trial(store, selection.id)['reward'] is None
    clock.advance(minutes=1)
    workspace.task_state(correct, 'active')
    bandit.reconcile()
    assert trial(store, selection.id)['reward'] == 1
    assert len([e for e in bus.replay() if e['topic'] == EventName.PUSH_REWARDED]) == 1


def test_reward_window_partial_ignore_dismiss_and_silence(adaptive, monkeypatch):
    clock, store, _, policy, _, lines, _ = adaptive
    bandit = policy.push
    with monkeypatch.context() as m:
        choose(bandit, m, 'dare')
        first = bandit.request(request())
        clock.advance(minutes=2)
        asyncio.run(push.observe_reply('thanks'))
        clock.advance(minutes=4)
        push.task_progress(store.path, 17)  # Too late.
        bandit.reconcile()
        assert trial(store, first.id)['reward'] == bandit.config.acknowledgement_reward

        second = bandit.request(request())
        clock.advance(minutes=6)
        bandit.reconcile()
        assert trial(store, second.id)['reward'] == 0

        third = bandit.request(request())
        asyncio.run(push.observe_reply('stop'))
        push.task_progress(store.path, 17)
        bandit.reconcile()
        assert trial(store, third.id)['reward'] == -1

    choose(bandit, monkeypatch, 'silence')
    silent = bandit.request(request())
    assert trial(store, silent.id)['stage'] == Stage.SILENT
    bandit.signal(DISMISSED)
    assert trial(store, silent.id)['reward'] is None
    push.task_progress(store.path, 17)
    bandit.reconcile()
    assert trial(store, silent.id)['reward'] == 1 and len(lines) == 3


def test_withheld_private_or_killed_requests_never_teach_the_model(adaptive, monkeypatch):
    clock, store, bus, policy, window, lines, _ = adaptive
    bandit = policy.push
    policy.guard = lambda now: ('coding|focus|morning', 'focus')
    choose(bandit, monkeypatch, 'dare')
    choice = bandit.request(request())
    assert trial(store, choice.id)['stage'] == Stage.WITHHELD
    assert 'focus' in policy.why_last() and not lines
    window.value = None
    assert bandit.request(request()) is None and 'could not be observed' in why(store)
    window.value = {'app': 'notepad', 'title': 'Notes'}
    policy.guard = allow
    picked = bandit.request(request())
    bus.kill_sensor(Sensor.PUSH)
    push.task_progress(store.path, 17)
    clock.advance(minutes=6)
    bandit.reconcile()
    assert trial(store, picked.id)['stage'] == Stage.CANCELLED
    assert bandit.request(request()) is None
    assert 'No scored' in stats(store, bandit.config)


@pytest.mark.parametrize('target,start,other,match', [
    (NudgeTarget('app', 'code.exe', 'Editor'), {'app': 'code', 'title': 'Existing'},
     {'app': 'notepad', 'title': 'Another app'}, {'app': 'code', 'title': 'New window'}),
    (NudgeTarget('file', 'C:/school/class - notes.md', 'Notes'), {'app': 'code', 'title': r'C:\school\class - notes.md - Editor'},
     {'app': 'code', 'title': r'C:\elsewhere\class - notes.md - Editor'},
     {'app': 'code', 'title': r'C:\school\class - notes.md - Editor'}),
])
def test_foreground_credit_needs_a_new_exact_approved_match(adaptive, monkeypatch, target, start, other, match):
    clock, store, _, policy, window, _, _ = adaptive
    bandit = policy.push
    choose(bandit, monkeypatch, 'dare')
    window.value = start
    selection = bandit.request(NudgeRequest('Return to work', target))
    bandit.tick()
    clock.advance(seconds=2)
    bandit.tick()
    assert trial(store, selection.id)['reward'] is None
    window.value = None  # A private or unknown foreground sample cannot imply a transition.
    clock.advance(seconds=2)
    bandit.tick()
    window.value = other
    clock.advance(seconds=2)
    bandit.tick()
    assert trial(store, selection.id)['reward'] is None
    window.value = match
    clock.advance(seconds=2)
    bandit.tick()
    assert trial(store, selection.id)['reward'] == 1
    assert trial(store, selection.id)['target'] != target.key


def test_context_uses_opted_in_sources_and_no_unrelated_evidence(adaptive, monkeypatch):
    clock, store, bus, policy, *_ = adaptive
    bandit = policy.push
    bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('neutral'))
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stuck', .9))
    bus.publish('activity.app_changed', {'category': 'coding', 'app_name': 'Private app'}, plugin_id='activity')
    monkeypatch.setattr('services.mind.emotion.local_inner_weather',
                        lambda: SimpleNamespace(published=SimpleNamespace(label='content')))
    policy.bond = SimpleNamespace(profile=lambda **_: SimpleNamespace(tier=2), settings=SimpleNamespace(fallback=None))
    due = clock.now().timestamp() + 1800
    ctx = bandit._context(request(deadline_at=due), clock.now())
    assert ctx == PushContext('morning', 'coding', 'content', 'stuck', 'close', 2)
    monkeypatch.setattr('services.automation.personality.is_on', lambda: False)
    selected = bandit.request(request())
    assert selected.arm not in {ARMS.index(a) for a in ('bet_hook', 'evidence', 'humour')}
    assert 'bet hook unavailable' in why(store)


def test_task_followup_routes_through_moments_even_with_model_review_off(adaptive, monkeypatch):
    from core.config import config
    from services.mind import task_followups
    from services.mind.cognition import cognition

    clock, store, _, policy, _, lines, _ = adaptive
    monkeypatch.setattr(cognition, 'path', store.path)
    monkeypatch.setattr(config, 'NOTIFICATION_REVIEW_ENABLED', False)
    monkeypatch.setattr(task_followups, 'attention', lambda *_: True)
    monkeypatch.setattr('services.mind.talk.mic_in_use', lambda: False)
    task = task_followups.workspace.start_task('Project task')
    with task_followups._db() as db:
        db.execute('UPDATE workspace_tasks SET updated=? WHERE id=?', (clock.now().timestamp() - 3 * DAY_SECONDS, task))
    choose(policy.push, monkeypatch, 'evidence')
    assert asyncio.run(task_followups.tick(clock.now(), False, 5))
    assert any('3 days' in line and 'Project task' in line for line in lines)
    with task_followups._db() as db:
        row = db.execute('SELECT state,sent_at,typeof(snapshot),text,reason,token FROM workspace_followups').fetchone()
        assert tuple(row)[:5] == ('submitted', clock.now().timestamp(), 'blob', '', '')
    assert 'saved task has not been updated' in task_followups.respond(row['token'], 'why', clock.now())
    task_followups.workspace.task_state(task, 'active')
    policy.push.reconcile()
    with store.connection() as db:
        assert db.execute('SELECT reward FROM push_trials').fetchone()[0] == 1


@pytest.mark.parametrize('etiquette', [False, True])
@pytest.mark.parametrize('kill', [False, True])
def test_island_presentation_and_dismissal_anchor_trial(adaptive, monkeypatch, etiquette, kill):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import events
    from services.friday_island_server.config import load_config
    from services.friday_island_server.plugins import Registry
    from services.friday_island_server.server import ORIGINS, Bridge
    from services.friday_island_server.runtime import FridayRuntime
    from services.mind.etiquette import DesktopInputs
    from services.mind.moments import island_policy

    _, store, bus, _, _, _, settings = adaptive
    cfg = settings(sensors={'push': True, 'etiquette': etiquette}, policy={'quiet_hours': None})
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.quiet_mode.suppresses', lambda: False)
    monkeypatch.setattr('services.mind.care_safeguard.active', lambda *_: False)
    monkeypatch.setattr(events, '_events', deque(maxlen=80))
    monkeypatch.setattr(events, '_sequence', 0)
    for name, value in {'_listeners': set(), '_live_listeners': set(), '_private': {}}.items():
        monkeypatch.setattr(events, name, value)

    async def stub(**_):
        return {}

    monkeypatch.setattr(body, 'body', stub)
    monkeypatch.setattr(chat, 'automation_status', stub)
    monkeypatch.setattr('services.friday_island_server.runtime.presence_summary', dict)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    policy = island_policy(store=store, bus=bus, settings=cfg)
    policy.guard = allow
    if etiquette:
        policy.etiquette.sampler = lambda _: DesktopInputs(idle_seconds=20)
    monkeypatch.setattr(push, '_active', policy.push)
    choose(policy.push, monkeypatch, 'dare')
    path = store.path.with_name('island.json')
    token = load_config(path).connection.token
    bridge = Bridge(path, registry=Registry([]), runtime=FridayRuntime(moments=policy))

    async def check():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}', origin=ORIGINS[0]) as ws:
                await ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'hello', 'token': token}))
                while json.loads(await ws.recv())['type'] != 'runtime_state':
                    pass
                selection = await asyncio.to_thread(policy.push.request, request())
                while not (frame := json.loads(await ws.recv())).get('events'):
                    pass
                [notice] = frame['events']
                assert notice['kind'] == 'moment' and notice['level'] >= 2
                assert notice['push'] is True and notice['etiquette'] is etiquette
                assert trial(store, selection.id)['stage'] == Stage.PLANNED
                if kill:
                    bus.kill_sensor(Sensor.PUSH)
                    assert not (await bridge.runtime.snapshot(notice['id'] - 1))['events']
                push.task_progress(store.path, 17)
                for action in ('shown', 'dismissed'):
                    await ws.send(json.dumps({'v': 1, 'type': 'runtime_action', 'id': action,
                                              'action': 'moment_feedback', 'value': f"{notice['proposal_id']}:{action}"}))
                    while (reply := json.loads(await ws.recv())).get('id') != action:
                        pass
                    if kill:
                        assert not reply['ok']
                        assert trial(store, selection.id)['stage'] == Stage.CANCELLED
                        assert trial(store, selection.id)['reward'] is None
                        return
                    assert reply['ok']
                    if action == 'shown':
                        assert trial(store, selection.id)['stage'] == Stage.VISIBLE
                        assert trial(store, selection.id)['reward'] is None
                assert trial(store, selection.id)['reward'] == -1

    asyncio.run(asyncio.wait_for(check(), timeout=10))


def test_unseen_notice_times_out_without_learning(adaptive, monkeypatch):
    clock, store, _, policy, _, _, _ = adaptive
    bandit = policy.push
    choose(bandit, monkeypatch, 'dare')
    policy.present_push = lambda *args: True
    selection = bandit.request(request())
    clock.advance(minutes=6)
    bandit.reconcile()
    assert trial(store, selection.id)['stage'] == Stage.WITHHELD
    assert stats(store, bandit.config) == 'No scored push trials yet.'


def test_cli_and_numeric_receipts(adaptive, monkeypatch, capsys):
    from interfaces.cli.friday import main

    _, store, _, policy, _, _, _ = adaptive
    choose(policy.push, monkeypatch, 'dare')
    policy.push.request(request())
    push.task_progress(store.path, 17)
    policy.push.reconcile()
    monkeypatch.setattr(push.cognition, 'path', store.path)
    assert main(['why-push'], None) == 0
    detail = capsys.readouterr().out
    assert 'Chose dare' in detail and 'Thompson samples' in detail
    assert main(['push-stats'], None) == 0
    assert 'Avg reward' in capsys.readouterr().out
    assert b'Private task title' not in store.path.read_bytes()
    assert main(['push-off'], None) == 0
    assert not policy.bus.sensor_enabled(Sensor.PUSH)
    monkeypatch.setattr(push, 'load_settings', lambda: policy.settings)
    assert main(['push-on'], None) == 0
    assert policy.bus.sensor_enabled(Sensor.PUSH)
    with pytest.raises(ValidationError):
        NudgeTarget('file', '../private.txt', 'bad path')


def test_separate_local_process_can_record_task_progress(adaptive, monkeypatch):
    _, store, _, policy, _, _, _ = adaptive
    choose(policy.push, monkeypatch, 'dare')
    selection = policy.push.request(request())
    monkeypatch.setattr(push, '_active', None)
    monkeypatch.setattr(push, 'load_settings', lambda: policy.settings)
    monkeypatch.setattr(push, 'StateStore', lambda _: store)
    push.task_progress(store.path, 17)
    policy.push.reconcile()
    assert trial(store, selection.id)['reward'] == 1
