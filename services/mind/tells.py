"""Learn local behavioral signatures from complete numeric input windows."""
from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import datetime
from enum import IntEnum
from math import isfinite
from numbers import Real
from threading import RLock

import numpy as np

from core.alive_config import AliveSettings, load_settings
from core.alive_events import EventName, OwnerTell, Sensor, TELL_DIMENSIONS, TELL_FEATURES, TELL_LABELS
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind import tell_math
from services.mind.cognition import cognition

DAY_SECONDS = 86400
ZERO_VECTOR = (0.,) * TELL_DIMENSIONS
CONFIRMATION = re.compile(
    r"(?:(?:yeah|yes)[, ]+)?(?:(?:i am|i'm|i was|i felt|i feel) )?"
    r"(flow|in (?:the )?flow|stuck|tired|frustrated|annoyed|bored|distracted)[.!]*",
)


class Decision(IntEnum):
    WARMING = 1
    UNTRAINED = 2
    UNCERTAIN = 3
    MATCHED = 4
    INACTIVE = 5
    PRIVATE = 6
    PAUSED = 7


REASONS = {
    Decision.WARMING: 'This hour of the week is still building its baseline.',
    Decision.UNTRAINED: 'The input window is usable for training. There is no matching model yet.',
    Decision.UNCERTAIN: 'The closest signature was too distant or too close to a second match.',
    Decision.INACTIVE: 'The input window had too little activity.',
    Decision.PRIVATE: 'Collection paused because the foreground window could not be approved.',
    Decision.PAUSED: 'Collection paused when Island stopped showing its indicator or the sensor shut down.',
}


def _columns(prefix: str) -> tuple[str, ...]:
    return tuple(f'{prefix}_{name}' for name in TELL_FEATURES)


RAW, Z, MEAN, VAR, CENTER = map(_columns, ('x', 'z', 'm', 'v', 'c'))
_live: Tells | None = None


def _schema(store: StateStore) -> None:
    def reals(columns):
        return ', '.join(f'{column} REAL NOT NULL' for column in columns)

    store.migrate(f"""
        CREATE TABLE IF NOT EXISTS tell_baselines (
            slot INTEGER PRIMARY KEY, at REAL NOT NULL, samples INTEGER NOT NULL, {reals(MEAN + VAR)}
        );
        CREATE TABLE IF NOT EXISTS tell_windows (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, slot INTEGER NOT NULL,
            decision INTEGER NOT NULL, baseline_seen INTEGER NOT NULL, closest INTEGER NOT NULL,
            confidence REAL NOT NULL, distance REAL NOT NULL, runner_up REAL NOT NULL,
            {reals(RAW + Z)}
        );
        CREATE INDEX IF NOT EXISTS tell_window_time ON tell_windows(at);
        CREATE TABLE IF NOT EXISTS tell_clusters (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, active INTEGER NOT NULL,
            members INTEGER NOT NULL, radius REAL NOT NULL, example INTEGER NOT NULL, {reals(CENTER)}
        );
        CREATE TABLE IF NOT EXISTS tell_confirmations (
            id INTEGER PRIMARY KEY, at REAL NOT NULL, window INTEGER NOT NULL,
            cluster INTEGER NOT NULL, label INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS tell_labels_by_cluster ON tell_confirmations(cluster, at, id);
        CREATE TABLE IF NOT EXISTS tell_fits (
            id INTEGER PRIMARY KEY, at REAL NOT NULL, day INTEGER NOT NULL, nightly INTEGER NOT NULL,
            windows INTEGER NOT NULL, active INTEGER NOT NULL, loss REAL NOT NULL, algorithm INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tell_pauses (at REAL NOT NULL, decision INTEGER NOT NULL);
    """)


def has_data(store: StateStore) -> bool:
    with store.connection() as db:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tell_windows'").fetchone() is not None


def _vector(row, columns) -> tuple[float, ...]:
    return tuple(row[column] for column in columns)


