import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.alive_events import DeskPetDownload, EventName, Sensor
from services.friday_island_server.desk_pet import DEMO_POSES, DeskPet, GazeAnchor
from services.friday_island_server.desk_pet_sources import SESSION_DISPLAY, PowerSetting, SystemReading, display_value
from test_moments import foundation


class Display:
    state = 'on'
    unlocks = 0
    running = False

    def start(self):
        self.running = True

    def snapshot(self):
        return self.state, self.unlocks

    def close(self):
        self.running = False


@pytest.fixture
def desk(foundation):
    clock, store, bus, load = foundation
    settings = load(desk_pet={'enabled': True, 'cursor_follow': True}, sensors={'activity': True})
    bus.configure_foundation(store, settings.foundation_sensors)
    display = Display()
    sample = SimpleNamespace(reading=SystemReading(idle_seconds=2, cpu_percent=12, ram_percent=48),
                             hardware=(None, None), pointer=(132, 80))
    pet = DeskPet(store, bus, settings.desk_pet, display=display,
                  system=SimpleNamespace(sample=lambda: sample.reading), read_hardware=lambda: sample.hardware,
                  pointer=lambda: sample.pointer)
    pet.tick()
    return pet, clock, store, bus, display, sample


def expect_pose(pet, pose, trigger):
    assert pet.view['pose'] == pose and pet.view['trigger'] == trigger


def test_display_notification_values_are_strict():
    setting = PowerSetting(value=2, length=4)
    setting.guid[:] = SESSION_DISPLAY
    assert display_value(setting) == 'dim'
    setting.value = 1
    assert display_value(setting) == 'on'
    setting.value = 0
    assert display_value(setting) == 'off'
    setting.length = 3
    assert display_value(setting) is None


def test_dim_lock_wake_and_long_idle(desk):
    pet, clock, _, _, display, sample = desk
    expect_pose(pet, 'idle', 'ambient')
    assert pet.cursor_allowed
    for state in ('dim', 'off', 'locked'):
        display.state = state
        clock.advance(seconds=1)
        pet.tick()
        expect_pose(pet, 'nap', 'display')
        assert not pet.cursor_allowed and not pet.view['cursor_follow']
    display.state, display.unlocks = 'on', 1
    clock.advance(seconds=1)
    pet.tick()
    expect_pose(pet, 'wake', 'unlock')
    clock.advance(seconds=pet.settings.cue_seconds)
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')
    sample.reading = replace(sample.reading, idle_seconds=pet.settings.idle_seconds)
    clock.advance(seconds=pet.settings.sample_seconds)
    pet.tick()
    expect_pose(pet, 'nap', 'idle')


def test_high_cpu_must_hold_and_battery_recovers_with_hysteresis(desk):
    pet, clock, _, bus, _, sample = desk
    tick = pet.settings.sample_seconds
    sample.reading = replace(sample.reading, cpu_percent=pet.settings.cpu_percent)
    clock.advance(seconds=tick)
    pet.tick()
    for _ in range(int(pet.settings.cpu_hold_seconds / tick) - 1):
        clock.advance(seconds=tick)
        pet.tick()
        expect_pose(pet, 'idle', 'ambient')
    clock.advance(seconds=tick)
    pet.tick()
    expect_pose(pet, 'strain', 'cpu')
    receipt = bus.replay()[-1]['payload']
    assert receipt['cpu_high_seconds'] == pet.settings.cpu_hold_seconds
    clock.advance(seconds=pet.settings.cue_seconds)
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')  # This hot episode already got a cue.

    sample.reading = replace(sample.reading, cpu_percent=0, battery_percent=19, plugged=False, charging=False)
    clock.advance(seconds=tick)
    pet.tick()
    expect_pose(pet, 'droop', 'battery')
    sample.reading = replace(sample.reading, battery_percent=22)
    clock.advance(seconds=tick)
    pet.tick()
    expect_pose(pet, 'droop', 'battery')
    sample.reading = replace(sample.reading, plugged=True, charging=True)
    clock.advance(seconds=tick)
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')
    assert bus.replay()[-1]['payload']['charging'] is True


@pytest.mark.parametrize('temp,ram,trigger', [(89, 30, 'temperature'), (None, 95, 'ram')])
def test_thermal_and_memory_cues_keep_unavailable_readings_unknown(desk, temp, ram, trigger):
    pet, clock, _, bus, _, sample = desk
    sample.reading = replace(sample.reading, ram_percent=ram)
    sample.hardware = (temp, False)
    clock.advance(seconds=pet.settings.hardware_seconds)
    pet.tick()
    expect_pose(pet, 'strain', trigger)
    assert bus.replay()[-1]['payload']['temperature_c'] == temp
    sample.reading = replace(sample.reading, ram_percent=50)
    sample.hardware = (None, True)
    clock.advance(seconds=pet.settings.hardware_seconds)
    pet.tick()
    expect_pose(pet, 'tilt', 'headphones')
    assert bus.replay()[-1]['payload']['headphones'] is True


