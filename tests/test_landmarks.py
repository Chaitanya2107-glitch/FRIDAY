import asyncio
import json
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.alive_events import BondTierUp, EventName, MomentFeedback, OwnerSignal, ResidueChanged, Sensor
from core.config import config
from services.mind import landmark_store as ledger, landmarks
from services.mind.bond import Profile
from services.mind.brain_memory import BrainMemory
from services.mind.cognition import Cognition
from services.mind.landmark_inputs import OWNER, Entry, Scheduled, agenda, clusters, safe, tags
from services.mind.landmarks import Landmarks, Situation, rank
from services.mind.moments import MomentPolicy
from services.remote.context import origin_scope
from test_moments import allow, foundation


@pytest.fixture
def memory(foundation, monkeypatch):
    clock, store, bus, settings = foundation
    cfg = settings(sensors={'landmarks': True, 'affect': True, 'residue': True, 'task': True, 'activity': True,
                            'bond': True, 'bond_mentions': True},
                   landmarks={'idle_gap_seconds': 120, 'recall_age_hours': 1, 'focus_minutes': 5},
                   policy={'quiet_hours': None})
    monkeypatch.setattr(config, 'COGNITION_ENABLED', True)
    monkeypatch.setattr(landmarks.cognition, 'path', store.path)
    monkeypatch.setattr(landmarks, 'load_settings', lambda: cfg)
    monkeypatch.setattr(landmarks, 'StateStore', lambda _: store)
    monkeypatch.setattr(landmarks, 'approved_foreground', lambda: {})
    brain = BrainMemory(Cognition(store.path))
    reports, due, activity = [], [], []
    policy = MomentPolicy(store, bus, cfg, deliver=lambda line, _: not reports.append(line), guard=allow)
    job = Landmarks(store, bus, cfg.landmarks, policy=policy, calendar=lambda *_: due, activity=lambda *_: activity,
                    foreground=lambda: {})
    return clock, store, bus, brain, policy, job, reports, due, activity


def saved(store):
    with store.connection() as db:
        return ledger.list_rows(db)


def test_idle_clusters_score_less_for_an_ordinary_report(memory):
    clock, store, _, brain, _, job, *_ = memory
    start = clock.now()
    brain.remember('I moved my notebook.', now=start)
    clock.advance(minutes=10)
    first = 'I passed the optics exam. This mattered to me.'
    second = 'The optics exam took a lot of revision.'
    brain.remember(first, now=clock.now())
    clock.advance(seconds=35)
    brain.remember(second, now=clock.now())
    job.scan()
    assert not saved(store)
    clock.advance(minutes=2)
    job.scan()
    [landmark] = saved(store)
    assert landmark.title == first
    assert set(landmark.snapshots) == {first, second}
    assert set(landmark.tags) == {'exam', 'win'}
    assert landmark.outcome == 'I passed the optics exam'
    with store.connection() as db:
        ordinary, exam = db.execute('SELECT * FROM landmark_scores ORDER BY id').fetchall()
        day = db.execute('SELECT * FROM landmark_days').fetchone()
    assert ordinary['score'] < job.cfg.episode_threshold <= exam['score']
    assert json.loads(exam['inputs'])['repetition'] > 0
    assert day['episodes'] == 2 and day['score'] >= exam['score']
    job.scan()
    assert saved(store) == [landmark]


