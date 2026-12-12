import asyncio
import json
from collections import deque
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from core.alive_events import EventName, Sensor
from services import scene_runtime
from services.mind import body_double
from services.mind.body_double import BodyDouble, Observation, Window
from services.mind.firsts_counts import shared_focus
from services.mind.moments import MomentPolicy
from services.remote.context import origin_scope
from scenes_support import make_scenes
from test_moments import allow, foundation


TASK = Window(120, 416, 217.)
OTHER = Window(455, 862, 171.)


@pytest.fixture
def make(foundation, tmp_path, monkeypatch):
    from services import plugin_runtime

    clock, store, bus, settings = foundation
    host = make_scenes(tmp_path)
    host.engine.now = lambda: clock.now().timestamp()
    host.manager.bus = bus
    monkeypatch.setattr(plugin_runtime, '_manager', host.manager)

    with ExitStack() as stack:
        def setup(*, sensors=None, guard=allow, sampler=None, runtime=False):
            cfg = settings(sensors={'body_double': True, 'bond': True, **(sensors or {})},
                           body_double={'focus_minutes': .1, 'break_minutes': .1, 'idle_seconds': 4,
                                        'stall_seconds': 5, 'sleepy_idle_seconds': 6, 'max_sample_gap_seconds': 5,
                                        'minimum_completion_seconds': 3},
                           policy={'quiet_hours': None, 'cooldown_seconds': 0})
            output = []
            if runtime:
                from services.friday_island_server.runtime import island_policy

                policy = island_policy(store=store, bus=bus, settings=cfg)
                policy.guard = guard
            else:
                policy = MomentPolicy(store, bus, cfg, deliver=lambda line, _: not output.append(line), guard=guard)
            state = SimpleNamespace(sample=Observation(TASK, 0.), samples=[])

            def read(target):
                state.samples.append(target)
                return state.sample

            job = BodyDouble(policy, sampler=sampler or read)
            stack.callback(job.close)
            monkeypatch.setattr(body_double, '_job', job)
            return SimpleNamespace(clock=clock, store=store, bus=bus, host=host, state=state, job=job, output=output, policy=policy)

        yield setup
    host.engine.close()
    host.api.stop()


def step(run, seconds, sample=None):
    run.clock.advance(seconds=seconds)
    if sample is not None:
        run.state.sample = sample
    run.job.tick()
    return run.job.view()


def test_follows_owner_breaks_at_and_before_the_planned_focus_boundary(make):
    run = make()
    assert run.host.engine.catalog.get('body double')['actions'] == []
    response = asyncio.run(scene_runtime.try_command('body double on'))
    assert response.success and response.speech == ''
    assert not run.host.desktop.calls
    assert step(run, 0)['progress'] == 0
    assert step(run, 2)['progress'] == pytest.approx(1 / 3)
    paused = step(run, 2, Observation(OTHER, 0.))
    assert paused['phase'] == 'break' and paused['progress'] == pytest.approx(1 / 3)
    assert step(run, 2)['progress'] == paused['progress']
    assert step(run, 2, Observation(TASK, 0.))['progress'] == paused['progress']
    assert step(run, 2)['progress'] == pytest.approx(2 / 3)
    assert step(run, 2)['progress'] == 1
    still_working = step(run, 2)
    assert still_working['phase'] == 'focus' and still_working['progress'] == 1
    idle = step(run, 2, Observation(TASK, 5.))
    assert idle['phase'] == 'break' and idle['progress'] == 1
    assert step(run, 6, Observation(TASK, 7.))['progress'] == 1
    resumed = step(run, 2, Observation(TASK, 0.))
    assert resumed['phase'] == 'focus' and resumed['progress'] == 0
    assert step(run, 2)['progress'] == pytest.approx(1 / 3)


def test_real_break_length_can_reset_an_unfinished_block_and_unknown_time_earns_nothing(make):
    run = make()
    run.host.engine.handle_command('body double on')
    step(run, 0)
    assert step(run, 2)['progress'] == pytest.approx(1 / 3)
    assert step(run, 30)['progress'] == pytest.approx(1 / 3)
    assert step(run, 2, Observation())['phase'] == 'break'
    assert step(run, 4)['progress'] == pytest.approx(1 / 3)
    assert step(run, 2, Observation(TASK, 0.))['progress'] == 0.
    assert step(run, 2)['progress'] == pytest.approx(1 / 3)