def _marks(count: int) -> str:
    return ','.join('?' for _ in range(count))


def _label(db, cluster: int, since: float) -> int:
    row = db.execute('SELECT label FROM tell_confirmations WHERE cluster=? AND at>=? ORDER BY at DESC,id DESC LIMIT 1',
                     (cluster, since)).fetchone()
    return row[0] if row is not None else 0


def _name(ident: int, label: int) -> str:
    return TELL_LABELS[label - 1] if label else f'tell_{ident}'


class Tells:
    def __init__(self, store: StateStore, bus: EventBus, settings: AliveSettings):
        self.store, self.bus, self.settings = store, bus, settings
        self.config = settings.tells
        self.lock = RLock()
        self.checked_date = self.fit_day = None
        _schema(store)

    def _cutoff(self, stamp: float) -> float:
        return stamp - self.config.retention_days * DAY_SECONDS

    def _label_cutoff(self, stamp: float) -> float:
        return stamp - self.settings.owner.tell_ttl_seconds

    def _publish(self, observation: OwnerTell) -> OwnerTell | None:
        event = self.bus.publish(EventName.OWNER_TELL, observation, plugin_id='tells')
        return observation if event is not None else None

    def record(self, features: tuple[float, ...]) -> OwnerTell | None:
        if (len(features) != TELL_DIMENSIONS
                or any(not isinstance(value, Real) or isinstance(value, bool) or not isfinite(value) or value < 0
                       for value in features)):
            raise ValueError('Tells requires a finite numeric aggregate window.')
        sample = np.asarray(features, dtype=np.float64)
        now = self.store.clock.now()
        stamp, slot = now.timestamp(), now.weekday() * 24 + now.hour
        with self.lock:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if not self.bus.sensor_enabled(Sensor.TELLS, db=db):
                    return None
                baseline = db.execute('SELECT * FROM tell_baselines WHERE slot=? AND at BETWEEN ? AND ?',
                                      (slot, self._cutoff(stamp), stamp)).fetchone()
                seen, mean, variance = 0, sample, np.zeros(TELL_DIMENSIONS)
                if baseline is not None:
                    seen = baseline['samples']
                    mean, variance = (np.asarray(_vector(baseline, columns)) for columns in (MEAN, VAR))
                warm = seen >= self.config.baseline_min_windows
                z = tell_math.standardize(sample, mean, variance, self.config) if warm else np.zeros(TELL_DIMENSIONS)
                decision, closest, score, distance, runner_up = self._classify(db, z, stamp) if warm else (
                    Decision.WARMING, 0, 0., 0., 0.)
                if seen:
                    mean, variance = tell_math.ew_update(sample, mean, variance, self.config.baseline_alpha)
                self._baseline(db, slot, stamp, seen + 1, mean, variance)
                data = (stamp, slot, int(decision), seen, closest, score, distance, runner_up,
                        *map(float, sample), *map(float, z))
                db.execute(f"INSERT INTO tell_windows(at,slot,decision,baseline_seen,closest,confidence,distance,runner_up,"
                           f"{','.join(RAW + Z)}) VALUES({_marks(len(data))})", data)
                ident = closest if decision == Decision.MATCHED else 0
                label = _label(db, ident, self._cutoff(stamp)) if ident else 0
            return self._publish(OwnerTell(ident, score if ident else 0., tuple(map(float, z)), label))

    @staticmethod
    def _baseline(db, slot, stamp, count, mean, variance):
        values = (slot, stamp, count, *map(float, mean), *map(float, variance))
        db.execute(f'INSERT OR REPLACE INTO tell_baselines VALUES({_marks(len(values))})', values)

    def _classify(self, db, z, stamp):
        rows = db.execute('SELECT * FROM tell_clusters WHERE active=1 AND at BETWEEN ? AND ? ORDER BY id',
                          (self._cutoff(stamp), stamp)).fetchall()
        if not rows:
            return Decision.UNTRAINED, 0, 0., 0., 0.
        distances = tell_math.rms_distances(z[None, :], np.asarray([_vector(row, CENTER) for row in rows]))[0]
        rank = np.argsort(distances, kind='stable')
        closest = rows[rank[0]]
        distance = float(distances[rank[0]])
        runner_up = float(distances[rank[1]]) if len(rank) > 1 else None
        score = tell_math.confidence(distance, runner_up, closest['radius'], self.config)
        decision = Decision.MATCHED if score >= self.config.min_confidence else Decision.UNCERTAIN
        return decision, closest['id'], score, distance, runner_up if runner_up is not None else -1.

    def clear(self, decision: Decision) -> None:
        with self.lock:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if not self.bus.sensor_enabled(Sensor.TELLS, db=db):
                    return
                db.execute('INSERT INTO tell_pauses VALUES(?,?)', (self.store.clock.now().timestamp(), int(decision)))
            self._publish(OwnerTell(0, 0., ZERO_VECTOR))

    def confirm(self, label: int) -> int:
        if type(label) is not int or not 1 <= label <= len(TELL_LABELS):
            raise ValueError('Unknown tell label code.')
        now = self.store.clock.now().timestamp()
        with self.lock:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if not self.bus.sensor_enabled(Sensor.TELLS, db=db):
                    return 0
                newest = db.execute('SELECT * FROM tell_windows ORDER BY id DESC LIMIT 1').fetchone()
                paused = db.execute('SELECT MAX(at) FROM tell_pauses').fetchone()[0]
                ident = window = 0
                if (newest is not None and newest['decision'] == Decision.MATCHED
                        and self._label_cutoff(now) <= newest['at'] <= now
                        and (paused is None or paused < newest['at'])
                        and db.execute('SELECT 1 FROM tell_clusters WHERE id=? AND active=1',
                                       (newest['closest'],)).fetchone()):
                    ident, window = newest['closest'], newest['id']
                db.execute('INSERT INTO tell_confirmations(at,window,cluster,label) VALUES(?,?,?,?)',
                           (now, window, ident, label))
            if ident:
                self._publish(OwnerTell(ident, newest['confidence'], _vector(newest, Z), label))
            return ident

    def fit(self, *, nightly: bool = False) -> int | None:
        now = self.store.clock.now()
        stamp, day = now.timestamp(), now.date().toordinal()
        if not self.bus.sensor_enabled(Sensor.TELLS):
            return None
        with self.store.connection() as db:
            version = db.execute('SELECT COALESCE(MAX(id),0) FROM tell_fits').fetchone()[0]
            if nightly and db.execute('SELECT 1 FROM tell_fits WHERE day=? AND nightly=1', (day,)).fetchone():
                return None
            rows = db.execute('SELECT * FROM tell_windows WHERE at BETWEEN ? AND ? AND decision!=? '
                              'ORDER BY id DESC LIMIT ?', (self._cutoff(stamp), stamp, Decision.WARMING,
                                                          self.config.fit_max_windows)).fetchall()[::-1]
        shapes, loss, algorithm = [], 0., 0
        if len(rows) >= self.config.fit_min_windows:
            shapes, loss, algorithm = tell_math.fit_shapes(np.asarray([_vector(row, Z) for row in rows]), self.config)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if (not self.bus.sensor_enabled(Sensor.TELLS, db=db)
                    or db.execute('SELECT COALESCE(MAX(id),0) FROM tell_fits').fetchone()[0] != version):
                return None
            if shapes:
                self._replace_clusters(db, shapes, rows, stamp)
            db.execute('INSERT INTO tell_fits(at,day,nightly,windows,active,loss,algorithm) VALUES(?,?,?,?,?,?,?)',
                       (stamp, day, int(nightly), len(rows), len(shapes), loss, algorithm))
        return len(shapes)

    def _replace_clusters(self, db, shapes, windows, stamp):
        old = db.execute('SELECT * FROM tell_clusters WHERE at BETWEEN ? AND ? ORDER BY id',
                         (self._cutoff(stamp), stamp)).fetchall()
        matches, used = {}, set()
        if old:
            distances = tell_math.rms_distances(np.asarray([shape.center for shape in shapes]),
                                               np.asarray([_vector(row, CENTER) for row in old]))
            for distance, index, ident in sorted((distances[i, j], i, row['id'])
                                                 for i in range(len(shapes)) for j, row in enumerate(old)):
                if distance > self.config.identity_radius:
                    break
                if index not in matches and ident not in used:
                    matches[index] = ident
                    used.add(ident)
        db.execute('UPDATE tell_clusters SET active=0 WHERE active=1')
        for index, shape in enumerate(shapes):
            data = (stamp, 1, shape.members, shape.radius, windows[shape.example]['id'], *map(float, shape.center))
            db.execute(f"INSERT OR REPLACE INTO tell_clusters(id,at,active,members,radius,example,{','.join(CENTER)}) "
                       f"VALUES({_marks(len(data) + 1)})", (matches.get(index), *data))

    def maintain(self) -> None:
        now = self.store.clock.now()
        today = now.date()
        if self.checked_date != today:
            self.prune(now)
            self.checked_date = today
        if now.hour >= self.config.nightly_hour and self.fit_day != today and self.bus.sensor_enabled(Sensor.TELLS):
            self.fit(nightly=True)
            self.fit_day = today

    def prune(self, now: datetime) -> None:
        cutoff = self._cutoff(now.timestamp())
        with self.store.connection() as db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('BEGIN IMMEDIATE')
            expired = db.execute('SELECT DISTINCT slot FROM tell_windows WHERE at<?', (cutoff,)).fetchall()
            for table in ('tell_windows', 'tell_clusters', 'tell_confirmations', 'tell_fits', 'tell_pauses'):
                db.execute(f'DELETE FROM {table} WHERE at<?', (cutoff,))
            for (slot,) in expired:
                self._rebuild_baseline(db, slot)
        self.bus.prune(EventName.OWNER_TELL, cutoff)

    def _rebuild_baseline(self, db, slot):
        db.execute('DELETE FROM tell_baselines WHERE slot=?', (slot,))
        count, stamp, mean, variance = 0, 0., np.zeros(TELL_DIMENSIONS), np.zeros(TELL_DIMENSIONS)
        for row in db.execute('SELECT * FROM tell_windows WHERE slot=? ORDER BY id', (slot,)):
            sample, stamp = np.asarray(_vector(row, RAW)), row['at']
            if count:
                mean, variance = tell_math.ew_update(sample, mean, variance, self.config.baseline_alpha)
            else:
                mean = sample
            count += 1
        if count:
            self._baseline(db, slot, stamp, count, mean, variance)

    def describe(self) -> str:
        cutoff = self._cutoff(self.store.clock.now().timestamp())
        with self.store.connection() as db:
            rows = db.execute('SELECT * FROM tell_clusters WHERE active=1 AND at>=? ORDER BY id', (cutoff,))
            lines = []
            for row in rows:
                ident = row['id']
                label = _label(db, ident, cutoff)
                name = f'tell_{ident}' + (f' ({_name(ident, label)})' if label else '')
                style = tell_math.describe(_vector(row, CENTER), self.config)
                example = db.execute('SELECT * FROM tell_windows WHERE id=? AND at>=?',
                                     (row['example'], cutoff)).fetchone()
                sample = f" A typical window showed {tell_math.describe(_vector(example, Z), self.config)}." if example else ''
                lines.append(f"{name} — {row['members']} training windows. {style}.{sample}")
        return '\n'.join(lines) or 'No tells trained yet.'

    def why(self) -> str:
        cutoff = self._cutoff(self.store.clock.now().timestamp())
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM tell_windows WHERE at>=? ORDER BY id DESC LIMIT 1', (cutoff,)).fetchone()
            pause = db.execute('SELECT * FROM tell_pauses WHERE at>=? ORDER BY at DESC LIMIT 1', (cutoff,)).fetchone()
            if pause is not None and (row is None or pause['at'] >= row['at']):
                return REASONS[pause['decision']]
            if row is None:
                return 'No input window has been evaluated.'
            decision, ident = row['decision'], row['closest']
            style = tell_math.describe(_vector(row, Z), self.config)
            if decision == Decision.MATCHED:
                return (f"Matched {_name(ident, _label(db, ident, cutoff))} at {row['confidence']:.0%} confidence. "
                        f"The input showed {style} compared with {row['baseline_seen']} prior windows in this time bucket.")
            reason = REASONS[decision]
            if decision == Decision.WARMING:
                reason += f" It has {row['baseline_seen'] + 1} of {self.config.baseline_min_windows} warm-up windows."
            if decision == Decision.UNCERTAIN:
                reason += f" Closest was tell_{ident} at {row['confidence']:.0%}. The input showed {style}."
            return reason


