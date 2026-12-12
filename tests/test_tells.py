import asyncio
import ctypes
import json
import os
import sqlite3
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from core.alive_events import EventName, MoodChanged, OwnerSignal, OwnerTell, Sensor, TELL_FEATURES, TELL_LABELS
from services.mind import tell_math, tell_sensor, tells
from services.mind.owner_state import OwnerContext
from services.remote.context import origin_scope
from test_moments import foundation


@pytest.fixture
def ledger(foundation):
    clock, store, bus, settings = foundation
    cfg = settings(sensors={'tells': True, 'affect': True}, tells={
        'baseline_min_windows': 4, 'baseline_alpha': .002, 'fit_min_windows': 36, 'cluster_min_windows': 4,
    })
    bus.configure_foundation(store, cfg.foundation_sensors)
    return clock, store, bus, cfg, tells.Tells(store, bus, cfg)


def _pattern(model, label):
    index = TELL_LABELS.index(label)
    shifts = np.zeros(len(TELL_FEATURES))
    # Representative variations use disjoint feature pairs so the expected clusters are unambiguous.
    shifts[[2, 3, 4, 8, 13, 10][index]] = (5., 5., -5., 5., 5., 6.)[index]
    shifts[[4, 6, 5, 3, 11, 12][index]] = (4., 4., 4., 3., 3., -4.)[index]
    return (6 + shifts) * model.config.baseline_floors


def _train(ledger):
    clock, _, _, _, model = ledger
    rng = np.random.default_rng(19)
    floors = np.asarray(model.config.baseline_floors)
    for _ in range(model.config.baseline_min_windows):
        model.record(tuple(floors * 6))
        clock.advance(seconds=30)
    for _ in range(8):
        for label in TELL_LABELS:
            model.record(tuple(_pattern(model, label) + rng.normal(0., .025, len(floors)) * floors))
            clock.advance(seconds=30)
    assert model.fit() == len(TELL_LABELS)


def test_window_aggregates_cover_every_input_type(ledger):
    clock, _, _, cfg, _ = ledger
    origin = clock.now().timestamp()
    window = tell_sensor.InputWindow(origin, cfg.tells)
    for at, hwnd, app in [(0, 10, 1), (10, 11, 1), (15, 12, 2), (20, 10, 1)]:
        window.foreground(origin + at, hwnd, app)
    for at, correction in [(.1, False), (.3, True), (.6, False), (2, False), (2.1, False)]:
        window.key(origin + at, correction)
    for at, point in [(5, (100, 10)), (5.1, (110, 10)), (5.2, (110, 20))]:
        window.move(origin + at, *point)
    window.clicks = 2
    window.wheels, window.notches = 1, 2.5
    got = dict(zip(TELL_FEATURES, window.finish(), strict=True))
    assert got == pytest.approx({
        'key_mean': .5, 'key_variance': np.var([.2, .3, 1.4, .1]), 'burst_length': 2.5,
        'correction_ratio': .2, 'typing_speed': 10, 'pause_mean': 1.4, 'pause_max': 1.4,
        'mouse_speed': 100, 'mouse_jitter': 1, 'click_rate': 4, 'app_switch_count': 2,
        'switch_entropy': 1, 'window_dwell': 7.5, 'scroll_rate': 5,
    }, abs=1e-3)


def test_baseline_forgets_and_compares_before_updating(ledger):
    clock, store, _, cfg, model = ledger
    model.config = cfg.tells.model_copy(update={'baseline_alpha': .5, 'baseline_min_windows': 2})
    floor = np.asarray(model.config.baseline_floors)
    base = tuple(floor * 2)
    more = tuple(floor * 4)
    assert not any(model.record(base).features_summary)
    assert not any(model.record(base).features_summary)
    assert model.record(more).features_summary == pytest.approx([2.] * len(floor))
    with store.connection() as db:
        [original] = db.execute('SELECT * FROM tell_baselines').fetchall()
        assert original['m_key_mean'] == pytest.approx(3 * floor[0])
        assert original['v_key_mean'] == pytest.approx(floor[0]**2)
    assert model.record(more).features_summary == pytest.approx([1.] * len(floor))
    clock.advance(hours=1)
    assert not any(model.record(more).features_summary)
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM tell_baselines').fetchone()[0] == 2


