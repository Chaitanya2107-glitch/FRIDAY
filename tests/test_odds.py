import asyncio
import json
from datetime import timedelta

import pytest

from core.alive_events import EventName, Sensor
from services.college import work
from services.mind import odds
from services.mind.moments import MomentPolicy
from services.mind.odds_inputs import Work, catalog
from services.mind.odds_model import HOUR, focus_profile, simulate, velocity
from services.mind.odds_store import brier
from services.proactive import deadlines
from services.remote.context import origin_scope
from test_moments import allow, foundation


@pytest.fixture
def forecaster(foundation, monkeypatch, tmp_path):
    clock, store, bus, settings = foundation
    cfg = settings(sensors={'odds': True, 'activity': True}, policy={'quiet_hours': None},
                   odds={'samples': 1600, 'scan_seconds': 10, 'min_training_minutes': .1})
    window = {'app': 'code', 'title': 'C:\\School\\report.md - Code'}
    monkeypatch.setattr(deadlines, 'path', tmp_path / 'deadlines.json')
    monkeypatch.setattr('services.mind.odds_store.token_bytes', lambda n: b'\x09' * n)
    lines = []
    policy = MomentPolicy(store, bus, cfg, guard=allow, deliver=lambda line, _: not lines.append(line))
    service = odds.Odds(store, bus, cfg.odds, classes=lambda *_: [], activity=lambda *_: [],
                        policy=policy, foreground=lambda: window, idle=lambda: 0.)
    monkeypatch.setattr(odds, '_active', service)
    monkeypatch.setattr(odds.cognition, 'path', store.path)
    return clock, store, bus, service, lines, window


def save_task(now, *, title='Lab report', when=6, estimate=3.0, target='', section='deadlines'):
    due = now + timedelta(hours=when)
    date, time = due.strftime('%Y-%m-%d'), due.strftime('%H:%M')
    metadata = dict(odds_size=estimate, odds_unit='pages', odds_focus=target)
    fields = (dict(subject=title, date=date, time=time) if section == 'exams'
              else dict(what=title, due=f'{date}T{time}', odds_type='lab report'))
    items = work.change(None, dict(fields, **metadata), work.snapshot(section)['revision'], section, now=now)['items']
    return next(row for row in items if row['what'].startswith(title))


def finish_task(now, row, *, section='deadlines'):
    snapshot = work.snapshot(section)
    value = ({'subject': row['subject'], 'date': row['date'], 'time': row['time']} if section == 'exams'
             else {'what': row['what'], 'kind': row['kind'], 'due': row['due']})
    return work.change(row['id'], dict(value, done=True), snapshot['revision'], section, now=now)['items']


def test_seeded_continuous_forecast_and_monotonic_what_ifs(forecaster):
    clock, _, _, service, *_ = forecaster
    now, cfg = clock.now(), service.cfg
    due = now + timedelta(hours=8)
    fit = velocity('assignment', 'pages', [], cfg)
    profile = focus_profile([], now, cfg)
    classes = [(now.timestamp() + HOUR, now.timestamp() + 3 * HOUR),
               (now.timestamp() + 2 * HOUR, now.timestamp() + 3 * HOUR)]
    def calculate(blocks, deadline=due):
        return simulate(now, deadline, 5., None, 0., fit, profile, blocks, cfg, seed=22)
    calc = calculate(classes)
    assert calc == calculate(classes)
    assert calc.free_work_hours == pytest.approx(6.)
    assert calc.finish.p10 < calc.finish.p50 < calc.finish.p90
    assert calc.finish.expected is not None
    assert calc.finish.probability < calculate([]).finish.probability
    assert calc.gaming < calc.finish.probability and calc.delay < calc.finish.probability
    assert calc.less_sleep == calc.finish.probability
    overnight = calculate([], now + timedelta(days=1))
    assert overnight.less_sleep >= overnight.finish.probability
    assert sum((calc.finish.probability, calc.finish.after, calc.finish.beyond)) == pytest.approx(1.)