def test_window_close_completes_once_and_updates_firsts_and_bond(make):
    run = make()
    run.host.engine.handle_command('body double on')
    step(run, 0)
    step(run, 2)
    step(run, 2)
    assert step(run, 2, Observation(OTHER, 1., closed=True)) == {'phase': 'finished'}
    assert run.host.engine.status()['active'] is None
    assert run.output == [run.job.cfg.lines['start'], run.job.cfg.lines['finish']]
    stats = shared_focus(run.store)
    assert (stats.sessions, stats.focus_seconds, stats.longest_seconds, stats.first_completed_at) == (
        1, 4., 4., run.clock.now().timestamp(),
    )
    assert len([e for e in run.bus.replay() if e['topic'] == EventName.BODY_DOUBLE_COMPLETED]) == 1
    run.policy.bond.tick(run.policy, force=True)
    run.policy.bond.tick(run.policy, force=True)
    with run.store.connection() as db:
        cues = [json.loads(row[0]).get('cues') for row in db.execute('SELECT receipt FROM bond_decisions')]
    assert sum((row or []).count('milestone') for row in cues) == 1
    assert step(run, run.job.cfg.celebration_seconds) is None


def test_policy_withholds_finish_and_sensor_off_persists_ready_stats(make):
    run = make(guard=lambda now: (allow(now)[0], 'active call'))
    run.host.engine.handle_command('body double on')
    step(run, 0)
    step(run, 2)
    step(run, 2)
    assert step(run, 2, Observation(OTHER, 0., closed=True)) is None
    assert run.host.engine.status()['active'] is None and not run.output
    assert 'active call' in run.policy.why_last()
    assert shared_focus(run.store).sessions == 1
    run.host.engine.handle_command('body double on')
    step(run, 0, Observation(TASK, 0.))
    step(run, 2)
    sample_count = len(run.state.samples)
    assert run.host.engine.handle_command('body double off')['speech'] == ''
    assert not run.bus.sensor_enabled(Sensor.BODY_DOUBLE)
    assert run.job.view() is None and shared_focus(run.store).sessions == 2
    assert shared_focus(run.store).longest_seconds == 4
    assert step(run, 2) is None and len(run.state.samples) == sample_count


def test_late_energy_and_stall_use_aggregate_signals_and_etiquette(make):
    run = make(sensors={'etiquette': True})
    now = run.clock.now()
    run.clock.advance(hours=21 - now.hour, minutes=30 - now.minute)
    from services.mind.etiquette import DesktopInputs

    run.policy.etiquette.sampler = lambda _: DesktopInputs(idle_seconds=90)
    run.host.engine.handle_command('body double on')
    step(run, 0)
    assert step(run, 2)['phase'] == 'focus'
    sleeping = step(run, 2, Observation(TASK, 7.))
    assert sleeping['phase'] == 'break' and sleeping['sleepy']
    step(run, 6)
    step(run, 6)
    with run.store.connection() as db:
        [receipt] = db.execute("SELECT receipt FROM moment_decisions WHERE cooldown_key='body_double.stall'").fetchall()
    assert json.loads(receipt[0])['etiquette']
    assert not step(run, 2, Observation(TASK, 0.))['sleepy']


def test_workspace_estimate_offers_once_per_local_night(make, monkeypatch):
    from services.mind import workspace_commands

    run = make()
    calls = []
    monkeypatch.setattr(workspace_commands, 'workspace', SimpleNamespace(
        start_task=lambda name, _: calls.append(name) or 1, focus=lambda *_, **__: None,
    ))
    run.clock.advance(hours=11)
    def start(estimate, remote=False):
        parsed = workspace_commands.match_command(f'start task for {estimate} minutes: private essay')
        assert workspace_commands.run(parsed, remote=remote).success

    start(15)
    start(45, remote=True)
    assert not run.job.offer
    start(45)
    assert step(run, 0) is None and not run.output
    step(run, run.job.cfg.offer_delay_seconds)
    assert run.output == [run.job.cfg.lines['offer']]
    start(65)
    step(run, run.job.cfg.offer_delay_seconds)
    run.clock.advance(hours=4)
    start(90)
    step(run, run.job.cfg.offer_delay_seconds)
    assert run.output == [run.job.cfg.lines['offer']]
    with run.store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM body_double_offers').fetchone()[0] == 1
        assert 'private essay' not in ''.join(db.execute('SELECT inputs FROM body_double_decisions').fetchone())


