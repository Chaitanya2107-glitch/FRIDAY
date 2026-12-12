"""Offline, bounded event delivery with an independent worker per subscriber."""
from __future__ import annotations

import json
import logging
import queue
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from fnmatch import fnmatchcase
from typing import get_args

from core.alive_config import Sensors
from core.alive_events import (
    SCHEMAS,
    Activity,
    AppSwitched,
    EventName,
    Sensor,
    TaskCompleted,
)
from core.state_store import Clock, StateStore, SystemClock

logger = logging.getLogger(__name__)


def validate_topic(topic: str, *, pattern: bool = False) -> None:
    part = r"(?:[a-zA-Z0-9_-]+|\*)" if pattern else r"[a-zA-Z0-9_-]+"
    if not isinstance(topic, str) or len(topic) > 200 or not re.fullmatch(part + r"(?:\." + part + r")*", topic):
        raise ValueError('Use a dotted event topic; wildcard segments may be *.')


class Subscription:
    def __init__(self, pattern: str, callback: Callable[[dict], None], plugin_id: str, allow_remote=False):
        self.pattern, self.callback, self.plugin_id = pattern, callback, plugin_id
        self.allow_remote = allow_remote
        self.stopped = threading.Event()
        self.dropped = 0
        self.queue: queue.Queue = queue.Queue(maxsize=200)
        self.thread = threading.Thread(target=self._run, name=f'events:{plugin_id}', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                event = self.queue.get(timeout=.1)
            except queue.Empty:
                continue
            if self.stopped.is_set():
                break
            try:
                if self.dropped:
                    logger.warning('Slow event subscriber dropped queued events [plugin=%s]', self.plugin_id)
                    self.dropped = 0
                from services.remote.context import origin_scope
                with origin_scope(event['payload'].get('remote_origin') is True):
                    self.callback(deepcopy(event))
            except Exception:
                logger.exception('Event subscriber failed [plugin=%s]', self.plugin_id)

    def deliver(self, event: dict):
        if self.stopped.is_set():
            return
        try:
            self.queue.put_nowait(event)
        except queue.Full:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(event)
            except queue.Full:
                pass
            self.dropped += 1

    def close(self, timeout: float = .25):
        self.stopped.set()
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)