def test_six_tells_keep_ids_labels_and_numeric_receipts_after_refit(ledger, monkeypatch):
    clock, store, bus, cfg, model = ledger
    _train(ledger)
    found = {}
    for code, label in enumerate(TELL_LABELS, 1):
        predicted = model.record(tuple(_pattern(model, label)))
        assert predicted.id and predicted.label_code == 0
        assert predicted.confidence >= model.config.min_confidence
        found[label] = predicted.id
        assert model.confirm(code) == predicted.id
    assert len(set(found.values())) == len(TELL_LABELS)
    assert 'A typical window showed' in model.describe()

    def reorder(data, config):
        shapes, loss, algorithm = original(data, config, prefer_sklearn=False)
        return shapes[::-1], loss, algorithm

    original = tell_math.fit_shapes
    monkeypatch.setattr(tell_math, 'fit_shapes', reorder)
    assert model.fit() == len(TELL_LABELS)
    clock.advance(days=7)
    reopened = tells.Tells(store, bus, cfg)
    view = OwnerContext(store, bus, cfg.owner)
    for code, label in enumerate(TELL_LABELS, 1):
        predicted = reopened.record(tuple(_pattern(model, label)))
        assert (predicted.id, predicted.label_code) == (found[label], code)
        owner = view.snapshot()
        assert owner.tell_label == label and getattr(owner, label) == predicted.confidence

    with store.connection() as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'tell_*'")
        for (table,) in names.fetchall():
            assert all(column[2] in {'REAL', 'INTEGER'} for column in db.execute(f'PRAGMA table_info({table})'))
            assert all(type(value) in {int, float} for row in db.execute(f'SELECT * FROM {table}') for value in row)
    for event in bus.replay():
        data = event['payload']
        assert event['topic'] == EventName.OWNER_TELL
        assert all(type(data[key]) in {int, float} for key in ('id', 'confidence', 'label_code'))
        assert all(type(value) is float for value in data['features_summary'])


def test_numpy_fit_is_reproducible_and_rejects_an_ambiguous_match(ledger):
    _, _, _, _, model = ledger
    rng = np.random.default_rng(42)
    data = np.concatenate([rng.normal(level, .1, (8, len(TELL_FEATURES))) for level in range(6)])
    first, loss, backend = tell_math.fit_shapes(data, model.config, prefer_sklearn=False)
    second, again, _ = tell_math.fit_shapes(data, model.config, prefer_sklearn=False)
    assert backend == 1 and loss == again
    assert len(first) == len(second) == 6
    assert all(np.array_equal(a.center, b.center) for a, b in zip(first, second, strict=True))
    assert tell_math.confidence(.2, .2, .8, model.config) == 0
    assert tell_math.confidence(.02, .9, .8, model.config) > .9


