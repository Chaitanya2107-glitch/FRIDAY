"""Clock-driven Routine coverage with real SQLite and the shared Moments policy."""
import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_moments import (  # noqa: F401  # Pytest discovers the imported fixture.
    allow,
    foundation,
)

from core.alive_events import Sensor
from plugins.activity.timeline import Reading
from services.activity import routine_inputs
from services.activity.routine_model import Span, Week, hours, load_settings, slot
from services.mind import routine
from services.mind.bond import Profile
from services.mind.bond_settings import SCORES
from services.mind.bond_settings import load_settings as load_bond
from services.mind.etiquette import DesktopInputs
from services.mind.moments import MomentPolicy
from services.remote.context import origin_scope

NIGHT = datetime(2026, 11, 25, 23, 40, tzinfo=UTC)


def interval(start, end, state):
    return Span(start.timestamp(), end.timestamp(), state)


def regular(now, days=17):
    rows = []
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for ago in range(days, 0, -1):
        before = day - timedelta(days=ago)
        rows += [interval(before + timedelta(hours=8), before + timedelta(hours=11), 'coding'),
                 interval(before + timedelta(hours=15), before + timedelta(hours=17), 'study'),
                 interval(before + timedelta(hours=21), before + timedelta(hours=31), 'away')]
    return rows


@pytest.fixture
def desktop(foundation, monkeypatch):  # noqa: F811  # The imported fixture is injected by pytest.
    clock, store, bus, settings = foundation
    clock.value = NIGHT
    delivered, blocks = [], []
    rows = regular(NIGHT) + [interval(NIGHT - timedelta(minutes=25), NIGHT, 'coding')]
    permit = {'care': True, 'input': DesktopInputs(idle_seconds=20)}

    def start(*, quiet=None, enabled=True, with_etiquette=True):
        alive = settings(sensors={'routine': enabled, 'bond': True, 'etiquette': with_etiquette, 'push': False},
                         policy={'quiet_hours': quiet, 'cooldown_seconds': 0})
        bond = load_bond()
        bond = bond.model_copy(update={'opt_in': bond.opt_in | {'unprompted_checkins': True, 'late_night_concern': True}})
        policy = MomentPolicy(
            store, bus, alive, guard=allow, bond_settings=bond, etiquette_inputs=lambda _: permit['input'],
            deliver=lambda *_: pytest.fail('Routine bypassed Etiquette'),
            present_local=lambda *args: delivered.append(args) is None,
        )
        scores = dict.fromkeys(SCORES, 30.)
        monkeypatch.setattr(policy.bond, 'profile', lambda **_: Profile(True, scores, 3 if permit['care'] else 0, 25))
        job = routine.Routine(policy, load_settings(),
                              activity=lambda start, end, **_: [Span(max(start, row.start), min(end, row.end), row.state)
                                                                for row in rows if start < row.end and row.start < end],
                              active=lambda: True, schedule=lambda *_args, **_kwargs: blocks)
        monkeypatch.setattr(routine, '_live', job)
        return job

    return clock, store, bus, start, rows, delivered, blocks, permit


def test_two_weeks_score_a_night_and_early_history_stays_silent():
    cfg = load_settings()
    current = interval(NIGHT - timedelta(minutes=25), NIGHT, 'coding')
    for days in (7, 13):
        assert Week(cfg, regular(NIGHT, days), NIGHT).score(current, NIGHT)[0] is None
    model = Week(cfg, regular(NIGHT), NIGHT)
    score, reason = model.score(current, NIGHT)
    assert reason == 'scored'
    assert score.expected == 'away' and score.expected_probability > .9
    assert score.normalized > cfg.surprise_threshold
    assert len(model.dates[slot(NIGHT)]) >= 2 and score.calibration_points >= cfg.min_calibration_points
    sparse = regular(NIGHT, 17)[::24]
    assert Week(cfg, sparse, NIGHT).score(current, NIGHT)[0] is None


def test_exposure_splits_hours_and_transitions_require_contiguity():
    base = datetime(2026, 11, 25, 10, tzinfo=UTC)
    rows = [interval(base - timedelta(minutes=15), base + timedelta(minutes=15), 'coding'),
            interval(base + timedelta(minutes=15), base + timedelta(minutes=45), 'study'),
            interval(base + timedelta(minutes=46), base + timedelta(hours=1), 'media')]
    model = Week(load_settings(), rows, base + timedelta(hours=2))
    assert model.buckets[slot(base) - 1]['coding'] == 900
    assert model.buckets[slot(base)]['coding'] == 900
    assert model.transitions[(slot(base), 'coding')]['study'] == 1
    assert model.transitions[(slot(base), 'study')]['media'] == 0
    assert [seconds for _, seconds, _ in hours(rows[0].start, rows[0].end, UTC)] == [900, 900]