def bind(model: Tells | None) -> None:
    global _live
    _live = model


def steady_typing(start: float, end: float, keys_per_minute: float) -> list[tuple[float, float]]:
    """Project complete high-rate, no-app-switch windows while Tells is authorized."""
    model = _live
    if model is None or not model.bus.sensor_enabled(Sensor.TELLS):
        return []
    seconds = model.config.window_seconds
    with model.store.connection() as db:
        rows = db.execute('SELECT at FROM tell_windows WHERE at BETWEEN ? AND ? AND x_app_switch_count=0 '
                          'AND x_typing_speed>=? ORDER BY at',
                          (max(start + seconds, model._cutoff(model.store.clock.now().timestamp())),
                           end, keys_per_minute)).fetchall()
    windows: list[tuple[float, float]] = []
    for (at,) in rows:
        # Records are stamped at completion. Keep counted evidence disjoint.
        left = max(at - seconds, windows[-1][1]) if windows else at - seconds
        if left < at:
            windows.append((left, at))
    return windows


async def chat_confirmation(text: str) -> str | None:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin
    from services.screen_watch.commands import local_request

    model = _live
    if model is None or remote_request.get() or remote_origin.get() or conversation_only.get() or not local_request.get():
        return None
    match = CONFIRMATION.fullmatch(' '.join(text.casefold().replace('’', "'").split()))
    if not match:
        return None
    word = {'annoyed': 'frustrated', 'in flow': 'flow', 'in the flow': 'flow'}.get(match[1], match[1])
    try:
        if not await asyncio.to_thread(model.bus.sensor_enabled, Sensor.TELLS):
            return None
        ident = await asyncio.to_thread(model.confirm, TELL_LABELS.index(word) + 1)
    except (OSError, sqlite3.Error):
        return 'Tells could not save that label.'
    return f'Marked tell_{ident} as {word}.' if ident else 'No recent tell was ready to label.'


def cli(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {'list', 'train', 'why', 'on', 'off'}:
        print('Usage: friday tells list | train | why | on | off')
        return 2
    command = argv[0]
    if command == 'off':
        EventBus().kill_sensor(Sensor.TELLS, store=StateStore(cognition.path))
        print('Tells collection is off.')
        return 0
    if command == 'on':
        if not load_settings().sensors.tells:
            print('Enable sensors.tells in your local alive configuration first.')
            return 1
        StateStore(cognition.path).set('sensors', Sensor.TELLS.value, True)
        print('Tells can collect when the updated Island indicator is visible.')
        return 0
    if not cognition.path.is_file() or not has_data(store := StateStore(cognition.path)):
        print('No tells recorded yet.')
        return int(command == 'train')
    settings, bus = load_settings(), EventBus()
    bus.configure_foundation(store, settings.foundation_sensors)
    model = Tells(store, bus, settings)
    if command == 'train':
        count = model.fit()
        if count is None:
            print('Tells is off or another training run finished first.')
            return 1
        print(f'Trained {count} tells.' if count else 'More varied input windows are needed before training.')
    else:
        print(model.describe() if command == 'list' else model.why())
    return 0
