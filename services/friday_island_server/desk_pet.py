"""Offline desk-pet cues and their aggregate decision history."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import replace
from datetime import datetime
from typing import Annotated

from pydantic import Field

from core.alive_config import DeskPetSettings, Settings, load_settings
from core.alive_events import DeskPetState, EventName, PetDisplay, PetPose, PetTrigger, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus
from .desk_pet_sources import DisplayMonitor, SystemMonitor, SystemReading, cursor, hardware

logger = logging.getLogger(__name__)
DEMO_POSES: tuple[PetPose, ...] = ('idle', 'nap', 'perk', 'strain', 'droop', 'wake', 'tilt')
SLEEP_DISPLAYS = {'dim', 'off', 'locked'}


class GazeAnchor(Settings):
    x: Annotated[float, Field(ge=-2**31, le=2**31 - 1)]
    y: Annotated[float, Field(ge=-2**31, le=2**31 - 1)]
    radius: Annotated[float, Field(ge=1, le=2**16)]

    def offsets(self, point: tuple[int, int]) -> tuple[float, float]:
        return tuple(round(min(1., max(-1., (coordinate - anchor) / self.radius)), 2)
                     for coordinate, anchor in zip(point, (self.x, self.y), strict=True))


class DeskPet:
    def __init__(self, store: StateStore, bus: EventBus, settings: DeskPetSettings, *,
                 display=None, system=None, read_hardware=hardware, pointer=cursor):
        self.store, self.bus, self.settings = store, bus, settings
        self.display = display if display is not None else DisplayMonitor()
        self.system = system if system is not None else SystemMonitor()
        self.read_hardware, self.pointer = read_hardware, pointer
        self.active = False
        self.view: dict | None = None
        self.reading = SystemReading()
        self.health_at = self.hardware_at = self.report_at = float('-inf')
        self.display_state: PetDisplay = 'unknown'
        self.unlock_count = 0
        self.wake_pending = False
        self.low_battery = False
        self.pressure: PetTrigger | None = None
        self.cpu_since: float | None = None
        self.shot: tuple[PetPose, PetTrigger, float] | None = None
        self.used: dict[PetTrigger, float] = {}
        self.demo_at: float | None = None
        self.demo_lock = threading.Lock()
        self.last_report: DeskPetState | None = None
        with store.connection() as db:
            self.event_id = db.execute('SELECT COALESCE(MAX(id), 0) FROM foundation_event_log').fetchone()[0]

    @property
    def cursor_allowed(self) -> bool:
        return (self.active and self.settings.cursor_follow and self.demo_at is None
                and self.view is not None and self.view['cursor_follow']
                and self.display.snapshot()[0] not in SLEEP_DISPLAYS)

    async def stream_cursor(self, anchor: GazeAnchor, send):
        previous = None
        while self.cursor_allowed:
            point = self.pointer()
            offsets = anchor.offsets(point) if point is not None else None
            if offsets is not None and offsets != previous:
                previous = offsets
                # This in-memory event goes only to the subscribed Island socket.
                await send({'x': offsets[0], 'y': offsets[1], 'at': self.store.clock.now().timestamp()})
            await asyncio.sleep(1 / self.settings.cursor_hz)

    def start_demo(self) -> bool:
        if not self.bus.sensor_enabled(Sensor.DESK_PET):
            return False
        with self.demo_lock:
            self.demo_at = self.store.clock.now().timestamp()
        return True

    def _events(self, stamp: float) -> tuple[int, bool]:
        cfg = self.settings
        with self.store.connection() as db:
            activity = self.bus.sensor_enabled(Sensor.ACTIVITY, db=db)
            rows = db.execute('SELECT id,topic,payload,at FROM foundation_event_log '
                              'WHERE topic IN (?,?) AND id>? AND at<=? ORDER BY id',
                              (EventName.DESK_PET_DOWNLOAD, EventName.APP_SWITCHED, self.event_id, stamp)).fetchall()
            if rows:
                self.event_id = rows[-1]['id']
            downloads, app = 0, False
            for row in rows:
                if row['at'] < stamp - cfg.signal_ttl_seconds:
                    continue
                if row['topic'] == EventName.DESK_PET_DOWNLOAD:
                    downloads += json.loads(row['payload'])['count']
                elif activity:
                    app = json.loads(row['payload'])['category'] is not None
            return downloads, app

    def _emit(self, now: datetime, pose: PetPose, trigger: PetTrigger, *,
              cpu_high=0., downloads=0, app=False, new=False, demo_gaze=False):
        r, stamp = self.reading, now.timestamp()
        state = DeskPetState(pose, trigger, self.display_state, r.idle_seconds, r.cpu_percent, cpu_high,
                             r.temperature_c, r.ram_percent, r.battery_percent, r.plugged, r.charging, r.headphones,
                             downloads, app)
        changed = (new or self.view is None or self.view['pose'] != pose or self.view['display'] != self.display_state
                   or self.view['trigger'] != trigger)
        forced = downloads or app or changed or (self.last_report and self.last_report.headphones != state.headphones)
        if forced or (stamp - self.report_at >= self.settings.report_seconds and state != self.last_report):
            event = self.bus.publish(EventName.DESK_PET_STATE, state, plugin_id='desk_pet')
            if event is None:
                self.view = None
                return
            self.report_at, self.last_report = stamp, state
            if changed:
                self.view = {'id': event['log_id'], 'pose': pose, 'trigger': trigger, 'display': self.display_state,
                             'cursor_follow': self.settings.cursor_follow and pose != 'nap' and self.demo_at is None,
                             'demo_gaze': demo_gaze,
                             'expires_at': self.shot[2] if self.shot is not None and self.demo_at is None else None}

    def _sample(self, stamp: float) -> tuple[float, bool]:
        cfg = self.settings
        headphones_changed = False
        if stamp - self.health_at >= cfg.sample_seconds or stamp < self.health_at:
            if stamp - self.health_at > cfg.cpu_hold_seconds or stamp < self.health_at:
                self.cpu_since = None
            self.health_at = stamp
            sample = self.system.sample()
            if sample.cpu_percent is not None and sample.cpu_percent >= cfg.cpu_percent:
                self.cpu_since = stamp if self.cpu_since is None else self.cpu_since
            else:
                self.cpu_since = None
            self.reading = replace(sample, temperature_c=self.reading.temperature_c, headphones=self.reading.headphones)
        if stamp - self.hardware_at >= cfg.hardware_seconds or stamp < self.hardware_at:
            self.hardware_at = stamp
            temperature, phones = self.read_hardware()
            headphones_changed = self.reading.headphones is not None and phones is not None and phones != self.reading.headphones
            self.reading = replace(self.reading, temperature_c=temperature, headphones=phones)
        return (stamp - self.cpu_since if self.cpu_since is not None else 0.), headphones_changed

    def tick(self):
        if not self.bus.sensor_enabled(Sensor.DESK_PET):
            self.close()
            return
        if not self.active:
            self.display.start()
            self.active = True
        now = self.store.clock.now()
        stamp = now.timestamp()
        display, unlocked = self.display.snapshot()
        previous, self.display_state = self.display_state, display
        self.wake_pending |= unlocked != self.unlock_count or (previous == 'off' and display == 'on')
        self.unlock_count = unlocked
        cfg = self.settings
        downloads, app = self._events(stamp)
        with self.demo_lock:
            if self.demo_at is not None:
                self.shot = None
                index = int(max(0., stamp - self.demo_at) // cfg.demo_step_seconds)
                if index < len(DEMO_POSES):
                    self._emit(now, DEMO_POSES[index], 'demo', demo_gaze=index == 0)
                    return
                self.demo_at = None

        cpu_high, headphones = self._sample(stamp)
        r = self.reading
        pressure: PetTrigger | None = ('cpu' if cpu_high >= cfg.cpu_hold_seconds else
                                      'temperature' if r.temperature_c is not None and r.temperature_c >= cfg.temperature_c else
                                      'ram' if r.ram_percent is not None and r.ram_percent >= cfg.ram_percent else None)
        strain = pressure if self.pressure is None else None
        self.pressure = pressure
        battery_threshold = cfg.battery_recover if self.low_battery else cfg.battery_low
        self.low_battery = r.plugged is False and r.battery_percent is not None and r.battery_percent <= battery_threshold
        sleeping = display in SLEEP_DISPLAYS or (r.idle_seconds is not None and r.idle_seconds >= cfg.idle_seconds)
        if sleeping or (self.shot is not None and stamp >= self.shot[2]):
            self.shot = None
        cue: tuple[PetPose, PetTrigger] | None = None
        if not sleeping:
            cue = (('wake', 'unlock') if self.wake_pending else ('perk', 'download') if downloads else
                   ('strain', strain) if strain else ('tilt', 'app') if app else ('tilt', 'headphones') if headphones else None)
            self.wake_pending = False
        new = bool(cue and stamp - self.used.get(cue[1], float('-inf')) >= cfg.cue_cooldown_seconds)
        if new and cue is not None:
            self.used[cue[1]] = stamp
            self.shot = *cue, stamp + cfg.cue_seconds
        if sleeping:
            pose, trigger = 'nap', 'display' if display in SLEEP_DISPLAYS else 'idle'
        elif self.shot is not None:
            pose, trigger, _ = self.shot
        elif self.low_battery:
            pose, trigger = 'droop', 'battery'
        else:
            pose, trigger = 'idle', 'ambient'
        self._emit(now, pose, trigger, cpu_high=cpu_high, downloads=downloads, app=app, new=new)

    def close(self):
        if self.active:
            self.active = False
            self.view = None
            self.display.close()


def status() -> str:
    from services.mind.cognition import cognition

    settings = load_settings()
    if not settings.desk_pet.enabled:
        return 'Desk pet is off. Enable desk_pet.enabled in the local alive configuration.'
    if not cognition.path.is_file():
        return 'Start the Island backend to see what Mochi is reacting to.'
    store = StateStore(cognition.path)
    if store.get('sensors', Sensor.DESK_PET, True) is False:
        return 'Desk pet collection is disabled.'
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='foundation_event_log'").fetchone():
            return 'No desk pet decisions have been recorded yet.'
        result = db.execute('SELECT payload FROM foundation_event_log WHERE topic=? ORDER BY id DESC LIMIT 1',
                            (EventName.DESK_PET_STATE,)).fetchone()
    if result is None:
        return 'No desk pet decisions have been recorded yet.'
    row = json.loads(result[0])
    cause = {
        'ambient': 'No system cue currently takes priority.', 'display': 'The display is dimmed, off, or locked.',
        'idle': 'Windows reported a long period without input.', 'download': 'A file finished arriving in Downloads.',
        'cpu': 'CPU load stayed above the configured threshold.', 'temperature': 'The CPU temperature reached the threshold.',
        'ram': 'RAM usage reached the threshold.', 'battery': 'The battery is low and the laptop is unplugged.',
        'unlock': 'Windows reported a display wake or session unlock.', 'app': 'The activity tracker reported an app switch.',
        'headphones': 'The default audio output changed between headphones and another device.', 'demo': 'The manual demo is running.',
    }[row['trigger']]
    return f"Mochi chose {row['pose']}. {cause}\n{json.dumps(row, ensure_ascii=False)}"


def demo() -> str:
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect
    from .config import config_path, load_config

    path = config_path()
    if not path.is_file():
        return 'Open Island with the full FRIDAY backend first.'
    try:
        connection = load_config(path).connection
        with connect(f'ws://127.0.0.1:{connection.port}', origin='http://tauri.localhost', proxy=None, open_timeout=3) as ws:
            ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'hello', 'token': connection.token}))
            if json.loads(ws.recv(timeout=3)).get('ok') is True:
                ws.send(json.dumps({'v': 1, 'type': 'desk_pet', 'id': 'desk-pet-demo', 'action': 'demo'}))
                for _ in range(8):
                    reply = json.loads(ws.recv(timeout=3))
                    if reply.get('id') == 'desk-pet-demo':
                        return ('Mochi is playing the desk pet demo on Island.' if reply.get('ok') is True else
                                'Enable desk_pet.enabled and restart FRIDAY to use the demo.')
    except (OSError, ValueError, WebSocketException):
        pass
    return 'Could not reach the authenticated Island bridge. Start FRIDAY and try again.'