def test_same_state_dwell_and_rare_transition_increase_surprise():
    now = NIGHT.replace(hour=10, minute=50)
    anchor = now.replace(hour=10, minute=0)
    history = []
    for days in reversed(range(1, 22)):
        day = anchor - timedelta(days=days)
        history += [interval(day, day + timedelta(minutes=20), 'coding'),
                    interval(day + timedelta(minutes=20), day + timedelta(minutes=40), 'study'),
                    interval(day + timedelta(minutes=45), day + timedelta(hours=1), 'media')]
    cfg = load_settings().model_copy(update={'min_day_minutes': 20})
    model = Week(cfg, history, now)
    short, _ = model.score(interval(anchor, anchor + timedelta(minutes=15), 'coding'), now)
    long, _ = model.score(interval(anchor, now, 'coding'), now)
    assert long.dwell < short.dwell and long.raw > short.raw
    model = Week(cfg, history + [interval(anchor, anchor + timedelta(minutes=20), 'coding')], now)
    rare, _ = model.score(interval(anchor + timedelta(minutes=20), now, 'media'), now)
    assert rare.transition < rare.activity


def test_night_alert_once_across_app_changes_midnight_and_restart(desktop):
    clock, store, _, start, rows, delivered, _, _ = desktop
    job = start()
    job.tick()
    assert len(delivered) == 1
    assert 'Everything okay?' in delivered[0][3]
    clock.advance(minutes=35)
    rows.append(interval(clock.now() - timedelta(minutes=20), clock.now(), 'study'))
    job.tick()
    start().tick()
    assert len(delivered) == 1
    with store.connection() as db:
        assert [(row['key'], row['status']) for row in db.execute('SELECT * FROM routine_episodes')] == [
            ('routine.night.2026-11-25', 'sent')]


def test_quiet_hours_defer_until_morning(desktop):
    clock, store, _, start, rows, delivered, _, _ = desktop
    job = start(quiet={'start': '22:00', 'end': '07:00'})
    job.tick()
    assert not delivered
    with store.connection() as db:
        assert db.execute('SELECT status FROM routine_episodes').fetchone()[0] == 'pending'
    clock.advance(hours=8)
    rows.append(interval(clock.now() - timedelta(minutes=15), clock.now(), 'coding'))
    job.tick()
    assert len(delivered) == 1 and 'were at the desk' in delivered[0][3]


def test_a_pending_notice_is_removed_if_its_activity_is_wiped(desktop):
    clock, store, _, start, rows, delivered, _, _ = desktop
    job = start(quiet={'start': '22:00', 'end': '07:00'})
    job.tick()
    rows.pop()
    clock.advance(hours=8)
    rows.append(interval(clock.now() - timedelta(minutes=15), clock.now(), 'coding'))
    job.tick()
    assert not delivered
    with store.connection() as db:
        assert db.execute('SELECT status FROM routine_episodes').fetchone()[0] == 'removed'


def test_schedule_bond_etiquette_and_kill_switch_preserve_silence(desktop):
    clock, _, bus, start, _, delivered, blocks, permit = desktop
    blocks.append(routine_inputs.Block(clock.now().timestamp() - 60, clock.now().timestamp() + 60, 'exam'))
    job = start()
    job.tick()
    assert not delivered
    blocks.clear()
    permit['care'] = False
    start().tick()
    assert not delivered
    permit['care'] = True
    clock.advance(minutes=11)
    start(with_etiquette=False).tick()
    assert not delivered
    bus.kill_sensor(Sensor.ROUTINE)
    job = start()
    job.activity = lambda *_: pytest.fail('Disabled Routine opened the activity log.')
    job.tick()
    assert not delivered


@pytest.mark.parametrize(('words', 'reaction'), [('exam tomorrow', 'exam'), ('I’m fine', 'dismissed'),
                                                ('stop asking', 'dismissed')])
def test_feedback_requires_visible_local_proposal_and_is_learned_once(desktop, words, reaction):
    _, store, _, start, _, delivered, _, _ = desktop
    job = start()
    job.tick()
    assert asyncio.run(routine.local_command(words)) is None
    proposal = delivered[0][1]
    assert job.policy.etiquette.feedback(proposal, 'shown')
    with origin_scope(True):
        assert asyncio.run(routine.local_command(words)) is None
        assert asyncio.run(routine.local_command('routine')) == (False, routine.LOCAL_ONLY)
    assert 'Normalized surprise' in asyncio.run(routine.local_command('why did you do that'))[1]
    assert asyncio.run(routine.local_command(words))[0]
    assert asyncio.run(routine.local_command(words)) == (True, 'That check-in already has your feedback.')
    with store.connection() as db:
        assert db.execute('SELECT reaction FROM routine_episodes').fetchone()[0] == reaction
        pattern = db.execute('SELECT * FROM routine_preferences').fetchone()
        assert (pattern['increase'] > 0) == (reaction == 'dismissed')
        assert (pattern['explained_until'] > 0) == (reaction == 'exam')
        assert db.execute("SELECT COUNT(*) FROM routine_reviews WHERE action='feedback'").fetchone()[0] == 1
    assert words.encode() not in store.path.read_bytes()


