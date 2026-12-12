"""Durable, numeric forecast, attribution, and calibration receipts."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from hashlib import blake2b
from secrets import token_bytes
from typing import get_args

from core.alive_config import OddsSettings, OddsType, OddsUnit
from core.alive_events import EventName, OddsForecasted, OddsOutcomes, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.odds_inputs import Work
from services.mind.odds_model import HOUR, MINUTE

TYPES = get_args(OddsType)
UNITS = get_args(OddsUnit)
UNKNOWN = -1


class OddsLedger:
    def __init__(self, store: StateStore, bus: EventBus, cfg: OddsSettings):
        self.store, self.bus, self.cfg = store, bus, cfg
        store.migrate("""
            CREATE TABLE IF NOT EXISTS odds_key (id INTEGER PRIMARY KEY, salt BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS odds_focus (
                task INTEGER NOT NULL, spec INTEGER NOT NULL, seconds REAL NOT NULL, last REAL NOT NULL,
                PRIMARY KEY(task,spec)
            );
            CREATE TABLE IF NOT EXISTS odds_velocity (
                task INTEGER PRIMARY KEY, spec INTEGER NOT NULL, kind INTEGER NOT NULL, unit INTEGER NOT NULL,
                actual REAL NOT NULL, rate REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS odds_forecasts (
                id INTEGER PRIMARY KEY, task INTEGER NOT NULL, at REAL NOT NULL, due REAL NOT NULL,
                probability REAL NOT NULL, automatic INTEGER NOT NULL, receipt TEXT NOT NULL,
                outcome INTEGER, actual REAL, decision INTEGER
            );
            CREATE INDEX IF NOT EXISTS odds_forecast_target ON odds_forecasts(task,due,id);
            CREATE INDEX IF NOT EXISTS odds_forecast_time ON odds_forecasts(at);
            CREATE TABLE IF NOT EXISTS odds_watch (
                task INTEGER NOT NULL, due REAL NOT NULL, at REAL NOT NULL, flags INTEGER NOT NULL,
                pending INTEGER NOT NULL, decision INTEGER NOT NULL, PRIMARY KEY(task,due)
            );
        """)
        with store.connection() as db:
            db.execute('INSERT OR IGNORE INTO odds_key VALUES(1,?)', (token_bytes(16),))
            self.salt = db.execute('SELECT salt FROM odds_key WHERE id=1').fetchone()[0]

    def enabled(self, db=None) -> bool:
        return self.bus.sensor_enabled(Sensor.ODDS, db=db)

    def focus_on(self, db=None) -> bool:
        return self.enabled(db) and self.bus.sensor_enabled(Sensor.ACTIVITY, db=db)

    def _tag(self, value: str) -> int:
        raw = blake2b(value.encode(), key=self.salt, digest_size=8).digest()
        return max(1, int.from_bytes(raw, 'big') >> 1)

    def keys(self, task: Work) -> tuple[int, int]:
        spec = json.dumps([task.kind, task.unit, task.size, task.target], separators=(',', ':'))
        return self._tag(task.id), self._tag(spec)

    def add_focus(self, task: Work, start: float, end: float) -> None:
        key, spec = self.keys(task)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.focus_on(db):
                db.execute("""
                    INSERT INTO odds_focus VALUES(?,?,?,?)
                    ON CONFLICT(task,spec) DO UPDATE
                    SET seconds=seconds+max(0,excluded.last-max(?,last)),last=max(last,excluded.last)
                """, (key, spec, end - start, end, start))

    def training(self, task: Work) -> tuple[float, list[float]]:
        with self.store.connection() as db:
            if not self.focus_on(db):
                return 0., []
            row = db.execute('SELECT seconds FROM odds_focus WHERE task=? AND spec=?', self.keys(task)).fetchone()
            rates = db.execute('SELECT rate FROM odds_velocity WHERE kind=? AND unit=? ORDER BY task',
                               (TYPES.index(task.kind), UNITS.index(task.unit))).fetchall()
        return row[0] if row else 0., [r[0] for r in rates]

    def log(self, task: Work, at: datetime, probability: float, receipt: dict, *, automatic=False) -> bool:
        key, _ = self.keys(task)
        blob = json.dumps(receipt, allow_nan=False, separators=(',', ':'))
        return self.bus.publish(
            EventName.ODDS_FORECAST, OddsForecasted(key, probability, automatic), plugin_id='odds',
            before_commit=lambda db: db.execute(
                'INSERT INTO odds_forecasts(task,at,due,probability,automatic,receipt) VALUES(?,?,?,?,?,?)',
                (key, at.timestamp(), task.due.timestamp(), probability, int(automatic), blob),
            ),
        ) is not None

    def reconcile(self, items: list[Work], now: datetime) -> None:
        live = {self.keys(task)[0]: task for task in items}
        stamp = now.timestamp()
        cutoff = (now - timedelta(days=self.cfg.retention_days)).timestamp()
        resolved = hits = 0
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db):
                return
            for table, field in (('odds_forecasts', 'at'), ('odds_watch', 'at'), ('odds_velocity', 'actual'),
                                 ('odds_focus', 'last')):
                db.execute(f'DELETE FROM {table} WHERE {field}<?', (cutoff,))
            db.execute('DELETE FROM foundation_event_log WHERE topic IN (?,?) AND at<?',
                       (EventName.ODDS_FORECAST, EventName.ODDS_OUTCOMES, cutoff))
            for key, due in db.execute('SELECT DISTINCT task,due FROM odds_forecasts WHERE outcome IS NULL').fetchall():
                item = live.get(key)
                if item is None or item.due.timestamp() != due or item.done and item.actual is None:
                    reason = 1 if item is None else 2 if item.due.timestamp() != due else 3
                    db.execute('UPDATE odds_forecasts SET outcome=?,decision=? WHERE task=? AND due=? AND outcome IS NULL',
                               (UNKNOWN, reason, key, due))
                elif item.actual is not None and item.actual <= stamp:
                    hit = int(item.actual <= due)
                    # A record already completed by issuance cannot validate a prediction.
                    results = db.execute("""
                        UPDATE odds_forecasts SET outcome=CASE WHEN at<? AND at<due THEN ? ELSE -1 END,actual=?,
                        decision=CASE WHEN at<? AND at<due THEN 0 ELSE 4 END
                        WHERE task=? AND due=? AND outcome IS NULL
                        RETURNING outcome
                    """, (item.actual, hit, item.actual, item.actual, key, due)).fetchall()
                    count = sum(r[0] in (0, 1) for r in results)
                    resolved += count
                    hits += count * hit
            if self.focus_on(db):
                for key, item in live.items():
                    if (item.actual is None or not cutoff <= item.actual <= stamp or item.target is None or item.estimated):
                        continue
                    _, spec = self.keys(item)
                    row = db.execute('SELECT seconds,last FROM odds_focus WHERE task=? AND spec=?', (key, spec)).fetchone()
                    if row and row['last'] <= item.actual and row['seconds'] >= self.cfg.min_training_minutes * MINUTE:
                        db.execute("""
                            INSERT INTO odds_velocity VALUES(?,?,?,?,?,?)
                            ON CONFLICT(task) DO UPDATE SET spec=excluded.spec,kind=excluded.kind,unit=excluded.unit,
                                actual=excluded.actual,rate=excluded.rate WHERE excluded.actual>actual
                        """, (key, spec, TYPES.index(item.kind), UNITS.index(item.unit),
                              item.actual, item.size * HOUR / row['seconds']))
        if resolved:
            self.bus.publish(EventName.ODDS_OUTCOMES, OddsOutcomes(resolved, hits), plugin_id='odds')

    def watch(self, task: Work, now: datetime, flags: int) -> bool:
        key = self.keys(task)[0]
        due = task.due.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db):
                return False
            row = db.execute('SELECT flags,pending FROM odds_watch WHERE task=? AND due=?', (key, due)).fetchone()
            previous, pending = row if row else (0, 0)
            pending = (pending | (flags & ~previous)) & flags
            db.execute("""
                INSERT INTO odds_watch VALUES(?,?,?,?,?,0)
                ON CONFLICT(task,due) DO UPDATE SET at=excluded.at,flags=excluded.flags,pending=excluded.pending
            """, (key, due, now.timestamp(), flags, pending))
            return bool(pending)

    def claim(self, task: Work) -> bool:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            return self.enabled(db) and bool(db.execute(
                'UPDATE odds_watch SET pending=0,decision=1 WHERE task=? AND due=? AND pending!=0',
                (self.keys(task)[0], task.due.timestamp()),
            ).rowcount)

    def settle(self, task: Work, admitted: bool) -> None:
        with self.store.connection() as db:
            db.execute('UPDATE odds_watch SET decision=? WHERE task=? AND due=? AND decision=1',
                       (2 if admitted else 3, self.keys(task)[0], task.due.timestamp()))

    def calibration(self) -> tuple[list, int]:
        with self.store.connection() as db:
            # Score the earliest eligible forecast per deadline, regardless of how often it was queried.
            rows = db.execute("""
                SELECT f.at,f.probability,f.outcome FROM odds_forecasts f
                JOIN (SELECT MIN(id) AS id FROM odds_forecasts WHERE at<due GROUP BY task,due) pick USING(id)
                ORDER BY f.at
            """).fetchall()
        return [r for r in rows if r['outcome'] in (0, 1)], sum(r['outcome'] is None for r in rows)


def brier(samples) -> float:
    return sum((p - y)**2 for p, y in samples) / len(samples)
