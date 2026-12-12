"""The Windows Tells sensor. Raw input stays on the native side of a numeric window."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass
from math import hypot, log2
from threading import Lock

from core.alive_config import TellSettings
from core.alive_events import Sensor
from services.mind.tells import Decision, Tells

logger = logging.getLogger(__name__)
WINDOWS = os.name == 'nt'


@dataclass
class RunningStats:
    count: int = 0
    mean: float = 0.
    m2: float = 0.
    maximum: float = 0.

    def add(self, value: float) -> None:
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (value - self.mean)
        self.maximum = max(self.maximum, value)


class InputWindow:
    """Update totals in place. Only the previous event in each stream is needed."""

    def __init__(self, start: float, config: TellSettings):
        self.start, self.config = start, config
        self.end = start + config.window_seconds
        self.keys = self.corrections = self.clicks = self.moves = self.wheels = self.burst = 0
        self.last_key = self.point = self.direction = None
        self.intervals, self.bursts, self.pauses = RunningStats(), RunningStats(), RunningStats()
        self.speed, self.jitter, self.dwell = RunningStats(), RunningStats(), RunningStats()
        self.notches = 0.
        self.focus_since = start
        self.hwnd = self.app = None
        self.destinations: Counter[int] = Counter()

    def break_streams(self) -> None:
        if self.burst:
            self.bursts.add(self.burst)
            self.burst = 0
        self.last_key = self.point = self.direction = None

    def key(self, stamp: float, correction: bool) -> None:
        self.keys += 1
        self.corrections += int(correction)
        if self.last_key is not None:
            gap = stamp - self.last_key
            if gap >= 0:
                self.intervals.add(gap)
            if gap < 0 or gap >= self.config.burst_gap_seconds:
                if gap >= self.config.burst_gap_seconds:
                    self.pauses.add(gap)
                self.bursts.add(self.burst)
                self.burst = 0
        self.burst += 1
        self.last_key = stamp

    def move(self, stamp: float, x: int, y: int) -> None:
        if self.point is not None:
            previous, px, py = self.point
            gap = stamp - previous
            if 0 <= gap < self.config.mouse_sample_seconds:
                return
            dx, dy = x - px, y - py
            distance = hypot(dx, dy)
            if 0 < gap < self.config.mouse_gap_seconds and distance:
                self.speed.add(distance / gap)
                direction = dx / distance, dy / distance
                if self.direction is not None:
                    dot = direction[0] * self.direction[0] + direction[1] * self.direction[1]
                    self.jitter.add(1 - min(1., max(-1., dot)))
                self.direction = direction
            else:
                self.direction = None
        self.moves += 1
        self.point = stamp, x, y

    def foreground(self, stamp: float, hwnd: int, app: int) -> None:
        if self.hwnd != hwnd:
            if self.hwnd is not None:
                self.dwell.add(max(0., stamp - self.focus_since))
            self.focus_since = stamp
        if self.app is not None and self.app != app:
            self.destinations[app] += 1
        self.hwnd, self.app = hwnd, app

    def finish(self) -> tuple[float, ...] | None:
        if self.keys + self.clicks + self.wheels + self.moves < self.config.min_inputs:
            return None
        self.break_streams()
        if self.hwnd is not None:
            self.dwell.add(max(0., self.end - self.focus_since))
        # Shannon entropy of destination apps uses ephemeral counters only.
        switches = self.destinations.total()
        entropy = -sum(count / switches * log2(count / switches) for count in self.destinations.values())
        per_minute = 60 / self.config.window_seconds
        return (
            self.intervals.mean, max(0., self.intervals.m2 / max(1, self.intervals.count)), self.bursts.mean,
            self.corrections / max(1, self.keys), self.keys * per_minute, self.pauses.mean, self.pauses.maximum,
            self.speed.mean, self.jitter.mean, self.clicks * per_minute, float(switches), entropy,
            self.dwell.mean, self.notches * per_minute,
        )


@dataclass(frozen=True)
class Foreground:
    hwnd: int
    pid: int
    title_tag: int
    app_tag: int


def _foreground() -> Foreground | None:
    from services.activity_plugin import approved_foreground

    window = approved_foreground()
    if window is None:
        return None
    scope, app, title = window['scope'], window['app'], window['title']
    candidate = Foreground(scope['hwnd'], scope['pid'], hash(title), hash(app))
    return candidate if _same_window(candidate) else None


def _same_window(approved: Foreground) -> bool:
    import win32gui
    import win32process

    try:
        hwnd = win32gui.GetForegroundWindow()
        return (hwnd == approved.hwnd and win32process.GetWindowThreadProcessId(hwnd)[1] == approved.pid
                and hash(win32gui.GetWindowText(hwnd)) == approved.title_tag
                and win32gui.GetForegroundWindow() == hwnd)
    except Exception:
        return False


def _make_hooks(observer):
    from interfaces.body.sensors import InputCounter

    return InputCounter(observer)


class TellSensor:
    def __init__(self, model: Tells):
        self.model, self.config = model, model.config
        self.lock, self.lifecycle = Lock(), Lock()
        self.badges: dict[object, float] = {}
        self.badge_until = float('-inf')
        self.approved: Foreground | None = None
        self.approved_until = float('-inf')
        self.window: InputWindow | None = None
        self.hooks = None
        self.closed = False
        self.pause = Decision.PAUSED

    def heartbeat(self, owner: object, visible: bool) -> None:
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            if visible:
                self.badges[owner] = stamp + self.config.badge_lease_seconds
            else:
                self.badges.pop(owner, None)
            self.badge_until = max(self.badges.values(), default=float('-inf'))
            if not self.badges:
                self.approved = self.window = None

    def status(self) -> dict[str, bool]:
        try:
            enabled = WINDOWS and self.model.bus.sensor_enabled(Sensor.TELLS)
        except (OSError, sqlite3.Error):
            with self.lock:
                self.badges.clear()
                self.badge_until = float('-inf')
                self.approved = self.window = None
            enabled = False
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            return {
                'tells_enabled': enabled,
                'tells_active': bool(enabled and self.hooks is not None and self.hooks.running
                                     and self.approved is not None and stamp < min(self.badge_until, self.approved_until)),
            }

    def _allowed(self, stamp: float) -> InputWindow | None:
        window, approved = self.window, self.approved
        if (window is None or approved is None or not window.start <= stamp < window.end
                or stamp >= min(self.badge_until, self.approved_until)):
            return None
        if not _same_window(approved):
            window.break_streams()
            return None
        return window

    def key(self, correction: bool) -> None:
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            if window := self._allowed(stamp):
                window.key(stamp, correction)

    def move(self, x: int, y: int) -> None:
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            if self.window is not None and self.window.point is not None:
                gap = stamp - self.window.point[0]
                if 0 <= gap < self.config.mouse_sample_seconds:
                    return
            if window := self._allowed(stamp):
                window.move(stamp, x, y)

    def click(self) -> None:
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            if window := self._allowed(stamp):
                window.clicks += 1

    def scroll(self, notches: float) -> None:
        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            if window := self._allowed(stamp):
                window.wheels += 1
                window.notches += notches

    def tick(self) -> None:
        with self.lifecycle:
            if self.closed:
                return
            try:
                self._tick()
            except Exception as error:
                self._stop_hooks()
                try:
                    self._clear(Decision.PAUSED)
                except (OSError, sqlite3.Error):
                    pass  # Owner State expires the last signal even if the database is unavailable.
                logger.warning('Tells collection paused (%s)', type(error).__name__)

    def _tick(self) -> None:
        from services.desktop_visibility import suppressed
        from services.friday_island_server.events import live_connected

        stamp = self.model.store.clock.now().timestamp()
        with self.lock:
            self.badges = {owner: expiry for owner, expiry in self.badges.items() if expiry > stamp}
            self.badge_until = max(self.badges.values(), default=float('-inf'))
            has_badge = bool(self.badges)
        if (not WINDOWS or not has_badge or not self.model.bus.sensor_enabled(Sensor.TELLS)
                or not live_connected() or suppressed()):
            self._stop_hooks()
            self._clear(Decision.PAUSED)
            return

        approved = _foreground()
        if approved is None:
            self._clear(Decision.PRIVATE)
            return
        if self.hooks is None:
            self.hooks = _make_hooks(self)
            self.hooks.start()
        if not self.hooks.running:
            self._clear(Decision.PAUSED)
            return

        completed = None
        with self.lock:
            # A hidden-window heartbeat can arrive while the foreground check is in flight.
            stamp = self.model.store.clock.now().timestamp()
            if stamp >= self.badge_until:
                return
            if self.window is not None and self.window.end <= stamp:
                if stamp < self.window.end + self.config.foreground_lease_seconds and self.window.end <= self.approved_until:
                    completed = self.window
                self.window = None
            if self.window is None or stamp < self.window.start or stamp > self.approved_until:
                self.window = InputWindow(stamp, self.config)
            elif self.approved != approved:
                self.window.break_streams()
            self.approved = approved
            self.approved_until = stamp + self.config.foreground_lease_seconds
            self.window.foreground(stamp, approved.hwnd, approved.app_tag)
            self.pause = None
        if completed is not None:
            features = completed.finish()
            if features is None:
                self.model.clear(Decision.INACTIVE)
            else:
                self.model.record(features)

    def _clear(self, reason: Decision) -> None:
        with self.lock:
            self.approved = self.window = None
        if self.pause != reason:
            self.model.clear(reason)
            self.pause = reason

    def _stop_hooks(self) -> None:
        with self.lock:
            self.approved = self.window = None
            hooks, self.hooks = self.hooks, None
        if hooks is not None:
            hooks.stop(self.config.hook_stop_seconds)

    def close(self) -> None:
        with self.lifecycle:
            self.closed = True
            self._stop_hooks()
            self._clear(Decision.PAUSED)

    async def run(self) -> None:
        maintenance = None
        checked = None
        try:
            while True:
                now = self.model.store.clock.now()
                phase = now.date(), now.hour >= self.config.nightly_hour
                if phase != checked and (maintenance is None or maintenance.done()):
                    checked = phase
                    maintenance = asyncio.create_task(asyncio.to_thread(self._maintain))
                await asyncio.to_thread(self.tick)
                await asyncio.sleep(self.config.foreground_poll_seconds)
        finally:
            try:
                await asyncio.to_thread(self.close)
            finally:
                if maintenance is not None:
                    await asyncio.gather(maintenance, return_exceptions=True)

    def _maintain(self) -> None:
        try:
            self.model.maintain()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            logger.warning('Tells maintenance unavailable (%s)', type(error).__name__)