def test_emotion_bond_activity_and_context_contribute_numeric_evidence(memory):
    clock, store, bus, brain, policy, job, _, due, activity = memory
    now = clock.now()
    policy.bond.settings = SimpleNamespace(labels={
        'ada': SimpleNamespace(name='Ada Rao', aliases=['Ada'], kind='person'),
        'gem': SimpleNamespace(name='Quartz', aliases=[], kind='project'),
    })
    at = now.timestamp()
    due.extend([Scheduled('optics-1', 'Optics quiz', 'Optics', at + 300, None, False, 'exam'),
                Scheduled('db-1', 'Databases quiz', 'Databases', at + 300, None, False, 'exam')])
    brain.remember('I passed the Optics quiz with Ada and Quartz.', now=now)
    with store.connection() as db:
        db.execute('CREATE TABLE inner_weather_decisions (at REAL, action TEXT, receipt TEXT)')
        for offset, valence, intensity in ((-10, -.2, .3), (12, .75, .95)):
            db.execute('INSERT INTO inner_weather_decisions VALUES(?,?,?)', (
                at + offset, 'published', json.dumps({'mood': {'valence': valence, 'arousal': .5, 'social_energy': .1,
                                                              'intensity': intensity}, 'baseline': [0, 0, 0]}),
            ))
        db.execute('CREATE TABLE residue_decisions (id INTEGER, at REAL, receipt TEXT)')
        db.execute('INSERT INTO residue_decisions VALUES(?,?,?)', (1, at + 20, '{"charges":[{"kind":"apology"}]}'))
    clock.advance(seconds=20)
    bus.publish(EventName.RESIDUE_CHANGED, ResidueChanged(1, .2, .05, False))
    bus.publish(EventName.BOND_TIER_UP, BondTierUp(1, 2))
    activity.append({'start': at - 120, 'end': at + 115, 'category': 'study'})
    clock.advance(minutes=3)
    job.scan()
    [item] = saved(store)
    assert set(item.entities) == {'Ada Rao', 'Quartz', 'Optics'}
    assert {'apology', 'milestone', 'exam'} <= set(item.tags)
    assert item.emotion_curve == (-.2, .75, .2)
    with store.connection() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM landmark_scores').fetchone()[0])
    assert inputs['emotion'] == .95 and inputs['time'] > .7 and inputs['stakes'] == inputs['bond'] == 1
    assert inputs['deviation'] > .9


def test_calendar_boundaries_and_activity_privacy_split_groups(memory):
    clock, _, _, _, _, job, *_ = memory
    midnight = clock.now().replace(hour=0).timestamp()
    items = [Entry(OWNER, key, midnight + offset, 'Optics exam', frozenset({'exam'}))
             for key, offset in enumerate((-15, 5, 10, 30), 1)]
    groups = list(clusters(items, clock.now(), job.cfg.idle_gap_seconds, [(midnight + 9, midnight + 20)]))
    assert [[i.key for i in g] for g in groups] == [[1], [2], [4]]
    assert tags('I shipped it after a late-night deadline crunch.', job.cfg) == {'launch', 'late_night', 'deadline'}
    assert not safe('A ｐａｓｓｗｏｒｄ page', job.cfg)


def test_current_and_upcoming_situations_require_real_overlap(memory):
    clock, store, _, brain, _, job, reports, due, _ = memory
    now = clock.now()
    due.append(Scheduled('optics-previous', 'Optics exam', 'Optics', (now - timedelta(days=2)).timestamp(),
                         (now - timedelta(days=2)).timestamp(), True, 'exam'))
    due.append(Scheduled('mechanics-previous', 'Mechanics exam', 'Mechanics', (now - timedelta(days=1)).timestamp(),
                         (now - timedelta(days=1)).timestamp(), True, 'exam'))
    job.scan()
    items = saved(store)
    assert {item.outcome for item in items} == {'Completed'}
    search = Situation(99, frozenset({'exam'}), ('Optics',), (-.2, .7, .3))
    choices = rank(items, search, now, job.cfg)
    assert choices[0].item.entities == ('Optics',)
    assert not rank(items, Situation(100, frozenset({'trip'}), (), search.curve), now, job.cfg)
    same, different = replace(items[0], emotion_curve=search.curve), replace(items[0], id=900, emotion_curve=(1., -1., -1.))
    assert rank([different, same], search, now, job.cfg)[0].item.id == same.id
    due.append(Scheduled('optics-next', 'Optics final', 'Optics', (now + timedelta(hours=4)).timestamp(), None, False, 'exam'))
    planned = job.scan()
    assert len(planned) == 1 and job.recall(planned)
    assert 'a related exam note' in reports[0] and 'Optics exam' not in reports[0]
    assert not job.recall(planned)
    assert 'Landmark recall scored' in job.policy.why_last()
    with store.connection() as db:
        assert db.execute("SELECT landmark FROM landmark_recalls WHERE action='submitted'").fetchone()[0] == choices[0].item.id
    brain.remember('The deadline crunch bought back late-night study.', now=now)
    assert len(job.scan()) == 2


