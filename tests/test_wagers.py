"""Fake-clock wager tests against the local stores and real Moments policy."""
import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_moments import allow, foundation  # noqa: F401

from core.alive_events import EventName, Sensor
from plugins.activity.store import Store
from services.friday_island_server.runtime import FridayRuntime, local_turn
from services.friday_island_server.server import Bridge, Request
from services.mind import wager_inputs as inputs
from services.mind import wagers
from services.mind.bond import Profile
from services.mind.bond_settings import SCORES
from services.mind.bond_settings import load_settings as load_bond
from services.mind.etiquette import DesktopInputs
from services.mind.moments import MomentPolicy
from services.mind.odds_inputs import Work
from services.remote.context import origin_scope


@pytest.fixture
def desk(foundation, monkeypatch, tmp_path):  # noqa: F811
    clock, store, bus, load = foundation
    cfg = load(sensors={'wagers': True, 'odds': True, 'bond': True, 'etiquette': True, 'mood_feedback': True, 'push': False},
               policy={'quiet_hours': None, 'cooldown_seconds': 0})
    bond = load_bond()
    bond = bond.model_copy(update={'opt_in': bond.opt_in | {'wagers': True}})
    activity = Store(tmp_path / 'plugins/activity/activity.sqlite3')
    tracker = SimpleNamespace(policy=SimpleNamespace(timeline_denied=lambda _, text: 'secret project' in text.casefold()))
    monkeypatch.setattr('services.plugin_runtime.current_manager',
                        lambda: SimpleNamespace(data_root=tmp_path, get_service=lambda name: tracker if name == 'activity' else None))
    state = SimpleNamespace(delivered=[], tier=4, mood='playful', tracking=True, connected=True,
                            desktop=DesktopInputs(idle_seconds=20), allowed=True, probability=.5,
                            blocks=[], tasks=[], file=None)
    policy = MomentPolicy(store, bus, cfg, ready=lambda: state.connected,
                          guard=lambda now: allow(now) if state.allowed else ('coding', 'focus'),
                          bond_settings=bond, etiquette_inputs=lambda now: state.desktop,
                          deliver=lambda *_: pytest.fail('Wager bypassed the Island policy path'),
                          present_local=lambda *args: state.delivered.append(args) is None)
    monkeypatch.setattr(policy.bond, 'profile', lambda **_: Profile(True, dict.fromkeys(SCORES, 90.), state.tier, 45))
    odds = SimpleNamespace(cfg=cfg.odds, ledger=SimpleNamespace(enabled=lambda: True),
                           context=lambda now: (None, state.blocks),
                           forecast=lambda task, now, context, **_: None if state.probability is None else (
                               SimpleNamespace(finish=SimpleNamespace(p50=None, probability=state.probability)), 5))

    def start(**rules):
        job = wagers.Wagers(policy, odds, rules=inputs.settings().model_copy(update=rules),
                            tasks=lambda _: state.tasks, activity_on=lambda: state.tracking,
                            current_mood=lambda: state.mood, file_stamp=lambda _: state.file)
        monkeypatch.setattr(wagers, '_live', job)
        return job

    def row(start, end, *, category='coding', app='code.exe', file='', idle=False):
        activity.save_timeline(start, end, (app, 'App', 'Approved title', file, '', '', idle, 'on', category), None)

    state.start, state.row, state.clock, state.store, state.bus = start, row, clock, store, bus
    state.runtime = FridayRuntime(moments=policy)
    yield state
    activity.close()


def task(now, ident='one', *, title='Coding assignment', target=None):
    return Work(ident, title, now + timedelta(hours=2), 'coding', 'task', 1., None, target, None, False, False)


def shown(desk):
    feature, proposal, level, text, _, _ = desk.delivered[-1]
    assert feature == Sensor.WAGERS and level in (2, 3) and text
    reply = asyncio.run(desk.runtime.action('moment_feedback', f'{proposal}:shown'))
    assert reply['ok']
    return proposal


def command(text):
    with local_turn():
        return asyncio.run(wagers.command(text))


