import asyncio
import json
import logging
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from random import Random
from types import SimpleNamespace

import pytest

from core.alive_events import AppSwitched, EventName, MoodChanged, Sensor
from core.config import config
from services.memory.semantic import SemanticMemory
from services.mind import dream
from services.mind.brain_memory import BrainMemory
from services.mind.cognition import Cognition
from services.mind.consolidation import Consolidation
from services.mind.dream_grammar import Ingredient, collect, generate
from services.mind.dream_maintenance import Maintenance
from services.mind.inner_weather import MoodState
from services.mind.moments import MomentPolicy
from services.remote.context import origin_scope
from test_moments import allow, foundation


@pytest.fixture
def nightly(foundation, tmp_path, monkeypatch):
    clock, store, bus, settings = foundation
    cfg = settings(sensors={'dream': True, 'activity': True, 'task': True, 'affect': True, 'jokes': True,
                            'bond': True, 'bond_mentions': True},
                   policy={'quiet_hours': None}, dream={'delivery_probability': 1.0, 'sensitive_terms': ['Cedar Plan']})
    lines = []
    policy = MomentPolicy(store, bus, cfg, deliver=lambda text, _: not lines.append(text), guard=allow)
    memory = SemanticMemory(str(tmp_path / 'friday.db'))
    consolidation = Consolidation(Cognition(store.path))
    handler = RotatingFileHandler(tmp_path / 'friday.log', backupCount=2, maxBytes=1024, encoding='utf-8')
    maintenance = Maintenance(store.path, memory, consolidation, cfg.dream, handlers=lambda: [handler])
    job = dream.DreamJob(policy, maintenance=maintenance, idle=lambda: 0, approved=lambda: True)
    monkeypatch.setattr(config, 'COGNITION_ENABLED', True)
    monkeypatch.setattr(dream.cognition, 'path', store.path)
    monkeypatch.setattr('services.mind.emotion.local_inner_weather',
                        lambda: SimpleNamespace(store=store, published=MoodState(.1, .2, .3, 'playful', .5),
                                                payload=lambda: None))
    monkeypatch.setattr('services.proactive.deadlines.load', lambda **_: [])
    try:
        yield clock, store, bus, policy, job, lines, handler
    finally:
        handler.close()


def dated_material(clock, bus, monkeypatch):
    current = clock.now()
    clock.advance(days=-1)
    yesterday = clock.now().date()
    bus.publish(EventName.APP_SWITCHED, AppSwitched('coding'))
    bus.publish(EventName.APP_SWITCHED, AppSwitched('coding'))
    clock.advance(hours=1)
    bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('positive'))
    clock.value = current
    bus.publish(EventName.APP_SWITCHED, AppSwitched('games'))
    monkeypatch.setattr('services.proactive.deadlines.load', lambda **_: [
        {'what': 'Physics essay', 'due': f'{yesterday}T20:00:00'},
        {'what': 'Cedar Plan', 'due': f'{yesterday}T21:00:00'},
        {'what': 'Meeting', 'due': f'{current.date()}T13:00:00'},
    ])


def test_seeded_candidates_fit_the_weirdness_limit(nightly):
    clock, _, _, policy, *_ = nightly
    now = clock.now().timestamp()
    items = [Ingredient(label, 'activity', Sensor.ACTIVITY, 1, now - index)
             for index, label in enumerate(('Coding', 'a microscope', 'a deadline', 'Ｃｅｄａｒ–Ｐｌａｎ'), 1)]
    span = now - 15, now
    cfg = policy.settings.dream
    result = generate(items, [], span, 'silly', cfg, Random(12))
    assert result == generate(items, [], span, 'silly', cfg, Random(12))
    assert len(result.ingredients) == 3 and result.text
    assert 'in a laptop' in result.text and 'You,' in result.text and 'Me,' in result.text
    assert 'Ｃｅｄａｒ' not in result.text
    assert result.receipt['blocked_ingredients'] == 1
    draws = result.receipt['candidates']
    assert len(draws) == cfg.candidate_count
    assert draws[result.receipt['selected']]['weirdness'] == max(row['weirdness'] for row in draws if not row['withheld'])
    banned = cfg.model_copy(update={'sensitive_terms': ['laptop']})
    rejected = generate(items[:3], [], span, 'silly', banned, Random(12))
    assert rejected.text is None
    assert rejected.receipt['action'] == 'no_safe_candidate'