def test_chat_confirmation_stays_private_and_owner_state_expires(ledger, monkeypatch):
    from interfaces.api.routes.chat import ChatRequest, chat, get_history
    from services.screen_watch.commands import local_request

    clock, store, bus, cfg, model = ledger
    _train(ledger)
    active = model.record(tuple(_pattern(model, 'stuck')))
    monkeypatch.setattr(tells, '_live', model)
    token = local_request.set(True)
    try:
        prior = asyncio.run(get_history())
        reply = asyncio.run(chat(ChatRequest(message='yeah I was stuck', speak=True)))
        assert reply.model == 'tells' and reply.private and not reply.allow_speech
        assert reply.response == f'Marked tell_{active.id} as stuck.'
        assert asyncio.run(get_history()) == prior
        with origin_scope(True):
            assert asyncio.run(tells.chat_confirmation('annoyed')) is None
        assert asyncio.run(tells.chat_confirmation("I wasn't stuck")) is None
        assert asyncio.run(tells.chat_confirmation('am I tired?')) is None
    finally:
        local_request.reset(token)
    assert 'yeah I was stuck' not in store.path.read_bytes().decode('utf-8', errors='ignore')
    owner = OwnerContext(store, bus, cfg.owner)
    assert owner.snapshot().stuck == active.confidence
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stuck', 0.))
    bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('neutral'))
    assert owner.snapshot().stuck == 0
    assert owner.snapshot().mood_guess == 'neutral'
    clock.advance(seconds=cfg.owner.tell_ttl_seconds + 1)
    assert owner.snapshot().tell_id is None
    assert model.confirm(TELL_LABELS.index('frustrated') + 1) == 0


def test_history_retention_trims_replay_and_rebuilds_baseline_after_kill(ledger):
    clock, store, bus, _, model = ledger
    old = (1.,) * len(TELL_FEATURES)
    recent = (2.,) * len(TELL_FEATURES)
    model.record(old)
    clock.advance(days=56)
    model.record(recent)
    clock.advance(days=7)
    bus.kill_sensor(Sensor.TELLS)
    model.maintain()
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM tell_windows').fetchone()[0] == 1
        row = db.execute('SELECT * FROM tell_baselines').fetchone()
        assert (row['samples'], row['m_key_mean'], row['v_key_mean']) == (1, 2, 0)
    assert len(bus.recent(EventName.OWNER_TELL)) == len(bus.replay()) == 1
    assert model.record(recent) is None


def test_nightly_fit_runs_once_and_cli_can_refit_and_describe(ledger, monkeypatch, capsys):
    from interfaces.cli.friday import main

    clock, store, _, cfg, model = ledger
    _train(ledger)
    clock.advance(days=1)
    model.maintain()
    tells.Tells(store, model.bus, cfg).maintain()
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM tell_fits WHERE nightly=1').fetchone()[0] == 1
    monkeypatch.setattr(tells.cognition, 'path', store.path)
    monkeypatch.setattr(tells, 'StateStore', lambda _: store)
    monkeypatch.setattr(tells, 'load_settings', lambda: cfg)
    assert main(['tells', 'list'], None) == 0 and 'tell_' in capsys.readouterr().out
    assert main(['tells', 'why'], None) == 0
    assert main(['tells', 'train'], None) == 0 and 'Trained 6 tells' in capsys.readouterr().out
    assert main(['tells', 'off'], None) == 0
    assert not model.bus.sensor_enabled(Sensor.TELLS)
    off = cfg.model_copy(update={'sensors': cfg.sensors.model_copy(update={'tells': False})})
    monkeypatch.setattr(tells, 'load_settings', lambda: off)
    assert main(['tells', 'on'], None) == 1
    assert not model.bus.sensor_enabled(Sensor.TELLS)
    monkeypatch.setattr(tells, 'load_settings', lambda: cfg)
    assert main(['tells', 'on'], None) == 0
    assert model.bus.sensor_enabled(Sensor.TELLS)