def focus_history(desk, *, binding='', game=False):
    for day in range(1, 5):
        at = (desk.clock.now() - timedelta(days=day)).timestamp()
        if game and day % 2:
            desk.row(at, at + 1800, category='game', app='game.exe')
        else:
            file = binding if day % 2 else 'C:/Work/other.py' if binding else ''
            app = 'code.exe' if day % 2 else 'notepad.exe'
            desk.row(at, at + 1800, app=app, file=file)


def test_wager_round_trip_tracks_real_sqlite_activity(desk):
    now = desk.clock.now()
    desk.tasks[:] = [task(now, target=('app', 'code'))]
    desk.probability = None
    focus_history(desk)
    job = desk.start()
    job.tick()
    offer = job.ledger.open()
    assert offer['kind'] == 'start' and offer['probability'] == .5
    assert job.view()['open'] is None and command('bet') is None
    proposal = shown(desk)
    assert wagers.presentation(proposal) == offer['id']
    assert job.view()['open']['id'] == offer['id']
    assert command('bet') == (True, 'Bet accepted.')
    assert command('bet') is None
    start = now.timestamp()
    desk.row(start, start + 30)
    desk.clock.advance(seconds=31)
    job.tick()
    state = job.view()
    assert (state['me'], state['friday'], state['open']) == (1, 0, None)
    assert state['streak'] == {'side': 'me', 'length': 1}
    assert state['last']['reason'] == 'recorded foreground event'
    saved = desk.start()
    assert saved.view() == state
    assert not saved.ledger.finish(offer['id'], desk.clock.now(), 'me', 'duplicate evaluation')
    desk.clock.advance(seconds=30)
    saved.tick()
    assert 'You got me' in desk.delivered[-1][3]
    assert wagers.presentation(desk.delivered[-1][1]) is None
    answer = asyncio.run(desk.runtime.action('wager_collect', str(offer['id'])))
    assert answer['ok'] and answer['text']
    assert not asyncio.run(desk.runtime.action('wager_collect', str(offer['id'])))['ok']
    assert saved.view()['me'] == 1


def test_real_odds_forecast_and_college_completion(desk, tmp_path, monkeypatch):
    from test_odds import finish_task, save_task

    from services.mind.odds import Odds
    from services.proactive import deadlines

    monkeypatch.setattr(deadlines, 'path', tmp_path / 'deadlines.json')
    monkeypatch.setattr('services.mind.odds_store.token_bytes', lambda n: b'\x09' * n)
    now = desk.clock.now()
    item = save_task(now, when=10)
    policy = desk.runtime.moments
    forecast = Odds(desk.store, desk.bus, policy.settings.odds, classes=lambda *_: [], activity=lambda *_: [])
    job = wagers.Wagers(policy, forecast, activity_on=lambda: False, current_mood=lambda: desk.mood)
    monkeypatch.setattr(wagers, '_live', job)
    job.tick()
    bet = job.ledger.open()
    assert bet['kind'] == 'finish' and bet['basis'] in ('odds_median', 'odds_deadline')
    shown(desk)
    assert command('bet')[0]
    desk.clock.advance(minutes=2)
    finish_task(desk.clock.now(), item)
    job.tick()
    assert job.view()['last'] == {'winner': 'me', 'reason': 'deadline completion timestamp'}


def test_reaction_waits_for_etiquette_after_scoring(desk):
    work = task(desk.clock.now())
    desk.tasks[:] = [work]
    job = desk.start()
    job.tick()
    shown(desk)
    assert command('bet')[0]
    desk.clock.advance(seconds=25)
    desk.tasks[:] = [replace(work, done=True, actual=desk.clock.now().timestamp())]
    job.tick()
    desk.allowed = False
    desk.clock.advance(seconds=25)
    job.tick()
    assert len(desk.delivered) == 1 and job.view()['me'] == 1
    desk.allowed = True
    desk.clock.advance(seconds=job.rules.result_retry_seconds)
    job.tick()
    assert len(desk.delivered) == 2 and 'You got me' in desk.delivered[-1][3]
    desk.clock.advance(seconds=job.rules.result_retry_seconds)
    job.tick()
    assert len(desk.delivered) == 2