def test_focus_protection_leaves_a_later_unblocked_task_eligible(make):
    run = make(guard=lambda now: (allow(now)[0], 'focus'))
    run.clock.advance(hours=11)
    event = {'plugin_id': 'focus', 'payload': {'phase': 'focus', 'round': 1, 'duration_s': 3600, 'resumed': True}}
    run.job.focus_started(event)
    assert run.job.offer is None
    del event['payload']['resumed']
    run.job.focus_started(event)
    step(run, run.job.cfg.offer_delay_seconds)
    assert not run.output and 'focus' in run.policy.why_last()
    run.policy.guard = allow
    run.job.queue_offer(45, 'task start')
    step(run, run.job.cfg.offer_delay_seconds)
    assert run.output == [run.job.cfg.lines['offer']]


def test_remote_scene_and_disabled_switch_do_not_trigger_sampling(make, monkeypatch):
    run = make()
    assert not asyncio.run(scene_runtime.try_command('body double on', remote=True)).success
    with origin_scope(True):
        assert not run.host.engine.request('body double')['ok']
    assert not run.host.engine.status()['active']
    run.bus.kill_sensor(Sensor.BODY_DOUBLE)
    run.job.focus_started({'plugin_id': 'focus', 'payload': {'phase': 'focus', 'round': 1, 'duration_s': 3600}})
    assert step(run, 0) is None and not run.state.samples
    monkeypatch.setattr(body_double, '_job', None)
    assert not run.host.engine.handle_command('body double on')['ok']


def test_native_sampler_never_retains_title_and_excludes_island(monkeypatch):
    candidate = {'scope': {'hwnd': TASK.hwnd, 'pid': TASK.pid, 'created': TASK.created, 'title_hash': 'discard'},
                 'title': 'private if denied', 'app': 'editor'}
    samples = []
    monkeypatch.setattr('services.activity_plugin.approved_foreground', lambda: candidate)
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.briefing_context.input_idle_seconds', lambda: samples.append('sample') or 1.)
    assert body_double.observe(None) == Observation(TASK, 1.)
    candidate['title'] = 'FRIDAY Island'
    assert body_double.observe(None) == Observation()
    monkeypatch.setattr('services.activity_plugin.approved_foreground', lambda: None)
    assert body_double.observe(None) == Observation()
    assert samples == ['sample']


def test_live_bridge_projects_only_visual_state_and_filters_killed_notice(make, monkeypatch):
    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import events
    from services.friday_island_server.runtime import FridayRuntime

    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.quiet_mode.suppresses', lambda: False)
    monkeypatch.setattr('services.mind.care_safeguard.active', lambda *_: False)
    monkeypatch.setattr('services.friday_island_server.runtime.presence_summary', dict)
    monkeypatch.setattr(events, '_events', deque(maxlen=80))
    monkeypatch.setattr(events, '_sequence', 0)
    monkeypatch.setattr(events, '_live_listeners', {object()})

    async def no_state(**_):
        return {}

    monkeypatch.setattr(body, 'body', no_state)
    monkeypatch.setattr(chat, 'automation_status', no_state)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    run = make(runtime=True)
    run.host.engine.handle_command('body double on')
    step(run, 0)
    step(run, 2)
    runtime = FridayRuntime(moments=run.policy, body_double=run.job)
    snapshot = asyncio.run(runtime.snapshot(0))
    assert set(snapshot['body_double']) == {'phase', 'task', 'progress', 'sleepy'}
    assert snapshot['body_double']['progress'] == pytest.approx(1 / 3)
    [notification] = snapshot['events']
    assert notification['transient'] and notification['body_double']
    run.host.engine.handle_command('body double off')
    snapshot = asyncio.run(runtime.snapshot(0))
    assert snapshot['body_double'] is None and not snapshot['events']