def test_distinct_emotion_curve_can_match_without_a_topic(memory, monkeypatch):
    clock, store, bus, brain, policy, job, reports, *_ = memory
    monkeypatch.setattr(policy.bond, 'profile', lambda **_: Profile(True, {}, 3, 30))

    clock.advance(days=-2)
    brain.remember('The Quartz debugging session mattered to me.', now=clock.now())
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stress', .2))
    clock.advance(seconds=10)
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stress', .9))
    clock.advance(days=2)
    job.scan()
    [item] = saved(store)
    assert item.emotion_curve == (-.2, -.9, -.9)

    brain.remember('I want to pause and think.', now=clock.now())
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stress', .2))
    assert not job.scan()
    clock.advance(seconds=10)
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stress', .8))
    [situation] = job.scan()
    assert not situation.tags and not situation.entities
    assert not rank([item], replace(situation, curve=(.3, .8, .6)), clock.now(), job.cfg)
    assert job.recall([situation])
    assert 'a related situation note' in reports[0] and 'Quartz' not in reports[0]


def test_completion_after_the_original_due_date_can_be_a_landmark(memory, monkeypatch, tmp_path):
    from services.proactive import deadlines

    clock, store, _, _, _, job, *_ = memory
    monkeypatch.setattr(deadlines, 'path', tmp_path / 'deadlines.json')
    job.calendar = agenda
    item = {'id': 'lab-1', 'what': 'Quartz lab report', 'subject': 'Physics',
            'due': (clock.now() - timedelta(hours=1)).replace(tzinfo=None).isoformat()}
    deadlines._save([item], include_done=True)
    job.scan()
    assert not saved(store)
    item.update(completed_at=clock.now().isoformat(), done=True)
    deadlines._save([item], include_done=True)
    clock.advance(minutes=3)
    job.scan()
    [record] = saved(store)
    assert record.title == item['what'] and record.outcome == 'Completed'
    assert record.entities == ('Physics',)


def test_project_session_can_recall_a_matching_entity(memory):
    clock, store, bus, brain, _, job, reports, *_ = memory
    old = clock.now() - timedelta(days=1)
    brain.remember('The Quartz build mattered to me.', now=old)
    payload = json.dumps({'workflow': 'project_session', 'project': {'name': 'Quartz'}})
    with store.connection() as db:
        db.execute('CREATE TABLE workspace_executions (id INTEGER PRIMARY KEY, task_id INTEGER, created REAL, payload TEXT)')
        db.executemany('INSERT INTO workspace_executions VALUES(?,0,?,?)',
                       ((1, old.timestamp(), payload), (2, clock.now().timestamp(), payload)))
    situations = job.scan()
    assert saved(store)[0].entities == ('Quartz',)
    assert len(situations) == 1 and situations[0].entities == ('Quartz',)
    assert job.recall(situations) and len(reports) == 1
    bus.kill_sensor(Sensor.TASK)
    assert not job.scan()


def test_withheld_recall_can_retry_after_the_configured_interval(memory):
    clock, store, _, brain, policy, job, reports, *_ = memory
    brain.remember('I passed the Quartz exam.', now=clock.now() - timedelta(days=2))
    job.scan()
    situation = Situation(199, frozenset({'exam'}), (), None)
    policy.guard = lambda now: (allow(now)[0], 'active call')
    assert not job.recall([situation]) and not reports
    with store.connection() as db:
        assert db.execute('SELECT action FROM landmark_recalls').fetchone()[0] == 'withheld'
    policy.guard = allow
    assert not job.recall([situation])
    clock.advance(seconds=job.cfg.recall_retry_seconds)
    assert job.recall([situation]) and len(reports) == 1