@pytest.mark.parametrize(('signal', 'winner'), [('game', 'friday'), ('continuous', 'me'), ('missing', 'void'), ('idle', 'void')])
def test_no_game_resolves_presence_or_complete_coverage(desk, signal, winner):
    desk.tasks[:] = [task(desk.clock.now())]
    desk.probability = None
    focus_history(desk, game=True)
    job = desk.start()
    job.tick()
    assert job.ledger.open()['kind'] == 'no_game'
    shown(desk)
    assert command('bet')[0]
    start = desk.clock.now().timestamp()
    if signal != 'missing':
        desk.row(start, start + (30 if signal == 'game' else 1800),
                 category='game' if signal == 'game' else 'coding', idle=signal == 'idle')
    desk.clock.advance(seconds=30 if signal == 'game' else 1820)
    job.tick()
    view = job.view()
    assert view['last']['winner'] == winner
    assert (view['me'], view['friday']) == (int(winner == 'me'), int(winner == 'friday'))
    assert (view['collect'] is None) == (winner == 'void')


def test_file_change_requires_exact_focused_file_and_clocked_write(desk):
    now = desk.clock.now()
    start = now.timestamp()
    path = 'c:/work/lab.py'
    desk.tasks[:] = [task(now, target=('file', path))]
    desk.probability = None
    focus_history(desk, binding=path)
    desk.file = (1, 1, 12, int((start - 1) * 1e9))
    job = desk.start()
    job.tick()
    shown(desk)
    assert 'recorded edit' in desk.delivered[-1][3] and command('bet')[0]
    desk.file = (1, 2, 16, int((start + 5) * 1e9))
    desk.row(start, start + 10, file='c:/work/elsewhere.py')
    desk.clock.advance(seconds=20)
    job.tick()
    assert job.view()['last'] is None
    desk.file = (1, 3, 18, int((start + 25) * 1e9))
    desk.row(start + 20, start + 30, file=path)
    desk.clock.advance(seconds=20)
    job.tick()
    assert job.view()['last'] == {'winner': 'me', 'reason': 'linked file changed while focused'}
    with desk.store.connection() as db:
        assert path not in str([tuple(row) for row in db.execute('SELECT * FROM wagers')])


@pytest.mark.skipif(os.name != 'nt', reason='Local Windows file metadata')
def test_windows_metadata_obeys_file_and_title_exclusions(desk, tmp_path):
    from services.college.models import focus_key

    source = tmp_path / 'tracked.py'
    source.write_bytes(b'example')
    info = source.stat()
    assert inputs.file_stamp(focus_key(str(source))) == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    for name in ('.env', 'Secret Project.txt'):
        excluded = tmp_path / name
        excluded.write_bytes(b'test fixture')
        assert inputs.file_stamp(focus_key(str(excluded))) is None


@pytest.mark.parametrize(('status', 'winner'), [('completed', 'me'), ('late', 'friday'), ('missing', 'void'), ('unmarked', 'friday')])
def test_deadline_outcomes_from_completion_record(desk, status, winner):
    work = task(desk.clock.now())
    desk.tasks[:] = [work]
    job = desk.start()
    job.tick()
    shown(desk)
    assert command('bet')[0]
    desk.clock.advance(hours=2, seconds=30)
    if status == 'missing':
        desk.tasks.clear()
    elif status in ('completed', 'late'):
        desk.tasks[:] = [replace(work, done=True, actual=work.due.timestamp() + (10 if status == 'late' else -10))]
    job.tick()
    assert job.view()['last']['winner'] == winner


