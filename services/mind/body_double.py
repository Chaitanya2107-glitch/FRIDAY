"""Synchronize Mochi with one explicitly chosen local task window."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from threading import RLock
from typing import TYPE_CHECKING

from core.alive_config import BodyDoubleCue
from core.alive_events import BodyDoubleCompleted, EventName, Sensor
from core.logger import logger

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

KEY = Sensor.BODY_DOUBLE.value
MINUTE = 60
_job: BodyDouble | None = None


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    created: float


@dataclass(frozen=True)
class Observation:
    window: Window | None = None
    idle: float | None = None
    closed: bool = False


@cache
def _windows():
    from plugins.scenes.desktop import Windows

    return Windows()


def observe(target: Window | None) -> Observation:
    from services.activity_plugin import approved_foreground
    from services.briefing_context import input_idle_seconds
    from services.desktop_visibility import suppressed

    if suppressed():
        return Observation()
    approved = approved_foreground()
    window = None
    if (approved and not approved.get('friday_owned') and approved['app'] != 'friday-island'
            and approved['title'].casefold() not in {'friday island', 'friday hud'}):
        scope = approved['scope']
        window = Window(scope['hwnd'], scope['pid'], scope['created'])
    closed = bool(target and window != target and not _windows().alive(target.hwnd, {'pid': target.pid, 'created': target.created}))
    return Observation(window, input_idle_seconds() if window else None, closed)


def _scenes():
    from services.plugin_runtime import current_manager

    manager = current_manager()
    return manager.get_service('scenes') if manager is not None else None


def _scene_id(engine) -> str | None:
    if not engine or engine.closed or engine.needs_recovery:
        return None
    active = engine.active or {}
    if active.get('key') == KEY and active['phase'] == 'active' and not active.get('remote_origin'):
        return active['id']
    return None


@dataclass
class Session:
    id: str
    task: str
    started: float
    sampled_at: float
    saved_at: float
    target: Window | None = None
    phase: str = 'waiting'
    spent: float = 0.
    block: float = 0.
    break_at: float = 0.
    stall_seen: bool = False
    sleepy: bool = False


class BodyDouble:
    def __init__(self, policy: MomentPolicy, *, sampler=observe, scenes=_scenes):
        self.policy, self.store, self.bus = policy, policy.store, policy.bus
        self.cfg, self.sampler, self.scenes = policy.settings.body_double, sampler, scenes
        self.lock = RLock()
        self.closed = False
        self.session: Session | None = None
        self.offer: tuple[float, float, str] | None = None
        self.finished_until = float('-inf')
        self.store.migrate('''
            CREATE TABLE IF NOT EXISTS body_double_sessions (
                id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, focus_seconds REAL NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS body_double_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, session TEXT, action TEXT NOT NULL, inputs TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS body_double_offers (night TEXT PRIMARY KEY, at REAL NOT NULL);
        ''')
        with self.store.connection() as db:
            db.execute('UPDATE body_double_sessions SET ended=? WHERE ended IS NULL', (self.store.clock.now().timestamp(),))
        self.subscription = self.bus.subscribe('focus.started', self.focus_started, plugin_id=KEY)

    def enabled(self) -> bool:
        return self.bus.sensor_enabled(Sensor.BODY_DOUBLE)

    def enable(self) -> None:
        self.store.set('sensors', KEY, True)

    def disable(self) -> None:
        self.bus.kill_sensor(Sensor.BODY_DOUBLE)
        with self.lock:
            self.offer = None
            self.finished_until = float('-inf')
            self._end(self.store.clock.now().timestamp(), 'disabled')

    @staticmethod
    def _record(db, stamp: float, session: Session | None, action: str, **inputs) -> None:
        db.execute('INSERT INTO body_double_decisions(at,session,action,inputs) VALUES(?,?,?,?)',
                   (stamp, session.id if session else None, action, json.dumps(inputs, allow_nan=False)))

    def queue_offer(self, minutes: float, source: str) -> None:
        now = self.store.clock.now()
        if not (self.cfg.offer_late_night and self.cfg.night.contains(now) and minutes >= self.cfg.minimum_offer_minutes
                and self.enabled()):
            return
        with self.lock:
            if self.closed:
                return
            if (self.offer is None or now.timestamp() - self.offer[0] >= self.cfg.offer_timeout_seconds
                    or source == 'task start' and self.offer[2] != source):
                self.offer = now.timestamp(), minutes, source

    def focus_started(self, event: dict) -> None:
        payload = event['payload']
        duration = payload.get('duration_s')
        if (event.get('plugin_id') == 'focus' and not payload.get('remote_origin') and not payload.get('resumed')
                and not payload.get('owner') and payload.get('phase') == 'focus' and payload.get('round') == 1
                and type(duration) in (float, int) and 0 < duration <= 24 * 60 * MINUTE):
            self.queue_offer(duration / MINUTE, 'focus timer')

    def _offer_cue(self, now: datetime) -> str | None:
        if self.offer is None:
            return None
        at, duration, source = self.offer
        stamp = now.timestamp()
        age = stamp - at
        if age < self.cfg.offer_delay_seconds:
            return None
        if age >= self.cfg.offer_timeout_seconds or not self.cfg.night.contains(now):
            self.offer = None
            return None
        if not self.policy.ready() or self.sampler(None).window is None:
            return None
        self.offer = None
        night = self.cfg.night
        day = (now - timedelta(days=1)).date() if night.start > night.end and now.strftime('%H:%M') < night.end else now.date()
        with self.store.connection() as db:
            first = db.execute('INSERT OR IGNORE INTO body_double_offers VALUES(?,?)', (day.isoformat(), stamp)).rowcount
            if first:
                self._record(db, stamp, None, 'offer', source=source, planned_minutes=duration)
                return f'A local {source} requested {duration:g} minutes during configured late hours.'
        return None

    def _start(self, ident: str, stamp: float) -> None:
        with self.store.connection() as db:
            inserted = db.execute('INSERT OR IGNORE INTO body_double_sessions(id,started) VALUES(?,?)', (ident, stamp)).rowcount
            if inserted:
                self.session = Session(ident, self.store.random.choice(self.cfg.tasks), stamp, stamp, stamp)
                self.finished_until = float('-inf')
                self._record(db, stamp, self.session, 'waiting')

    def _end(self, stamp: float, reason: str) -> bool:
        session, self.session = self.session, None
        if session is None:
            return False
        earned = reason == 'task closed' and session.spent >= self.cfg.minimum_completion_seconds

        def settle(db, completed):
            db.execute('UPDATE body_double_sessions SET ended=?,focus_seconds=?,completed=? WHERE id=? AND ended IS NULL',
                       (stamp, session.spent, int(completed), session.id))
            self._record(db, stamp, session, 'end', reason=reason, focus_seconds=session.spent, completed=completed)

        if earned and self.bus.publish(EventName.BODY_DOUBLE_COMPLETED, BodyDoubleCompleted(session.spent),
                                       plugin_id=KEY, before_commit=lambda db: settle(db, True)):
            return True
        with self.store.connection() as db:
            settle(db, False)
        return False

    def _step(self, session: Session, sample: Observation, now: datetime) -> tuple[BodyDoubleCue, str] | None:
        stamp = now.timestamp()
        elapsed = stamp - session.sampled_at
        session.sampled_at = stamp
        phase, sleepy = session.phase, session.sleepy
        if session.target is None:
            if sample.window is None or sample.idle is None or sample.idle >= self.cfg.idle_seconds:
                return None
            session.target = sample.window
        on_window = sample.window == session.target and sample.idle is not None
        observed = sample.window is not None and sample.idle is not None
        working = on_window and sample.idle < self.cfg.idle_seconds
        if phase == 'focus' and on_window and 0 < elapsed <= self.cfg.max_sample_gap_seconds:
            credit = max(0., elapsed - max(0., sample.idle - self.cfg.idle_seconds))
            session.block += credit
            session.spent += credit
        session.phase = 'focus' if working else 'break'
        session.sleepy = bool(observed and self.cfg.night.contains(now) and sample.idle >= self.cfg.sleepy_idle_seconds)
        reason = 'working' if working else 'idle' if on_window else 'window switch' if observed else 'unavailable'
        cue = None
        if phase == 'waiting':
            cue = ('start', 'The opted-in scene attached to the current task window.')
        elif phase == 'focus' and not working:
            session.break_at = stamp
            if observed:
                cue = ('break', f'The shared focus cycle paused after {reason}.')
        elif phase == 'break' and working:
            if stamp - session.break_at >= self.cfg.break_minutes * MINUTE or session.block >= self.cfg.focus_minutes * MINUTE:
                session.block = 0.
                session.task = self.store.random.choice(self.cfg.tasks)
        elif session.phase == 'break' and not session.stall_seen and observed and stamp - session.break_at >= self.cfg.stall_seconds:
            session.stall_seen = True
            cue = ('stall', f'A break reached the configured {self.cfg.stall_seconds:g}-second check-in threshold.')
        changed = phase != session.phase or sleepy != session.sleepy or cue is not None
        if changed or stamp - session.saved_at >= self.cfg.checkpoint_seconds:
            with self.store.connection() as db:
                db.execute('UPDATE body_double_sessions SET focus_seconds=? WHERE id=?', (session.spent, session.id))
                if changed:
                    self._record(db, stamp, session, session.phase, reason=reason, focus_seconds=session.spent,
                                 block_seconds=session.block, sleepy=session.sleepy, cue=cue[0] if cue else None)
            session.saved_at = stamp
        return cue

    def _announce(self, kind: BodyDoubleCue, why: str) -> bool:
        from services.mind.moments import IslandNotice, MomentCandidate

        candidate = MomentCandidate(KEY, IslandNotice(self.cfg.lines[kind]), self.cfg.urgency, 0, (), f'{KEY}.{kind}', why)
        return self.policy.submit(candidate) is candidate

    def tick(self) -> None:
        engine = self.scenes()
        cue = None
        with (engine.lock if engine is not None else nullcontext()), self.lock:
            if self.closed:
                return
            now = self.store.clock.now()
            stamp = now.timestamp()
            ident = _scene_id(engine)
            if not self.enabled():
                if ident:
                    engine.end('body_double_disabled')
                self._end(stamp, 'disabled')
                self.offer = None
                self.finished_until = float('-inf')
                return
            if self.session is not None and ident != self.session.id:
                self._end(stamp, 'scene ended')
            if ident is None:
                if engine is not None and not engine.active and not engine.awaiting():
                    if why := self._offer_cue(now):
                        cue = ('offer', why)
            else:
                self.offer = None
                if self.session is None:
                    self._start(ident, stamp)
                if self.session is not None:
                    sample = self.sampler(self.session.target) if self.policy.ready() else Observation()
                    if self.enabled():
                        if sample.closed and engine.end('body_double_task_closed')['ok']:
                            if self._end(stamp, 'task closed') and sample.window is not None:
                                cue = ('finish', 'The task window closed after a completed shared focus session.')
                        else:
                            cue = self._step(self.session, sample, now)
        if cue and not self.closed and self.enabled():
            if cue[0] == 'stall' and (self.policy.etiquette is None or not self.bus.sensor_enabled(Sensor.ETIQUETTE)):
                with self.store.connection() as db:
                    self._record(db, stamp, self.session, 'stall withheld', reason='Etiquette is off')
            else:
                admitted = self._announce(*cue)
                if cue[0] == 'offer' and not admitted:
                    with self.store.connection() as db:
                        db.execute('DELETE FROM body_double_offers WHERE at=?', (stamp,))
                if admitted and cue[0] == 'finish':
                    with self.lock:
                        self.finished_until = stamp + self.cfg.celebration_seconds

    def view(self) -> dict | None:
        engine = self.scenes()
        with (engine.lock if engine is not None else nullcontext()), self.lock:
            if self.closed or not self.enabled():
                return None
            ident = _scene_id(engine)
            if self.session is not None and self.session.id == ident:
                session = self.session
                progress = min(1., session.block / (self.cfg.focus_minutes * MINUTE))
                return dict(phase=session.phase, task=session.task, progress=progress, sleepy=session.sleepy)
            if engine is not None and not engine.active and self.store.clock.now().timestamp() < self.finished_until:
                return dict(phase='finished')
        return None

    def notice_visible(self, proposal: int) -> bool:
        engine = self.scenes()
        with (engine.lock if engine is not None else nullcontext()), self.lock, self.store.connection() as db:
            if self.closed or engine is None or not self.bus.sensor_enabled(Sensor.BODY_DOUBLE, db=db):
                return False
            row = db.execute('SELECT at,cooldown_key FROM moment_decisions WHERE proposal_id=? AND result=?',
                             (proposal, 'admitted')).fetchone()
            if row is None or self.sampler(None).window is None:
                return False
            if row['cooldown_key'] == f'{KEY}.offer':
                return not engine.active and not engine.awaiting()
            if row['cooldown_key'] == f'{KEY}.finish':
                return not engine.active and self.store.clock.now().timestamp() < self.finished_until
            return (self.session is not None and self.session.id == _scene_id(engine)
                    and row['at'] >= self.session.started)

    def close(self) -> None:
        self.bus.unsubscribe(self.subscription)
        engine = self.scenes()
        with (engine.lock if engine is not None else nullcontext()), self.lock:
            self.closed = True
            try:
                if _scene_id(engine):
                    engine.end('body_double_bridge_stopped')
            finally:
                self._end(self.store.clock.now().timestamp(), 'bridge stopped')

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                logger.debug('Body Double update unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.cfg.sample_seconds)


def bind(job: BodyDouble | None) -> None:
    global _job
    _job = job


def current() -> BodyDouble | None:
    return _job


def offer_for_task(minutes: int) -> None:
    from plugins.scenes.protocols import local_owner

    if (job := current()) is not None and local_owner():
        try:
            job.queue_offer(minutes, 'task start')
        except (OSError, sqlite3.Error) as error:
            logger.debug('Body Double offer unavailable (%s)', type(error).__name__)


def prepare(policy: MomentPolicy | None) -> BodyDouble | None:
    if policy is not None and policy.settings.sensors.body_double:
        try:
            return BodyDouble(policy)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Body Double startup unavailable (%s)', type(error).__name__)
    return None