def test_download_watcher_projects_count_and_respects_private_apps(desk, tmp_path, monkeypatch):
    from services.watch import auto

    pet, clock, store, bus, _, _ = desk
    monkeypatch.setattr(auto, 'DOWNLOADS', tmp_path)
    monkeypatch.setattr(auto, 'event_bus', bus)
    monkeypatch.setattr(auto, 'read_load', lambda: (0, None, False))
    monkeypatch.setattr(auto, 'announce', lambda *_: None)
    monkeypatch.setattr(auto.asked, 'check', lambda *_: [])
    partial = tmp_path / 'keep-this-private.zip.crdownload'
    partial.write_bytes(b'fake')
    count = 0

    async def steps(_):
        nonlocal count
        count += 1
        if count > 1:
            raise asyncio.CancelledError
        partial.rename(partial.with_suffix(''))
        clock.advance(seconds=1)

    monkeypatch.setattr(auto, 'asyncio', SimpleNamespace(sleep=steps, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(auto.run_watches())
    pet.tick()
    expect_pose(pet, 'perk', 'download')
    events = bus.replay()
    assert any(e['topic'] == EventName.DESK_PET_DOWNLOAD and e['payload'] == {'count': 1} for e in events)
    assert bus.replay()[-1]['payload']['downloads'] == 1

    clock.advance(seconds=pet.settings.cue_seconds)
    bus.publish('activity.app_changed', {'category': 'private', 'title': 'do-not-persist'}, plugin_id='activity')
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')
    bus.publish('activity.app_changed', {'category': 'coding', 'process': 'also-private'}, plugin_id='activity')
    pet.tick()
    expect_pose(pet, 'tilt', 'app')
    assert not any(string in store.path.read_bytes()
                   for string in (b'keep-this-private', b'do-not-persist', b'also-private'))


def test_opt_in_kill_expired_events_and_demo(desk, foundation):
    pet, clock, _, bus, display, _ = desk
    assert not foundation[3]().desk_pet.enabled and not foundation[3]().desk_pet.cursor_follow
    bus.publish(EventName.DESK_PET_DOWNLOAD, DeskPetDownload(1))
    clock.advance(seconds=pet.settings.signal_ttl_seconds + 1)
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')
    assert pet.start_demo()
    for pose in DEMO_POSES:
        pet.tick()
        expect_pose(pet, pose, 'demo')
        assert pet.view['demo_gaze'] is (pose == 'idle')
        clock.advance(seconds=pet.settings.demo_step_seconds)
    pet.tick()
    expect_pose(pet, 'idle', 'ambient')
    bus.kill_sensor(Sensor.DESK_PET)
    pet.tick()
    assert not display.running and pet.view is None and not pet.cursor_allowed
    assert bus.publish(EventName.DESK_PET_DOWNLOAD, DeskPetDownload(1)) is None and not pet.start_demo()


def test_cursor_stream_caps_rate_deduplicates_and_stops_locked(desk, monkeypatch):
    from services.friday_island_server import desk_pet

    pet, clock, store, bus, display, sample = desk
    delays, events = [], []
    initial = len(bus.replay())

    async def sleep(seconds):
        delays.append(seconds)
        clock.advance(seconds=seconds)
        if len(delays) == 2:
            sample.pointer = (38, 90)
        if len(delays) == 3:
            display.state = 'locked'

    async def send(value):
        events.append(value)

    monkeypatch.setattr(desk_pet, 'asyncio', SimpleNamespace(sleep=sleep))
    asyncio.run(pet.stream_cursor(GazeAnchor(x=100, y=90, radius=50), send))
    assert delays == [1 / pet.settings.cursor_hz] * 3
    assert [(event['x'], event['y']) for event in events] == [(.64, -.2), (-1, 0)]
    assert events[1]['at'] - events[0]['at'] == pytest.approx(2 / pet.settings.cursor_hz, abs=1e-6)
    assert len(bus.replay()) == initial and b'"cursor"' not in store.path.read_bytes()


def test_desk_pet_demo_and_gaze_use_authenticated_loopback(desk, tmp_path, monkeypatch):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosedError

    from services.friday_island_server.config import load_config
    from services.friday_island_server.desk_pet import demo
    from services.friday_island_server.plugins import Registry
    from services.friday_island_server.server import ORIGINS, Bridge

    pet, _, _, _, _, _ = desk

    class Runtime:
        desk_pet = pet

        async def snapshot(self, _):
            return {'last': 0, 'desk_pet': pet.view}

        def disconnect(self, _):
            pass

    path = tmp_path / 'island.json'
    config = load_config(path)
    monkeypatch.setenv('FRIDAY_ISLAND_CONFIG', str(path))
    bridge = Bridge(path=path, registry=Registry([]), runtime=Runtime())

    async def check():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS) as server:
            port = server.sockets[0].getsockname()[1]
            config.connection.port = port
            path.write_text(config.model_dump_json(), encoding='utf-8')
            uri = f'ws://127.0.0.1:{port}'
            async with connect(uri, origin=ORIGINS[0]) as rejected:
                await rejected.send(json.dumps({'v': 1, 'type': 'desk_pet', 'id': 'bad', 'action': 'track'}))
                with pytest.raises(ConnectionClosedError):
                    await rejected.recv()
            async with connect(uri, origin=ORIGINS[0]) as ws:
                async def receive(kind):
                    while True:
                        row = json.loads(await ws.recv())
                        if row['type'] == kind:
                            return row

                await ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'test', 'token': config.connection.token}))
                assert (await receive('handshake'))['ok']
                value = GazeAnchor(x=100, y=90, radius=50).model_dump_json()
                await ws.send(json.dumps({'v': 1, 'type': 'desk_pet', 'id': 'eyes', 'action': 'track', 'value': value}))
                assert (await receive('desk_pet'))['ok']
                cue = await receive('desk_pet_cursor')
                assert (cue['x'], cue['y']) == (.64, -.2)
                await ws.send(json.dumps({'v': 1, 'type': 'desk_pet', 'id': 'stop', 'action': 'track'}))
                assert (await receive('desk_pet'))['ok']
            assert 'playing' in await asyncio.to_thread(demo)

    asyncio.run(asyncio.wait_for(check(), timeout=10))