def test_exam_explanation_suppresses_following_night(desktop):
    clock, store, _, start, rows, delivered, _, _ = desktop
    job = start()
    job.tick()
    assert job.policy.etiquette.feedback(delivered[0][1], 'shown')
    assert asyncio.run(routine.local_command('exam tomorrow'))[0]
    clock.advance(days=1)
    rows.append(interval(clock.now() - timedelta(minutes=25), clock.now(), 'study'))
    job.tick()
    with store.connection() as db:
        why = json.loads(db.execute("SELECT evidence FROM routine_reviews WHERE action='silent' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert why['reason'] == 'already explained'
    assert len(delivered) == 1


def test_cli_grid_is_read_only_offline_and_marks_schedule(desktop, monkeypatch, capsys):
    from interfaces.cli import friday

    clock, _, _, start, _, _, blocks, _ = desktop
    start()
    exam = clock.now().replace(hour=12, minute=0)
    blocks.append(routine_inputs.Block(exam.timestamp(), (exam + timedelta(hours=1)).timestamp(), 'exam'))
    monkeypatch.setattr(friday, 'ask', lambda *_: pytest.fail('The routine grid must stay entirely offline.'))
    assert friday.main(['routine'], None) == 0
    result = capsys.readouterr().out
    assert all(word in result for word in ('Mon', 'Sun', 'Code', 'Away', 'Exam*', 'No observation'))
    assert len([line for line in result.splitlines() if line[:2].isdigit()]) == 24


def test_island_command_bypasses_chat_and_remote_conversation_is_refused(desktop, monkeypatch):
    from services.friday_island_server.server import Bridge, Request
    from services.remote import conversation

    _, _, _, start, _, _, _, _ = desktop
    start()
    bridge = Bridge(runtime=object())
    frames = []

    async def forbidden(*_args, **_kwargs):
        pytest.fail('Private Routine command reached prediction or a provider.')

    async def send(_ws, frame_type, _id, **data):
        frames.append((frame_type, data))

    monkeypatch.setattr(bridge.tools, 'outcome', forbidden)
    monkeypatch.setattr(bridge, 'send', send)
    asyncio.run(bridge.command(object(), Request(v=1, type='command', id='routine', text='routine'), None))
    kind, reply = frames[0]
    assert kind == 'command_result' and reply['private'] and not reply['allow_speech']
    assert 'Weekly routine' in reply['text']
    monkeypatch.setattr(conversation, 'complete_with_failover', forbidden)
    assert asyncio.run(conversation.answer('routine')).content == routine.LOCAL_ONLY


def test_source_selects_categories_preserves_gaps_and_ignores_coarse_history(tmp_path, monkeypatch):
    from plugins.activity.store import Store
    from services import plugin_runtime, plugin_storage

    monkeypatch.setattr(plugin_runtime, 'current_manager', lambda: None)
    monkeypatch.setattr(plugin_storage, 'user_data_dir', lambda: tmp_path)
    store = Store(tmp_path / 'plugins/activity/activity.sqlite3')
    code = Reading('editor.exe', 'Editor', 'private file marker', '', '', '', False, 'on', 'coding')
    try:
        store.save({'start': 110, 'end': 130, 'process': 'app', 'app_name': 'App', 'category': 'coding'})
        store.save_timeline(100, 110, code, None)
        store.save_timeline(130, 140, code._replace(idle=True, screen='locked'), None)
        assert routine_inputs.activity(90, 150) == [Span(100, 110, 'coding'), Span(130, 140, 'away')]
        store.wipe_range(100, 110)
        assert routine_inputs.activity(90, 150) == [Span(130, 140, 'away')]
    finally:
        store.close()


def test_confirmed_class_labels_only_observed_inactive_time(monkeypatch):
    from services.proactive import attendance, timetable

    base = NIGHT.replace(hour=10, minute=0)
    mark = {'date': base.date().isoformat(), 'subject': 'Physics lab', 'start': '10:15', 'attended': True}
    unconfirmed = {'subject': 'Physics lecture', 'start': '11:00', 'end': '12:00'}
    confirmed = {'subject': mark['subject'], 'start': '10:15', 'end': '11:00'}
    monkeypatch.setattr(attendance, 'load', lambda: {'records': [mark], 'holidays': []})
    monkeypatch.setattr(routine_inputs, 'facts', list)
    monkeypatch.setattr(timetable, 'classes_for_date', lambda day, **_: [confirmed, unconfirmed])
    blocks = routine_inputs._confirmed_classes(base.timestamp(), (base + timedelta(hours=2)).timestamp(), UTC)
    rows = [interval(base, base + timedelta(minutes=30), 'away'),
            interval(base + timedelta(minutes=40), base + timedelta(minutes=45), 'coding'),
            interval(base + timedelta(minutes=50), base + timedelta(hours=2), 'away')]
    labelled = routine_inputs._label_classes(rows, blocks)
    assert labelled == [
        interval(base, base + timedelta(minutes=15), 'away'),
        interval(base + timedelta(minutes=15), base + timedelta(minutes=30), 'class'),
        rows[1],
        interval(base + timedelta(minutes=50), base + timedelta(hours=1), 'class'),
        interval(base + timedelta(hours=1), base + timedelta(hours=2), 'away'),
    ]
    assert Week(load_settings(), labelled, base + timedelta(hours=2)).buckets[slot(base)]['class'] == 1500