def test_focus_profile_learns_hourly_work_and_widens_unseen_types(forecaster):
    clock, _, _, service, *_ = forecaster
    now, cfg = clock.now(), service.cfg
    first = (now - timedelta(days=1, hours=2)).timestamp()
    rows = [dict(start=first, end=first + HOUR, category='study'),
            dict(start=first, end=first + HOUR, category='coding'),
            dict(start=first + HOUR, end=first + HOUR * 2, category='games'),
            dict(start=first + HOUR, end=first + HOUR * 2, category='private')]
    learned = focus_profile(rows, now, cfg)
    assert learned.hours_seen[8:10] == (1, 0)
    assert learned.share[8] == pytest.approx((cfg.focus_prior * cfg.focus_prior_hours + 1) / (cfg.focus_prior_hours + 1))
    assert learned.share[9] == learned.share[10] == cfg.focus_prior
    cold = velocity('lab report', 'pages', [], cfg)
    median = cfg.prior_medians['lab report']['pages']
    trained = velocity('lab report', 'pages', [median] * 25, cfg)
    assert cold.log_std == cfg.cold_log_sigma and trained.log_std < cold.log_std
    assert trained.variance < cold.variance
    assert trained.observations == 25


def test_college_editor_work_type_and_units_survive_update(forecaster):
    from interfaces.college import viewmodel as vm

    clock, *_ = forecaster
    now = clock.now()
    row = save_task(now, title='Optics', section='exams')
    form = vm.defaults('exams', row, now)
    form.update(odds_remaining='1.5', odds_type='revision', odds_focus='C:\\School\\notes.pdf')
    edited, = work.change(row['id'], vm.payload('exams', form, row), work.snapshot('exams')['revision'],
                          'exams', now=now)['items']
    task, = catalog(now)
    assert (task.kind, task.unit, task.size, task.remaining) == ('revision', 'pages', 3., 1.5)
    assert task.target == ('file', 'c:/school/notes.pdf')
    clock.advance(hours=1)
    done, = finish_task(clock.now(), edited, section='exams')
    assert done['completed_at'] == clock.now().isoformat()
    assert done['odds_remaining'] == 1.5 and done['odds_focus'] == form['odds_focus']


def test_only_consecutive_matching_focus_contributes_velocity(forecaster):
    clock, store, _, service, _, window = forecaster
    row = save_task(clock.now(), target='C:\\School\\report.md')
    save_task(clock.now(), title='Later worksheet', target='Notepad.exe')
    service.tick()
    clock.advance(seconds=5)
    service.tick()
    window['title'] = 'report.md - Code'  # A basename does not identify which directory is active.
    clock.advance(seconds=5)
    service.tick()
    window['title'] = 'C:\\School\\report.md - Code'
    clock.advance(seconds=5)
    service.tick()
    clock.advance(seconds=30)  # Suspend or an unavailable foreground sample.
    service.tick()
    clock.advance(seconds=5)
    service.tick()
    task = next(i for i in catalog(clock.now()) if i.id == row['id'])
    assert service.ledger.training(task) == (10., [])
    finish_task(clock.now(), row)
    service.ledger.reconcile(service.tasks(clock.now()), clock.now())
    assert service.ledger.training(task) == (10., [task.size * HOUR / 10])
    with store.connection() as db:
        columns = db.execute('SELECT task,spec,seconds,last FROM odds_focus').fetchone()
        assert all(isinstance(value, (float, int)) for value in columns)
        assert db.execute('SELECT COUNT(*) FROM odds_focus').fetchone()[0] == 1
    assert b'report.md' not in store.path.read_bytes()


def test_calibration_uses_one_prediction_per_deadline_and_explicit_outcomes(forecaster):
    clock, store, bus, service, *_ = forecaster
    now = clock.now()
    first = save_task(now, title='First', when=1)
    second = save_task(now, title='Second', when=2)
    save_task(now, title='Open', when=3)
    for task in service.tasks(now):
        p = {'First': .8, 'Second': .7, 'Open': .6}[task.title]
        assert service.ledger.log(task, now, p, {'size': task.size})
        assert service.ledger.log(task, now, .99, {'size': task.size}, automatic=True)
    clock.advance(minutes=30)
    finish_task(clock.now(), first)
    clock.advance(hours=4)
    stats = service.answer('calibration')
    assert 'Brier score 0.040' in stats.text and '2 deadlines await' in stats.text
    finish_task(clock.now(), second)
    stats = service.answer('calibration')
    assert 'Brier score 0.265' in stats.text and 'over 2 completed deadlines' in stats.text
    assert brier([(.8, 1), (.7, 0)]) == pytest.approx(.265)
    assert [r['payload']['on_time'] for r in bus.replay() if r['topic'] == EventName.ODDS_OUTCOMES] == [2, 0]
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM odds_forecasts WHERE actual IS NOT NULL').fetchone()[0] == 4