def test_history_uses_yesterday_and_requires_consent(nightly, monkeypatch, capsys):
    from interfaces.cli.friday import main

    clock, store, bus, policy, job, *_ = nightly
    dated_material(clock, bus, monkeypatch)
    assert job.tick(first_launch=True).due_today == 1
    with store.connection() as db:
        row = db.execute('SELECT * FROM dreams').fetchone()
        names = {i['label'] for i in json.loads(row['ingredients'])}
        assert names == {'coding', 'glee', 'a deadline'}
        assert row['mood'] == 'silly'
        assert all(item in row['text'] for item in names)
        assert row['date'] == (clock.now().date() - timedelta(days=1)).isoformat()
        assert 'Cedar Plan' not in row['text'] + row['ingredients'] + row['receipt']
        assert row['started'] == row['finished'] == clock.now().timestamp()
    assert [e['payload']['ingredients'] for e in bus.replay() if e['topic'] == EventName.DREAM_COMPLETED] == [3]
    assert main(['dreams'], None) == 0
    output = capsys.readouterr().out
    assert row['text'] in output and '1 due the next day' in output
    assert main(['dreams', 'off'], None) == 0
    clock.advance(days=1)
    assert job.tick(first_launch=True) is None
    monkeypatch.setattr(dream, 'load_settings', lambda: policy.settings)
    assert main(['dreams', 'on'], None) == 0
    assert job.tick(first_launch=True) is not None


def test_named_ingredients_need_bond_and_exclude_out_of_day(nightly, monkeypatch):
    clock, store, bus, policy, _, *_ = nightly
    today = clock.now()
    end = today.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    at = (start + timedelta(hours=12)).timestamp()
    tier = policy.settings.dream.personal_bond_tier
    labels = {
        'alex': SimpleNamespace(kind='person', name='Alex', aliases=[]),
        'cedar': SimpleNamespace(kind='project', name='Cedar Plan', aliases=[]),
        'cached': SimpleNamespace(kind='person', name='Older mention', aliases=[]),
    }
    profile = SimpleNamespace(tier=tier)
    monkeypatch.setattr(policy.bond, 'profile', lambda **_: profile)
    monkeypatch.setattr(policy.bond, 'allows', lambda _style, level, **_: profile.tier >= level)
    monkeypatch.setattr(policy.bond, 'settings', SimpleNamespace(labels=labels, mention_daily_cap=4))
    with store.connection() as db:
        db.executemany('INSERT INTO bond_mentions VALUES(?,?,?,?)',
                       [('alex', 3, start.date().isoformat(), 3), ('cedar', 8, start.date().isoformat(), 8),
                        ('cached', 4, today.date().isoformat(), 4)])
        policy.bond._mentions(db, today.date().isoformat(), ['alex'])
        db.execute("INSERT INTO joke_callbacks(stage,fingerprint,label,origin,context,created,updated,freshness) "
                   "VALUES(0,'callback','The Cursed Mug',0,'{}',?,?,.8)", (at - 86400, at))
        db.execute("INSERT INTO joke_uses VALUES(1,1,1,2,?,'accepted')", (at,))
    items, peaks, *_ = collect(policy, start, end)
    ctx = policy.settings.dream
    assert {i.label for i in items} == {'Alex', 'Cedar Plan', 'The Cursed Mug'}
    assert next(i for i in items if i.kind == 'joke').count == 1
    assert generate(items, peaks, (start.timestamp(), end.timestamp()), 'cosy', ctx, Random(7)).text is None
    profile.tier = 0
    assert not collect(policy, start, end)[0]


def test_idle_and_launch_share_one_atomic_day_claim(nightly):
    clock, store, _, _, job, *_ = nightly
    clock.value = clock.now().replace(hour=2)
    assert job.tick() is None
    job.idle = lambda: job.config.idle_seconds
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [t.result() for t in (pool.submit(job.tick), pool.submit(job.tick, first_launch=True))]
    assert sum(report is not None for report in results) == 1
    assert dream.DreamJob(job.policy, maintenance=job.maintenance).tick(first_launch=True) is None
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM dreams').fetchone()[0] == 1
    clock.advance(days=1, hours=11)
    assert job.tick() is None
    assert job.tick(first_launch=True) is not None