def test_sensitive_landmarks_and_original_source_withholding(memory, capsys, monkeypatch):
    from interfaces.cli.friday import main

    clock, store, _, brain, _, job, reports, *_ = memory
    clock.advance(days=-2)
    raw = 'The argument at the club mattered to me.'
    first = brain.remember(raw, now=clock.now())
    brain.remember('I passed the lab exam and it mattered.', now=clock.now() + timedelta(minutes=6))
    brain.remember('Keep this private. I won a challenge.', now=clock.now() + timedelta(minutes=10))
    brain.remember('A remote exam report mattered to me.', channel='telegram', now=clock.now() + timedelta(minutes=10))
    clock.advance(days=2)
    job.scan()
    assert len(saved(store)) == 2
    assert main(['landmarks', 'list'], None) == 0
    line = capsys.readouterr().out
    assert 'lab exam' in line and 'argument' not in line and 'remote' not in line and 'challenge' not in line
    assert not job.recall([Situation(111, frozenset({'fight'}), (), None)])
    assert not reports
    enabled = job.policy.settings.model_copy(update={
        'landmarks': job.cfg.model_copy(update={'allowed_sensitive_tags': ['fight']}),
    })
    with monkeypatch.context() as change:
        change.setattr(landmarks, 'load_settings', lambda: enabled)
        assert main(['landmarks', 'list'], None) == 0
        assert 'argument' in capsys.readouterr().out
        with store.connection() as db:
            db.execute('UPDATE owner_episodes SET recall_withheld=1 WHERE id=?', (first,))
        assert main(['landmarks', 'list'], None) == 0
        assert 'argument' not in capsys.readouterr().out


def test_forget_erases_mark_copies_and_keeps_other_memory(memory, capsys):
    from interfaces.cli.friday import main

    clock, store, bus, brain, policy, job, *_ = memory
    old = clock.now() - timedelta(days=2)
    owner_id = brain.remember('An independent note about the optics exam.', now=old)
    phrase = 'I won the Indigo drone challenge.'
    clock.advance(days=-2, seconds=30)
    assert main(['landmarks', 'mark', phrase], None) == 0
    assert all(phrase not in r['text'] for r in brain.evidence().values())
    clock.advance(days=2)
    job.scan()
    [item] = saved(store)
    assert item.title == phrase
    assert job.recall([Situation(88, frozenset({'win'}), (), None)])
    assert main(['landmarks', 'off'], None) == 0
    assert main(['landmarks', 'list'], None) == 0
    assert phrase in capsys.readouterr().out
    assert main(['landmarks', 'mark', 'Retain this event.'], None) == 1
    assert main(['landmarks', 'forget', str(item.id)], None) == 0
    assert 'forgotten' in capsys.readouterr().out
    assert not saved(store)
    assert main(['landmarks', 'on'], None) == 0
    restarted = Landmarks(store, bus, job.cfg, policy=policy, calendar=lambda *_: [], activity=lambda *_: [])
    restarted.scan()
    assert not saved(store)
    assert not restarted.recall([Situation(89, frozenset({'win'}), (), None)])
    assert phrase.encode() not in store.path.read_bytes()
    with store.connection() as db:
        for name in ('landmark_recalls', 'landmark_days', 'landmark_scores', 'moment_decisions'):
            assert not db.execute(f'SELECT 1 FROM {name}').fetchone()
        assert db.execute('SELECT id FROM owner_episodes').fetchone()[0] == owner_id
        assert db.execute('SELECT charged,cause FROM speech_decisions').fetchone()[:] == (1, None)
        assert db.execute('SELECT COUNT(*) FROM landmark_sources WHERE episode=0').fetchone()[0] == 2
    assert all(e['topic'] not in {EventName.LANDMARK_SAVED, EventName.MOMENT_PROPOSED, EventName.MOMENT_SPOKEN}
               for e in bus.replay())