def test_declines_extend_the_gap_and_cap_offers_after_restart(desk):
    now = desk.clock.now()
    desk.tasks[:] = [task(now, str(i)) for i in range(3)]
    rules = {'offer_gap_minutes': 1, 'decline_step_minutes': 2, 'decline_cap_minutes': 10}
    job = desk.start(**rules)
    job.tick()
    shown(desk)
    desk.clock.advance(seconds=3)
    assert command('no')[0]
    desk.clock.advance(seconds=175)
    job.tick()
    assert len(desk.delivered) == 1
    desk.clock.advance(seconds=20)
    job.tick()
    shown(desk)
    assert command('no')[0]
    declined_at = desk.clock.now().timestamp()
    assert len(desk.delivered) == 2
    restarted = desk.start(**rules)
    desk.clock.advance(minutes=6)
    restarted.tick()
    reason, count, declines, next_at = restarted.ledger.eligibility(desk.clock.now(), restarted.rules)
    assert (reason, count, declines) == ('daily offer limit', 2, 2)
    assert next_at == declined_at + 5 * 60
    assert len(desk.delivered) == 2
    feedback = [row['payload'] for row in desk.bus.replay() if row['topic'] == EventName.SUGGESTION_FEEDBACK]
    assert feedback == [{'accepted': False}, {'accepted': False}]


def test_privacy_policy_and_natural_reply_boundaries(desk, monkeypatch):
    desk.tasks[:] = [task(desk.clock.now(), title='Secret Project')]
    job = desk.start()
    desk.connected = False
    job.tick()
    desk.connected = True
    desk.mood = 'grumpy'
    desk.clock.advance(seconds=20)
    job.tick()
    desk.mood = 'playful'
    desk.tier = 3
    desk.clock.advance(seconds=20)
    job.tick()
    assert not desk.delivered and job.ledger.open() is None
    desk.tier = 4
    desk.clock.advance(seconds=20)
    job.tick()
    shown(desk)
    assert 'Secret Project' not in desk.delivered[-1][3]
    assert 'saved deadline' in desk.delivered[-1][3]
    assert 'chance 50%' in command('why wager')[1]
    monkeypatch.setattr('services.automation.intent.is_awaiting_confirmation', lambda: True)
    assert command('no') is None
    with origin_scope(True):
        assert command('bet') is None
        assert command('wagers off') == (False, wagers.LOCAL_ONLY)
    monkeypatch.setattr('services.automation.intent.is_awaiting_confirmation', lambda: False)
    desk.clock.advance(seconds=22)
    assert command('no') is None
    ident = job.ledger.open()['id']
    assert asyncio.run(desk.runtime.action('wager_accept', str(ident)))['ok']
    assert command('wagers off')[0] and job.view() is None
    assert command('wagers on')[0]
    assert job.view()['last'] == {'winner': 'void', 'reason': 'wagers switched off'}


def test_etiquette_and_schedule_block_an_offer(desk):
    now = desk.clock.now()
    desk.tasks[:] = [task(now)]
    desk.blocks[:] = [(now.timestamp(), (now + timedelta(hours=1)).timestamp())]
    job = desk.start()
    job.tick()
    assert job.ledger.open() is None and not desk.delivered
    desk.blocks.clear()
    desk.allowed = False
    job = desk.start()
    job.tick()
    assert job.ledger.open() is None and not desk.delivered
    assert 'focus' in command('why wager')[1]


def test_island_command_is_private_offline_and_never_enters_chat(desk, monkeypatch):
    desk.start()
    bridge = Bridge(runtime=desk.runtime)
    messages = []

    async def send(ws, kind, request_id, **data):
        messages.append((kind, request_id, data))

    monkeypatch.setattr(bridge, 'send', send)
    monkeypatch.setattr(desk.runtime, 'command', lambda *_: pytest.fail('Wager entered chat'))
    asyncio.run(bridge.command(object(), Request(v=1, type='command', id='score', text='wagers'), None))
    kind, ident, result = messages[0]
    assert (kind, ident) == ('command_result', 'score')
    assert result['private'] and not result['allow_speech'] and 'FRIDAY 0' in result['text']


def test_activity_comparisons_require_coverage(desk):
    now = desk.clock.now()
    for day in range(1, 5):
        at = (now - timedelta(days=day)).timestamp()
        desk.row(at + 10, at + 20, category='game')
    assert inputs.comparable('no_game', None, now, now.timestamp() + 600, inputs.settings(), inputs.activity) == (.5, 0)


def test_off_by_default(desk):
    job = desk.start()
    settings = job.policy.settings.model_copy(update={'sensors': job.policy.settings.sensors.model_copy(update={'wagers': False})})
    assert wagers.prepare(SimpleNamespace(settings=settings), None) is None
