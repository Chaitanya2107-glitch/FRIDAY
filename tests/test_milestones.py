"""Milestone records, exactly-once policy delivery, and Wrapped from real local stores."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from test_moments import allow, foundation  # noqa: F401

from core.alive_events import BondTierUp, EventName, OwnerMessage, Sensor
from plugins.activity.store import Store
from services.friday_island_server.runtime import FridayRuntime
from services.mind import milestone_inputs as inputs
from services.mind import milestone_report as reporting
from services.mind import milestones
from services.mind.etiquette import DesktopInputs
from services.mind.moments import IslandNotice, MomentCandidate, MomentPolicy


@pytest.fixture
def desk(foundation, monkeypatch, tmp_path):  # noqa: F811
    clock, store, bus, settings = foundation
    monkeypatch.delenv('FRIDAY_MILESTONES_CONFIG', raising=False)
    cfg = settings(sensors={'milestones': True, 'etiquette': True, 'bond': False, 'push': False},
                   policy={'quiet_hours': None, 'cooldown_seconds': 0})
    options = SimpleNamespace(clock=clock, store=store, bus=bus, delivered=[], shown=True,
                              history=inputs.History(), ready=True)

    def present(*args):
        options.delivered.append(args)
        return options.shown

    options.policy = MomentPolicy(store, bus, cfg, guard=allow, ready=lambda: options.ready,
                                  etiquette_inputs=lambda _: DesktopInputs(idle_seconds=20), present_local=present,
                                  deliver=lambda *_: pytest.fail('A milestone bypassed Etiquette'))
    options.runtime = FridayRuntime(moments=options.policy)
    monkeypatch.setattr(inputs, 'data_root', lambda: tmp_path)
    monkeypatch.setattr(milestones, '_live', None)

    def build(*ids, history=None, **rule_updates):
        rules = reporting.load_rules()
        if ids:
            rules = rules.model_copy(update={'rules': [rule for rule in rules.rules if rule.id in ids]})
        if rule_updates:
            rules = reporting.Rules.model_validate(rules.model_dump() | rule_updates)
        job = milestones.Milestones(store, bus, rules, policy=options.policy,
                                    history=history or (lambda *_args, **_kwargs: options.history),
                                    launches=list, mood=lambda: 'bright')
        milestones.bind(job)
        return job

    options.build = build
    return options


def test_threshold_crossing_presents_once_including_after_restart(desk):
    now = desk.clock.now().timestamp()
    desk.history.marks.extend(inputs.Mark('assignments', now - 3600 + index) for index in range(9))
    one = desk.build('assignments', major_threshold=10)
    one.tick()
    assert not desk.delivered
    desk.clock.advance(minutes=1)
    desk.history.marks.append(inputs.Mark('assignments', desk.clock.now().timestamp()))
    two = desk.build('assignments', major_threshold=10)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda job: job.tick(), (one, two)))
    assert len(desk.delivered) == 1
    feature, proposal, level, text, *_ = desk.delivered[0]
    assert feature == Sensor.MILESTONES and '10 assignments completed' in text and level > 1
    assert milestones.major_notice(desk.store, proposal)
    desk.clock.advance(minutes=20)
    desk.build('assignments', major_threshold=10).tick()
    assert len(desk.delivered) == 1
    with desk.store.connection() as db:
        award = db.execute('SELECT id,state,major FROM milestone_awards').fetchone()
        assert award['state'] == 'delivered'
        key = milestones.delivery_key(award['id'], award['major'])
    assert desk.store.get('milestones', 'metrics')['assignments'] == 10
    duplicate = MomentCandidate(Sensor.MILESTONES, IslandNotice(text), .5, 0, (), key, 'Duplicate threshold test.')
    assert desk.policy.submit(duplicate) is None
    assert len(desk.delivered) == 1
    assert len([row for row in desk.bus.recent() if row['topic'] == 'milestones.earned']) == 1


def test_historical_crossings_are_recorded_quietly(desk):
    now = desk.clock.now().timestamp()
    desk.history.marks.extend(inputs.Mark('assignments', now - 60) for _ in range(11))
    job = desk.build('assignments')
    job.tick()
    assert not desk.delivered and 'Assignments completed · 11' in job.text()
    with desk.store.connection() as db:
        assert db.execute('SELECT state FROM milestone_awards').fetchone()[0] == 'historical'


def test_failed_presentation_can_retry_and_etiquette_can_make_it_wait(desk):
    job = desk.build('first_early')
    desk.history.marks.append(inputs.Mark('early_finishes', desk.clock.now().timestamp()))
    desk.bus.kill_sensor(Sensor.ETIQUETTE)
    job.tick()
    assert not desk.delivered
    desk.store.set('sensors', Sensor.ETIQUETTE, True)
    desk.shown = False
    desk.clock.advance(minutes=2)
    job.tick()
    assert len(desk.delivered) == 1
    desk.shown = True
    desk.clock.advance(minutes=2)
    job.tick()
    desk.clock.advance(minutes=2)
    job.tick()
    assert len(desk.delivered) == 2
    assert 'ahead of a deadline' in desk.delivered[-1][3]


def test_first_use_is_minimized_local_only_and_can_be_paused(desk):
    from services.remote.context import origin_scope

    job = desk.build('features', history=inputs.read)
    with origin_scope(True):
        milestones.note_first('feature', 'focus')
    milestones.note_first('feature', 'notes')
    milestones.note_first('feature', 'notes')
    job.tick()
    assert 'notes' in desk.delivered[-1][3]
    job.switch(False)
    milestones.note_first('feature', 'activity')
    desk.clock.advance(minutes=3)
    job.tick()
    assert not asyncio.run(desk.runtime.action('milestone_wrapped'))['ok']
    with desk.store.connection() as db:
        assert [tuple(row) for row in db.execute('SELECT kind,key FROM milestone_firsts')] == [('feature', 'notes')]
    assert len(desk.delivered) == 1


def test_first_overnight_needs_observed_window_without_large_gaps(desk):
    night = datetime(2026, 11, 25, tzinfo=UTC).timestamp()
    desk.history.desktop = [inputs.Interval(night, night + 2 * 3600), inputs.Interval(night + 3 * 3600, night + 5 * 3600)]
    rules = reporting.load_rules()
    totals = reporting.summarize(desk.history, desk.clock.now(), rules)
    assert totals.values['late_nights'] == 1 and totals.values['all_nighters'] == 0
    desk.history.desktop.append(inputs.Interval(night + 2 * 3600, night + 3 * 3600))
    assert reporting.summarize(desk.history, desk.clock.now(), rules).values['all_nighters'] == 1


def test_calendar_anniversary_on_non_leap_year_and_durable_record(desk):
    desk.clock.value = datetime(2025, 2, 27, 20, tzinfo=UTC)
    job = desk.build('install', install_date=date(2024, 2, 29))
    job.tick()
    assert not desk.delivered
    desk.clock.advance(hours=14)
    job.tick()
    assert '1 year' in desk.delivered[0][3]
    assert 'Days since install · 365' in job.text()
    desk.clock.advance(hours=2)
    job.tick()
    assert len(desk.delivered) == 1


def test_early_finish_uses_deadline_at_completion(desk, tmp_path, monkeypatch):
    from services.proactive import deadline_changes, deadlines

    path = tmp_path / 'deadlines.json'
    monkeypatch.setattr(deadlines, 'path', path)
    now = desk.clock.now()
    row = {'what': 'Computer assignment', 'kind': 'assignment', 'due': '2026-11-25T10:30:00'}
    deadline_changes.complete(row, now)
    row['due'] = '2026-11-25T09:30:00'
    path.write_text(json.dumps([row]), encoding='utf-8')
    assert {mark.metric for mark in inputs.academic(now)} == {'assignments', 'early_finishes'}


def test_first_chat_date_survives_the_original_metadata_receipt(desk):
    desk.bus.configure_foundation(desk.store, desk.policy.settings.sensors.model_copy(update={'owner_message': True}))
    desk.bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(characters=16))
    desk.clock.advance(days=20)
    job = desk.build('chat', history=inputs.read)
    job.tick()
    assert 'Days since first recorded chat · 20' in job.text()
    with desk.store.connection() as db:
        db.execute('DELETE FROM foundation_event_log WHERE topic=?', (EventName.OWNER_MESSAGE,))
    desk.clock.advance(days=1)
    assert 'Days since first recorded chat · 21' in desk.build('chat', history=inputs.read).text()


def test_native_first_launch_only_counts_proven_new_opaque_ids(desk, tmp_path, monkeypatch):
    path = tmp_path / 'native-island.json'
    path.write_text(json.dumps({'recent_apps': [
        {'id': 'native-new', 'last_used': int(desk.clock.now().timestamp()), 'count': 1},
        {'id': 'date-unknown', 'last_used': int(desk.clock.now().timestamp()), 'count': 2},
    ]}), encoding='utf-8')
    monkeypatch.setattr('services.friday_island_server.config.config_path', lambda: path)
    job = desk.build('new_apps', history=inputs.read)
    job.launches = inputs.native_first_launches
    assert asyncio.run(desk.runtime.action('milestone_launch'))['ok']
    assert job.report('')['metrics']['apps_first_launched'] == 1
    assert job.report('')['metrics']['apps_first_launched'] == 1
    with desk.store.connection() as db:
        rows = db.execute("SELECT key FROM milestone_firsts WHERE kind='app'").fetchall()
        assert len(rows) == 1 and rows[0]['key'] != 'native-new' and len(rows[0]['key']) == 64


def test_wrapped_aggregates_and_exports_existing_sources(desk, tmp_path, monkeypatch):
    from services.proactive import deadlines

    desk.clock.value = datetime(2026, 12, 12, 12, tzinfo=UTC)
    start = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
    academic = tmp_path / 'deadlines.json'
    academic.write_text(json.dumps([
        {'what': 'Private assignment label', 'kind': 'assignment', 'done': True,
         'completed_at': '2026-12-01T13:00:00', 'due': '2026-12-01T15:00:00'},
        {'what': 'Exam fixture', 'kind': 'exam', 'done': True,
         'completed_at': '2026-12-02T16:00:00', 'due': '2026-12-02T15:00:00'},
        {'what': 'Old done record without time', 'kind': 'assignment', 'done': True, 'due': '2026-12-03T16:00:00'},
    ]), encoding='utf-8')
    monkeypatch.setattr(deadlines, 'path', academic)
    source = tmp_path / 'plugins/focus/focus.json'
    source.parent.mkdir(parents=True)
    rows = [{'session_id': 'focus-1', 'segments': [[start + 3600, start + 5400], [start + 6000, start + 7200]], 'completed': True},
            {'session_id': 'focus-2', 'segments': [[start + 86400 + 36000, start + 86400 + 37800]], 'completed': True},
            {'session_id': 'phone-focus', 'segments': [[start + 7200, start + 8400]], 'completed': True, 'remote_origin': True}]
    source.write_text(json.dumps({'history': rows}), encoding='utf-8')
    activity = Store(tmp_path / 'plugins/activity/activity.sqlite3')
    try:
        def save(a, b, *, app='code.exe', category='coding', idle=False):
            activity.save_timeline(a, b, (app, 'Page', 'discard private window', 'C:/private.txt', 'Rain Song', 'Local Artist',
                                          idle, 'on', category), None)

        save(start - 600, start + 1200)
        save(start + 1300, start + 7200)
        save(start + 86400 + 36000, start + 86400 + 37800, app='notepad.exe')
        save(start + 90000, start + 94000, app='blocked.exe', category='private')
        save(start + 95000, start + 96000, app='idle.exe', idle=True)
    finally:
        activity.close()
    desk.store.migrate("""
        CREATE TABLE wager_outcomes(wager_id INTEGER PRIMARY KEY,at REAL,winner TEXT);
        CREATE TABLE body_double_sessions(id TEXT,started REAL,ended REAL,focus_seconds REAL,completed INTEGER);
        CREATE TABLE joke_callbacks(id INTEGER PRIMARY KEY);
        CREATE TABLE joke_uses(proposal INTEGER, callback INTEGER,seen REAL,outcome TEXT);
        CREATE TABLE joke_decisions(id INTEGER PRIMARY KEY,at REAL,callback INTEGER,action TEXT,inputs TEXT);
        INSERT INTO joke_callbacks VALUES(1);
    """)
    with desk.store.connection() as db:
        db.executemany('INSERT INTO wager_outcomes VALUES(?,?,?)', [(1, start + 5000, 'me'), (2, start + 5000, 'friday'), (3, start + 6000, 'void')])
        db.execute('INSERT INTO body_double_sessions VALUES(?,?,?,?,?)', ('one', start, start + 1800, 1800, 1))
        db.execute('INSERT INTO joke_uses VALUES(?,?,?,?)', (8, 1, start - 5, 'liked'))
        db.execute('INSERT INTO joke_decisions(at,callback,action,inputs) VALUES(?,?,?,?)',
                   (start + 60, 1, 'liked', json.dumps({'proposal': 8, 'resolved_at': start + 30})))
    desk.bus.configure_foundation(desk.store, desk.policy.settings.sensors.model_copy(update={'bond': True}))
    desk.bus.publish(EventName.BOND_TIER_UP, BondTierUp(previous=0, tier=1))
    job = desk.build(history=inputs.read)
    job.first('chat', 'chat')
    response = asyncio.run(desk.runtime.action('milestone_wrapped', '2026-12'))
    assert response['ok']
    view = response['report']
    assert view['month'] == '2026-12' and view['busiest_day'] == '2026-12-01'
    assert view['busiest_seconds'] == 7100 and view['favourite_app'] == 'code'
    assert view['apps'] == [{'name': 'code', 'seconds': 7100}, {'name': 'notepad', 'seconds': 1800}]
    assert view['favourite_song'] == 'Rain Song · Local Artist'
    metrics = view['metrics']
    assert {key: metrics[key] for key in ('assignments', 'exams', 'early_finishes', 'focus_sessions', 'longest_focus_minutes',
                                          'jokes', 'best_focus_streak', 'late_nights', 'bets_won', 'bets_lost', 'body_doubles',
                                          'bond_tier_ups')} == {
        'assignments': 1, 'exams': 1, 'early_finishes': 1, 'focus_sessions': 2, 'longest_focus_minutes': 30,
        'jokes': 1, 'best_focus_streak': 2, 'late_nights': 1, 'bets_won': 1, 'bets_lost': 1, 'body_doubles': 1, 'bond_tier_ups': 1,
    }
    assert metrics['focus_hours'] == pytest.approx(4 / 3)
    assert 'active days' in view['take']
    export = asyncio.run(desk.runtime.action('milestone_export', '2026-12'))
    assert export['ok']
    report = (tmp_path / 'reports/FRIDAY-wrapped-2026-12.md').read_text(encoding='utf-8')
    assert report == reporting.markdown(view) and 'Rain Song' in report and 'discard private window' not in report
    assert 'Private assignment label' not in report and 'private.txt' not in report
    assert not asyncio.run(desk.runtime.action('milestone_export', '../outside'))['ok']
    with desk.store.connection() as db:
        assert db.execute('SELECT at FROM milestone_firsts WHERE kind=\'chat\'').fetchone()[0] == desk.clock.now().timestamp()


def test_records_cli_is_offline(desk, tmp_path, monkeypatch, capsys):
    from interfaces.cli import friday

    monkeypatch.setattr('core.alive_config.load_settings', lambda: desk.policy.settings)
    monkeypatch.setattr('core.state_store.StateStore', lambda _: desk.store)
    monkeypatch.setattr('services.proactive.deadlines.path', tmp_path / 'no-deadlines.json')
    monkeypatch.setattr('services.friday_island_server.config.config_path', lambda: tmp_path / 'no-island.json')
    monkeypatch.setattr(friday, 'ask', lambda *_: pytest.fail('friday records entered the model route'))
    assert friday.main(['records'], None) == 0
    assert 'FRIDAY records' in capsys.readouterr().out