def test_first_morning_brief_catches_up_after_sleep(nightly, monkeypatch, tmp_path):
    from services.proactive import deadlines
    from services.proactive.deadline_store import read

    clock, store, _, _, job, *_ = nightly
    monkeypatch.setattr(deadlines, 'path', tmp_path / 'deadlines.json')
    now = clock.now()
    monkeypatch.setattr(deadlines, 'load', lambda **_: read(deadlines.path))
    deadlines.add('Paper', (now + timedelta(days=2)).replace(tzinfo=None), (now - timedelta(days=1)).replace(tzinfo=None))
    assert job.tick() is None
    job.note_morning(now.date().isoformat())
    assert job.tick() is not None
    with store.connection() as db:
        assert db.execute('SELECT trigger FROM dreams').fetchone()[0] == 'morning catch-up'
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    assert [item.kind for item in collect(job.policy, end - timedelta(days=1), end)[0]] == ['deadline']


def test_maintenance_counts_and_backups_match_disk(nightly):
    clock, store, _, _, job, _, handler = nightly
    maintenance = job.maintenance
    with closing(maintenance.memory._connect()) as db, db:
        db.executemany('INSERT INTO memories(text,vector,source,created_at) VALUES(?,?,?,?)',
                       [('Question', b'\0' * 4, kind, '2026-11-24') for kind in ('learned', 'learned', 'told', 'told')])
    yesterday = clock.now() - timedelta(days=1)
    brain = BrainMemory(maintenance.consolidation.store)
    brain.remember('Started the diagram.', question='How is the lab going?', now=yesterday)
    brain.remember('Finished labeling the diagram.', question='How is the lab going?', now=yesterday + timedelta(hours=2))
    with maintenance.consolidation._db() as db:
        db.execute("INSERT INTO consolidated_sources VALUES('owner_episode:999','{}','{}')")
        db.execute('CREATE TABLE temp_space(blob BLOB)')
        db.execute('INSERT INTO temp_space VALUES(zeroblob(200000))')
        db.execute('DELETE FROM temp_space')
    maintenance.directory.mkdir()
    old = maintenance.directory / '2026-10-01-cognition.sqlite3'
    old.write_bytes(b'test backup to remove')
    keep = maintenance.directory / 'notes.txt'
    keep.write_text('test file to retain', encoding='utf-8')
    handler.handle(logging.makeLogRecord({'msg': 'One test log line'}))
    report = job.tick(first_launch=True)
    assert (report.backups, report.duplicates_removed, report.threads_created, report.orphans_removed) == (2, 1, 1, 1)
    assert report.databases_vacuumed == 2 and report.bytes_reclaimed > 0
    assert report.logs_rotated == 1 and not report.issues
    assert report.backups_pruned == 1 and not old.exists() and keep.is_file()
    assert (store.path.parent / 'friday.log.1').read_text(encoding='utf-8').strip() == 'One test log line'
    copies = sorted(maintenance.directory.glob('*.sqlite3'))
    assert len(copies) == 2
    for backup in copies:
        with closing(sqlite3.connect(backup)) as db:
            assert db.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
            if backup.name.endswith('-memory.sqlite3'):
                assert db.execute('SELECT COUNT(*) FROM memories').fetchone()[0] == 4
    with closing(maintenance.memory._connect()) as db:
        assert db.execute('SELECT source FROM memories ORDER BY id').fetchall() == [('learned',), ('told',), ('told',)]
    assert len(maintenance.consolidation.evidence()) == 1
    with maintenance.consolidation._db() as db:
        assert not db.execute("SELECT 1 FROM consolidated_sources WHERE ref='owner_episode:999'").fetchone()


def test_failed_backup_preserves_its_source(nightly, monkeypatch):
    _, store, _, _, job, *_ = nightly
    maintenance = job.maintenance
    with closing(maintenance.memory._connect()) as db, db:
        db.executemany('INSERT INTO memories(text,vector,source,created_at) VALUES(?,?,?,?)',
                       [('Duplicate', b'\0' * 4, 'episode', '2026-11-24')] * 2)
    original = maintenance._backup

    def backup(path, destination):
        if path != store.path:
            raise sqlite3.OperationalError('busy')
        original(path, destination)

    monkeypatch.setattr(maintenance, '_backup', backup)
    report = job.tick(first_launch=True)
    assert report.backups == report.databases_vacuumed == 1 and 'memory backup' in report.issues
    assert report.duplicates_removed == 0
    with closing(maintenance.memory._connect()) as db:
        assert db.execute('SELECT COUNT(*) FROM memories').fetchone()[0] == 2