def test_remote_or_disabled_jobs_do_not_scan_sources(memory, monkeypatch):
    clock, store, bus, brain, _, job, *_ = memory
    brain.remember('The robotics launch mattered to me.', now=clock.now() - timedelta(days=1))
    monkeypatch.setattr(job, 'calendar', lambda *_: pytest.fail('Read the schedule while disabled'))
    with origin_scope(True):
        assert job.scan() == []
    bus.kill_sensor(Sensor.LANDMARKS)
    assert job.scan() == []
    assert not saved(store)


def test_dream_backup_drops_only_landmark_derivatives(memory, tmp_path):
    from services.memory.semantic import SemanticMemory
    from services.mind.consolidation import Consolidation
    from services.mind.dream_maintenance import Maintenance

    clock, store, _, brain, policy, job, *_ = memory
    brain.remember('I won the Quartz trial.', channel='landmark', now=clock.now() - timedelta(days=1))
    brain.remember('An ordinary owner note.', now=clock.now())
    job.scan()
    [item] = saved(store)
    maintenance = Maintenance(store.path, SemanticMemory(str(tmp_path / 'other.db')), Consolidation(brain.store),
                              policy.settings.dream)
    copy = maintenance.directory / 'test.sqlite3'
    maintenance._backup(store.path, copy)
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute('SELECT text FROM owner_episodes').fetchall() == [('An ordinary owner note.',)]
        assert not db.execute('SELECT 1 FROM landmarks').fetchone()
        assert db.execute('SELECT episode FROM landmark_sources').fetchone()[0] == 0
    assert saved(store) == [item]


@pytest.mark.parametrize('etiquette', [False, True])
def test_island_resolves_landmark_only_while_it_is_live(memory, monkeypatch, capsys, etiquette):
    from interfaces.api.routes import body, chat, system
    from interfaces.cli.friday import main
    from services.friday_island_server import events
    from services.friday_island_server.runtime import FridayRuntime, island_policy
    from services.mind.etiquette import DesktopInputs

    clock, store, bus, brain, previous, job, *_ = memory
    settings = previous.settings.model_copy(update={'sensors': previous.settings.sensors.model_copy(update={'etiquette': etiquette})})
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
    monkeypatch.setattr(policy.bond, 'profile', lambda **_: Profile(True, {}, 2, 14))
    job.policy = policy
    brain.remember('I passed the Quartz exam.', now=clock.now() - timedelta(days=2))
    job.scan()
    [item] = saved(store)
    assert job.recall([Situation(47, frozenset({'exam'}), (), None)])
    [queued] = events.snapshot(0, now=clock.now().timestamp())['events']
    assert queued['text'] == '' and queued['landmarks']
    runtime = FridayRuntime(moments=policy)
    [snapshot] = asyncio.run(runtime.snapshot(0))['events']
    assert 'Quartz exam' in snapshot['text'] and snapshot['transient']
    assert snapshot['kind'] == ('moment' if etiquette else 'notification')
    if etiquette:
        proposal = queued['proposal_id']
        assert policy.etiquette.feedback(proposal, 'shown') and policy.etiquette.feedback(proposal, 'accepted')
        with store.connection() as db:
            assert db.execute('SELECT accepted FROM etiquette_acceptance').fetchone()[0] == 1
    assert main(['landmarks', 'forget', str(item.id)], None) == 0
    assert capsys.readouterr().out.strip().endswith('Landmark forgotten.')
    assert not asyncio.run(runtime.snapshot(0))['events']
    if etiquette:
        assert not policy.etiquette.publish_delivery(MomentFeedback(proposal, queued['level'], 'accepted'))
        with store.connection() as db:
            assert not db.execute('SELECT 1 FROM etiquette_acceptance').fetchone()
        assert all(event['topic'] not in {EventName.MOMENT_PRESENTED, EventName.MOMENT_FEEDBACK} for event in bus.replay())