def test_badge_privacy_gate_and_off_stop_input_hook(ledger, monkeypatch):
    clock, store, bus, _, model = ledger
    sensor = tell_sensor.TellSensor(model)
    approved = tell_sensor.Foreground(1, 123, 456, 789)
    host = SimpleNamespace(approved=approved, matches=True, started=0, stopped=0)

    class Hooks:
        running = False

        def start(self):
            host.started += 1
            self.running = True

        def stop(self, timeout):
            host.stopped += 1
            self.running = False

    monkeypatch.setattr(tell_sensor, 'WINDOWS', True)
    monkeypatch.setattr(tell_sensor, '_foreground', lambda: host.approved)
    monkeypatch.setattr(tell_sensor, '_same_window', lambda _: host.matches)
    monkeypatch.setattr(tell_sensor, '_make_hooks', lambda _: Hooks())
    monkeypatch.setattr('services.friday_island_server.events.live_connected', lambda: True)
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    sensor.tick()
    assert host.started == 0 and sensor.status() == {'tells_enabled': True, 'tells_active': False}
    owner = object()
    sensor.heartbeat(owner, True)
    sensor.tick()
    assert host.started == 1 and sensor.status()['tells_active']
    sensor.key(False)
    host.matches = False  # Even a title change in the same HWND fences the hook immediately.
    sensor.key(True)
    assert sensor.window.keys == 1 and sensor.window.corrections == 0
    host.approved = None
    sensor.tick()
    assert sensor.window is None and not sensor.status()['tells_active']

    host.approved, host.matches = approved, True
    sensor.tick()
    for i in range(120):
        sensor.key(i % 12 == 0)
        clock.advance(seconds=.25)
        sensor.heartbeat(owner, True)
        sensor.tick()
    with store.connection() as db:
        [window] = db.execute('SELECT x_typing_speed,x_correction_ratio FROM tell_windows').fetchall()
        assert tuple(window) == pytest.approx((240, 10 / 120))
    clock.advance(seconds=5)
    sensor.tick()
    assert host.stopped == 1 and sensor.window is None
    sensor.heartbeat(owner, True)
    sensor.tick()
    bus.kill_sensor(Sensor.TELLS)
    sensor.tick()
    assert host.stopped == 2 and sensor.window is None and not sensor.status()['tells_enabled']
    sensor.close()


def test_unavailable_sensor_flag_revokes_existing_permission(ledger, monkeypatch):
    clock, _, bus, _, model = ledger
    sensor = tell_sensor.TellSensor(model)
    monkeypatch.setattr(tell_sensor, 'WINDOWS', True)
    sensor.heartbeat(object(), True)
    sensor.approved = tell_sensor.Foreground(1, 123, 456, 789)
    sensor.window = tell_sensor.InputWindow(clock.now().timestamp(), model.config)

    def unavailable(*_, **__):
        raise sqlite3.OperationalError('fixture database unavailable')

    monkeypatch.setattr(bus, 'sensor_enabled', unavailable)
    assert sensor.status() == {'tells_enabled': False, 'tells_active': False}
    assert not sensor.badges and sensor.approved is None and sensor.window is None


@pytest.mark.parametrize('title', ['Private Browsing', 'Online Banking', 'My custom privacy exclusion'])
def test_foreground_respects_existing_and_configured_denylist(title, tmp_path, monkeypatch):
    from services.plugin_storage import Settings

    monkeypatch.setattr('services.screen_watch.capture.foreground',
                        lambda: dict(scope=dict(hwnd=11, pid=0), title=title, app='browser'))
    monkeypatch.setattr('services.activity_plugin.current', lambda: None)
    monkeypatch.setattr('services.plugin_runtime.current_manager', lambda: SimpleNamespace(data_root=tmp_path))
    monkeypatch.setattr(tell_sensor, '_same_window', lambda _: True)
    Settings(tmp_path / 'plugins' / 'activity' / 'settings.json').set(
        'activity', {'excluded_title_fragments': ['my custom privacy exclusion']})
    assert tell_sensor._foreground() is None


@pytest.mark.skipif(os.name != 'nt', reason='Windows struct definitions')
def test_win32_boundary_reduces_key_identity_and_ignores_injected_input(monkeypatch):
    from interfaces.body import sensors

    reduced = []
    counter = sensors.InputCounter(SimpleNamespace(key=reduced.append))
    counter._ready.set()
    monkeypatch.setattr(sensors.user32, 'CallNextHookEx', lambda *_: 42)
    for vk, flags in [(0x41, 0), (0x5A, 0), (sensors.VK_BACK, 0), (sensors.VK_DELETE, 0),
                      (0x42, sensors.LLKHF_INJECTED)]:
        data = sensors.KBDLLHOOKSTRUCT(vk, 0, flags, 0, 0)
        assert counter._keyboard(0, sensors.WM_KEYDOWN, ctypes.addressof(data)) == 42
    assert reduced == [False, False, True, True]
    assert counter.take() == (0, 0)