def test_morning_briefing_offers_a_single_combined_moment(nightly, monkeypatch, tmp_path):
    from briefing_fakes import make_brief

    clock, store, bus, policy, job, lines, _ = nightly
    dated_material(clock, bus, monkeypatch)
    job.tick(first_launch=True)
    job.deliver()
    assert not lines
    monkeypatch.setattr(dream, '_active', job)
    local = SimpleNamespace(now=lambda: clock.now().replace(tzinfo=None))
    brief, _, api = make_brief(tmp_path, clock=local)
    with origin_scope(True):
        dream.briefing_ready(clock.now().date().isoformat())
    job.deliver()
    assert not lines
    ordinary = brief.request('morning')
    assert ordinary['ok']
    assert api.payloads('ui.card')[0]['body'] == ordinary['text']
    assert 'in a laptop' not in ordinary['text']
    job.deliver()
    job.deliver()
    assert len(lines) == 1
    assert 'in a laptop' in lines[0] and '\n1/1 backups' in lines[0]
    assert 'opted-in ingredients' in policy.why_last()
    with store.connection() as db:
        assert db.execute('SELECT decision FROM dream_mornings').fetchone()[0] == 'offered'


def test_rate_limit_reuses_the_recorded_decision(nightly, monkeypatch):
    clock, store, bus, _, job, lines, _ = nightly
    dated_material(clock, bus, monkeypatch)
    job.config = job.config.model_copy(update={'delivery_probability': 0.})
    job.tick(first_launch=True)
    job.note_morning(clock.now().date().isoformat())
    job.deliver()
    job.config = job.config.model_copy(update={'delivery_probability': 1.})
    job.deliver()
    assert not lines
    with store.connection() as db:
        decision, draw = db.execute('SELECT decision,draw FROM dream_mornings').fetchone()
        assert decision == 'rate limited' and 0 <= draw < 1


@pytest.mark.parametrize('etiquette', [False, True])
def test_island_frame_preserves_the_report_and_honors_the_kill_switch(nightly, monkeypatch, etiquette):
    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import events
    from services.friday_island_server.runtime import FridayRuntime, island_policy
    from services.mind.etiquette import DesktopInputs

    clock, store, bus, policy, job, *_ = nightly
    settings = policy.settings.model_copy(update={
        'sensors': policy.settings.sensors.model_copy(update={'etiquette': etiquette}),
    })
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.quiet_mode.suppresses', lambda: False)
    monkeypatch.setattr('services.mind.care_safeguard.active', lambda *_: False)
    monkeypatch.setattr(events, '_events', deque(maxlen=80))
    monkeypatch.setattr(events, '_sequence', 0)
    monkeypatch.setattr(events, '_live_listeners', {object()})
    monkeypatch.setattr('services.friday_island_server.runtime.presence_summary', dict)

    async def empty(**_):
        return {}

    monkeypatch.setattr(body, 'body', empty)
    monkeypatch.setattr(chat, 'automation_status', empty)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    policy = island_policy(store=store, bus=bus, settings=settings)
    policy.guard = allow
    if etiquette:
        policy.etiquette.sampler = lambda _: DesktopInputs(idle_seconds=30)
    job = dream.DreamJob(policy, maintenance=job.maintenance, approved=lambda: True)
    dated_material(clock, bus, monkeypatch)
    job.tick(first_launch=True)
    job.note_morning(clock.now().date().isoformat())
    job.deliver()
    runtime = FridayRuntime(moments=policy)
    display = asyncio.run(runtime.snapshot(0))['events']
    assert display, policy.why_last()
    frame, = display
    assert frame['kind'] == ('moment' if etiquette else 'notification')
    assert frame['text'].endswith('\n1/1 backups, 0 cleaned. 1 due today.')
    assert frame['transient'] and frame['dream']
    bus.kill_sensor(Sensor.DREAM)
    assert not asyncio.run(runtime.snapshot(0))['events']