def test_rescheduled_forecast_and_unstamped_legacy_done_are_unknown(forecaster):
    clock, store, _, service, *_ = forecaster
    row = save_task(clock.now())
    task, = service.tasks(clock.now())
    service.ledger.log(task, clock.now(), .2, {})
    changed = (clock.now() + timedelta(hours=8)).strftime('%Y-%m-%dT%H:%M')
    work.change(row['id'], {'what': row['what'], 'due': changed}, work.snapshot()['revision'], now=clock.now())
    with deadlines.edit():
        rows = deadlines.load(include_done=True)
        rows.append({'what': 'Legacy', 'due': row['due'], 'done': True, 'alerted': []})
        deadlines._save(rows, include_done=True)
    stats = service.answer('calibration')
    assert 'No verified' in stats.text
    with store.connection() as db:
        assert db.execute('SELECT outcome,decision FROM odds_forecasts').fetchone()[:] == (-1, 2)


def test_odds_answers_locally_with_quantiles_and_private_card(forecaster, capsys):
    from interfaces.api.routes.chat import ChatRequest, chat
    from interfaces.cli.friday import main

    clock, store, _, _, *_ = forecaster
    due = clock.now() + timedelta(hours=6)
    save_task(clock.now())
    reply = asyncio.run(chat(ChatRequest(message='Will I finish the report?', speak=True)))
    assert reply.private and not reply.allow_speech and reply.model == 'odds'
    assert reply.odds['p10'] and reply.odds['p50'] and reply.odds['p90']
    assert any('gaming' in row['label'] for row in reply.odds['scenarios'])
    assert odds.match('odds for Friday?') == 'Friday'
    assert main(['odds', due.strftime('%A')], None) == 0
    assert 'Finish p10 / p50 / p90' in capsys.readouterr().out
    with origin_scope(True):
        denied = asyncio.run(chat(ChatRequest(message='odds Lab report')))
        assert not denied.action_success and denied.odds is None and denied.response == odds.LOCAL_ONLY
    from services.remote.conversation import answer as phone_answer

    assert asyncio.run(phone_answer('odds Lab report')).content == odds.LOCAL_ONLY
    with store.connection() as db:
        receipts = [json.loads(r[0]) for r in db.execute('SELECT receipt FROM odds_forecasts')]
        assert len(receipts) == 2
        assert not any('Lab report' in json.dumps(r) for r in receipts)
        assert receipts[0]['draws'] == 1600 and len(receipts[0]['hourly_focus']) == 24


def test_low_probability_uses_moments_once_and_can_be_killed(forecaster, monkeypatch, capsys):
    from interfaces.cli.friday import main

    clock, store, bus, service, lines, _ = forecaster
    save_task(clock.now(), estimate=100, when=1)
    service.tick()
    clock.advance(seconds=20)
    service.tick()
    assert len(lines) == 1 and 'on-time estimate' in lines[0]
    assert 'Odds risk crossed' in service.policy.why_last()
    assert main(['odds', 'off'], None) == 0
    assert not bus.sensor_enabled(Sensor.ODDS)
    assert 'off' in capsys.readouterr().out
    monkeypatch.setattr(service, 'tasks', lambda _: pytest.fail('Disabled worker read task data.'))
    clock.advance(minutes=1)
    service.tick()
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM odds_forecasts').fetchone()[0] == 2


def test_explicit_what_if_crossing_requests_a_moment(forecaster):
    from services.mind.odds_model import Finish, Forecast

    clock, _, _, service, lines, _ = forecaster
    save_task(clock.now())
    task, = service.tasks(clock.now())
    finish = Finish(.6, None, None, None, None, .3, .1)
    result = Forecast(finish, .44, .55, .8, task.due.timestamp(), 3., 2.)
    service._risk(task, result, clock.now(), .45)
    assert len(lines) == 1 and 'Schedule changes' in lines[0]