class EventBus:
    def __init__(self, *, clock: Clock | None = None):
        self._lock = threading.RLock()
        self._events: deque = deque(maxlen=200)
        self._subscriptions: set[Subscription] = set()
        self._sequence = 0
        self._clock = clock if clock is not None else SystemClock()
        self._foundation: tuple[StateStore, Sensors] | None = None

    def configure_foundation(self, store: StateStore, sensors: Sensors) -> None:
        store.migrate("""
            CREATE TABLE IF NOT EXISTS foundation_event_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL,
                payload TEXT NOT NULL, plugin_id TEXT NOT NULL, at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS foundation_event_topic ON foundation_event_log(topic, id);
            CREATE INDEX IF NOT EXISTS foundation_event_time ON foundation_event_log(topic, at);
        """)
        with self._lock:
            self._foundation = (store, sensors)

    def disable_foundation(self) -> None:
        with self._lock:
            self._foundation = None

    def sensor_enabled(self, sensor: Sensor, *, db=None) -> bool:
        sensor = Sensor(sensor)
        foundation = self._foundation
        if foundation is None:
            return False
        store, sensors = foundation
        return getattr(sensors, sensor.value) and store.get('sensors', sensor.value, True, db=db) is True

    def kill_sensor(self, sensor: Sensor, *, store: StateStore | None = None) -> None:
        sensor = Sensor(sensor)
        with self._lock:
            if store is None:
                if self._foundation is None:
                    raise RuntimeError('The durable event bus is unavailable.')
                store = self._foundation[0]
            store.set('sensors', sensor.value, False)

    @staticmethod
    def _decode(row) -> dict:
        return {**dict(row), 'payload': json.loads(row['payload'])}

    def replay(self, after_id: int = 0, *, limit: int | None = None) -> list[dict]:
        """Read durable events in commit order. The cursor is the live event's log_id."""
        if type(after_id) is not int or after_id < 0 or (limit is not None and (type(limit) is not int or limit < 1)):
            raise ValueError('Replay requires a nonnegative cursor and a positive limit.')
        foundation = self._foundation
        if foundation is None:
            return []
        with foundation[0].connection() as db:
            rows = db.execute('SELECT * FROM foundation_event_log WHERE id>? ORDER BY id LIMIT ?',
                              (after_id, -1 if limit is None else limit))
            return [self._decode(row) for row in rows]

    def latest_signal(self, topic: EventName, db: sqlite3.Connection, *, since: float, until: float,
                      metric: str | None = None) -> dict | None:
        _, sensor = SCHEMAS[topic]
        if sensor is None or not self.sensor_enabled(sensor, db=db):
            return None
        row = db.execute(
            "SELECT * FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ? "
            "AND (? IS NULL OR json_extract(payload, '$.metric')=?) ORDER BY id DESC LIMIT 1",
            (topic.value, since, until, metric, metric)).fetchone()
        return self._decode(row)['payload'] if row is not None else None

    def _project_legacy(self, topic: str, payload: dict, plugin_id: str):
        """Copy only canonical local metadata from existing feature producers."""
        if self._foundation is None or payload.get('remote_origin') is True:
            return
        try:
            if plugin_id == 'activity' and topic in {'activity.app_changed', 'activity.idle_started'}:
                category = payload.get('category') if topic == 'activity.app_changed' else None
                if not isinstance(category, str) or category not in get_args(Activity):
                    category = None
                self.publish(EventName.APP_SWITCHED, AppSwitched(category), plugin_id=plugin_id)
            elif plugin_id == 'friday' and topic == 'workspace.task_completed':
                self.publish(EventName.TASK_COMPLETED, TaskCompleted(), plugin_id=plugin_id)
        except (OSError, sqlite3.Error) as error:
            logger.warning('Local event projection unavailable (%s)', type(error).__name__)

    def publish(self, topic: str | EventName, payload, *, plugin_id: str = 'friday',
                before_commit: Callable[[sqlite3.Connection], None] | None = None) -> dict | None:
        """Deliver live events after committing typed metadata and any associated receipt."""
        validate_topic(topic)
        from services.remote.context import remote_origin
        typed = isinstance(topic, EventName)
        if typed:
            from services.automation.intent import remote_request

            schema, sensor = SCHEMAS[topic]
            if type(payload) is not schema:
                raise ValueError(f'{topic} requires a {schema.__name__} payload.')
            validate_topic(plugin_id)
            if remote_origin.get() or remote_request.get():
                return None
            payload = asdict(payload)
        elif topic in SCHEMAS or not isinstance(payload, dict) or before_commit is not None:
            raise ValueError('Use a typed payload for foundation topics and a dictionary for plugin topics.')
        elif remote_origin.get():
            payload = dict(payload, remote_origin=True)
        encoded = json.dumps(payload, allow_nan=False)
        with self._lock:
            log_id = None
            if typed:
                if self._foundation is None:
                    return None
                store, sensors = self._foundation
                if sensor is not None and not getattr(sensors, sensor.value):
                    return None
                stamp = store.clock.now().timestamp()
                with store.connection() as db:
                    if sensor is not None:
                        db.execute('BEGIN IMMEDIATE')
                        if not self.sensor_enabled(sensor, db=db):
                            return None
                    log_id = db.execute(
                        'INSERT INTO foundation_event_log(topic,payload,plugin_id,at) VALUES(?,?,?,?)',
                        (topic.value, encoded, plugin_id, stamp)).lastrowid
                    if before_commit is not None:
                        before_commit(db)
            else:
                stamp = self._clock.now().timestamp()
            self._sequence += 1
            event = {'id': self._sequence, 'topic': str(topic), 'payload': deepcopy(payload),
                     'plugin_id': plugin_id, 'at': stamp}
            if log_id is not None:
                event['log_id'] = log_id
            if topic == 'ui.card':
                from services.quiet_mode import suppresses
                if suppresses(payload.get('urgency', 'normal')):
                    event['suppressed'] = True
                    self._events.append(event)
                    return deepcopy(event)
            self._events.append(event)
            for subscription in self._subscriptions:
                if payload.get('remote_origin') is True and not subscription.allow_remote:
                    continue  # Remote actions cannot acquire authority through automatic subscribers.
                if fnmatchcase(topic, subscription.pattern):
                    subscription.deliver(event)
            if not typed:
                self._project_legacy(topic, payload, plugin_id)
            return deepcopy(event)

    def subscribe(self, pattern: str, callback: Callable[[dict], None], *, plugin_id: str = 'friday', allow_remote: bool = False) -> Subscription:
        validate_topic(pattern, pattern=True)
        if not callable(callback):
            raise ValueError('Subscriber must be callable.')
        if type(allow_remote) is not bool:
            raise ValueError('Remote event delivery requires an explicit Boolean.')
        with self._lock:
            subscription = Subscription(pattern, callback, plugin_id, allow_remote)
            self._subscriptions.add(subscription)
            return subscription

    def unsubscribe(self, subscription: Subscription):
        with self._lock:
            self._subscriptions.discard(subscription)
        subscription.close()

    def recent(self, pattern: str = '*') -> list[dict]:
        validate_topic(pattern, pattern=True)
        with self._lock:
            return deepcopy([event for event in self._events if fnmatchcase(event['topic'], pattern)])

    def prune(self, topic: EventName, before: float) -> None:
        """Expire a local typed event stream from replay and its live buffer."""
        with self._lock:
            if self._foundation is not None:
                with self._foundation[0].connection() as db:
                    db.execute('PRAGMA secure_delete=ON')
                    db.execute('DELETE FROM foundation_event_log WHERE topic=? AND at<?', (topic, before))
            self._events = deque((event for event in self._events if event['topic'] != topic or event['at'] >= before),
                                 maxlen=self._events.maxlen)

    def forget(self, plugin_id: str, *, between: tuple[float, float] | None = None):
        """Erase a plugin's debug history and events not yet delivered to subscribers."""
        def retained(event):
            if event['plugin_id'] != plugin_id:
                return True
            stamp = event['payload'].get('at')
            if type(stamp) not in {int, float}:
                stamp = event['at']
            return between is not None and not between[0] <= stamp < between[1]

        with self._lock:
            if self._foundation is not None:
                with self._foundation[0].connection() as db:
                    db.execute('PRAGMA secure_delete=ON')
                    bounds = '' if between is None else ' AND at>=? AND at<?'
                    db.execute('DELETE FROM foundation_event_log WHERE plugin_id=?' + bounds, (plugin_id, *(between or ())))
            self._events = deque(filter(retained, self._events), maxlen=self._events.maxlen)
            for subscription in self._subscriptions:
                with subscription.queue.mutex:
                    subscription.queue.queue = deque(filter(retained, subscription.queue.queue))

    def close(self):
        with self._lock:
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()


event_bus = EventBus()
publish = event_bus.publish
subscribe = event_bus.subscribe