@pytest.mark.skipif(os.name != 'nt', reason='Windows hook bindings')
@pytest.mark.parametrize('second_hook', [22, 0])
def test_win32_stop_unhooks_all_installed_handles(monkeypatch, second_hook):
    from interfaces.body import sensors

    pumping, quit_loop = Event(), Event()
    handles = iter([11, second_hook])
    unhooked = []

    def message(*_):
        pumping.set()
        quit_loop.wait(2)
        return 0

    monkeypatch.setattr(sensors.user32, 'PeekMessageW', lambda *_: 0)
    monkeypatch.setattr(sensors.kernel32, 'GetCurrentThreadId', lambda: 1)
    monkeypatch.setattr(sensors.user32, 'SetWindowsHookExW', lambda *_: next(handles))
    monkeypatch.setattr(sensors.user32, 'UnhookWindowsHookEx', unhooked.append)
    monkeypatch.setattr(sensors.user32, 'GetMessageW', message)
    monkeypatch.setattr(sensors.user32, 'PostThreadMessageW', lambda *_: quit_loop.set())
    counter = sensors.InputCounter(SimpleNamespace())
    counter.start()
    if second_hook:
        assert pumping.wait(2) and counter.running
    else:
        counter._thread.join(2)
    counter.stop(2)
    assert not counter.running
    assert unhooked == ([11, 22] if second_hook else [11])


def test_authenticated_runtime_transmits_only_status_and_releases_badge(ledger, monkeypatch):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import runtime
    from services.friday_island_server.config import load_config
    from services.friday_island_server.server import ORIGINS, Bridge

    _, store, _, _, model = ledger
    sensor = tell_sensor.TellSensor(model)
    monkeypatch.setattr(tell_sensor, 'WINDOWS', True)
    monkeypatch.setattr(runtime, 'presence_summary', dict)
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)

    async def stub(**_):
        return {}

    monkeypatch.setattr(body, 'body', stub)
    monkeypatch.setattr(chat, 'automation_status', stub)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    path = store.path.with_name('island.json')
    token = load_config(path).connection.token
    bridge = Bridge(path=path, runtime=runtime.FridayRuntime(tells=sensor))

    async def run():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}', origin=ORIGINS[0]) as ws:
                await ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'test', 'token': token}))
                while (frame := json.loads(await ws.recv()))['type'] != 'runtime_state':
                    pass
                assert frame['tells_enabled'] is True and frame['tells_active'] is False
                assert 'features_summary' not in frame
                await ws.send(json.dumps({'v': 1, 'type': 'runtime_action', 'id': 'badge',
                                          'action': 'tells_visibility', 'value': 'visible'}))
                while (frame := json.loads(await ws.recv())).get('id') != 'badge':
                    pass
                assert frame['ok'] and sensor.badges
        assert sensor.badges == {}

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_numeric_event_schema_and_off_default_reject_text_and_input(ledger, foundation):
    _, _, bus, _, model = ledger
    _, store, _, settings = foundation
    with pytest.raises(ValidationError):
        OwnerTell(1, .8, ('x',) * len(TELL_FEATURES))
    with pytest.raises(ValueError):
        model.record(('keystroke',) * len(TELL_FEATURES))
    bus.configure_foundation(store, settings().foundation_sensors)
    assert not bus.sensor_enabled(Sensor.TELLS)
    assert model.record(tells.ZERO_VECTOR) is None and bus.replay() == []
