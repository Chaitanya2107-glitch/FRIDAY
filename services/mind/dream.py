"""Run yesterday's maintenance once and offer a Dream with a local morning brief."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from core.alive_config import load_settings
from core.alive_events import DreamCompleted, EventName, Sensor
from core.logger import logger
from core.state_store import StateStore
from services.briefing_context import input_idle_seconds
from services.event_bus import EventBus
from services.mind.cognition import Cognition, cognition
from services.mind.dream_grammar import collect, current_tone, generate, safe, table
from services.mind.dream_maintenance import Maintenance, OvernightReport

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

_active: DreamJob | None = None


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    return not (remote_request.get() or remote_origin.get() or conversation_only.get())


def _approved() -> bool:
    from services.activity_plugin import approved_foreground

    return approved_foreground() is not None


class DreamJob:
    def __init__(self, policy: MomentPolicy, *, maintenance: Maintenance | None = None,
                 idle=input_idle_seconds, approved=_approved):
        self.policy, self.store, self.bus = policy, policy.store, policy.bus
        self.config = policy.settings.dream
        self.idle, self.approved = idle, approved
        if maintenance is None:
            from services.memory.semantic import semantic_memory
            from services.mind.consolidation import Consolidation, consolidation

            memory = consolidation if self.store.path == cognition.path.resolve() else Consolidation(Cognition(self.store.path))
            maintenance = Maintenance(self.store.path, semantic_memory, memory, self.config)
        self.maintenance = maintenance
        self.store.migrate("""
            CREATE TABLE IF NOT EXISTS dreams (
                date TEXT PRIMARY KEY, started REAL NOT NULL, trigger TEXT NOT NULL, finished REAL,
                text TEXT, ingredients TEXT NOT NULL DEFAULT '[]', mood TEXT, report TEXT, receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS dream_mornings (
                date TEXT PRIMARY KEY, briefed REAL NOT NULL, decision TEXT NOT NULL DEFAULT 'pending', draw REAL
            );
        """)

    def enabled(self, db=None) -> bool:
        return self.bus.sensor_enabled(Sensor.DREAM, db=db)

    def tick(self, *, first_launch: bool = False) -> OvernightReport | None:
        if not _local() or not self.enabled():
            return None
        now = self.store.clock.now()
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=1)
        day = start.date()
        with self.store.connection() as db:
            if db.execute('SELECT 1 FROM dreams WHERE date=?', (day.isoformat(),)).fetchone():
                return None
            briefed = now.hour < self.config.morning_end_hour and db.execute(
                "SELECT 1 FROM dream_mornings WHERE date=? AND decision='pending'", (end.date().isoformat(),),
            ).fetchone() is not None
        idle = None
        if first_launch:
            trigger = 'launch'
        elif briefed:
            trigger = 'morning catch-up'
        else:
            if now.hour >= self.config.night_end_hour or (idle := self.idle()) is None or idle < self.config.idle_seconds:
                return None
            trigger = 'idle'
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db) or not db.execute(
                'INSERT OR IGNORE INTO dreams(date,started,trigger) VALUES(?,?,?)',
                (day.isoformat(), now.timestamp(), trigger),
            ).rowcount:
                return None

        report = self.maintenance.run(day, now, self.enabled)
        items, peaks = [], []
        if self.enabled():
            try:
                items, peaks, report.due_today, issues = collect(self.policy, start, end)
                report.issues += tuple(issues)
            except (OSError, ValueError, sqlite3.Error) as error:
                report.issues += ('ingredient inputs',)
                logger.warning('Dream ingredients unavailable (%s)', type(error).__name__)
        peek = self.policy.etiquette
        limit = peek.settings.peek_characters - len(report.line()) - 1 if peek is not None else None
        result = generate(items, peaks, (start.timestamp(), end.timestamp()), current_tone(), self.config,
                          self.store.random, peek_limit=limit)
        receipt = dict(result.receipt, trigger=trigger, idle_seconds=idle)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            active = self.enabled(db)
            if not active:
                receipt = {'action': 'disabled', 'trigger': trigger}
            db.execute('UPDATE dreams SET finished=?,text=?,ingredients=?,mood=?,report=?,receipt=? WHERE date=?',
                       (self.store.clock.now().timestamp(), result.text if active else None,
                        json.dumps([asdict(i) for i in result.ingredients] if active else []), result.mood if active else None,
                        json.dumps(asdict(report)), json.dumps(receipt), day.isoformat()))
        if active:
            self.bus.publish(EventName.DREAM_COMPLETED,
                             DreamCompleted(day.toordinal(), len(result.ingredients), report.backups,
                                            report.cleaned), plugin_id='dream')
        return report

    def note_morning(self, today: str) -> None:
        now = self.store.clock.now()
        if today != now.date().isoformat() or now.hour >= self.config.morning_end_hour or not self.enabled():
            return
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.enabled(db):
                db.execute('INSERT OR IGNORE INTO dream_mornings(date,briefed) VALUES(?,?)', (today, now.timestamp()))

    def deliver(self) -> None:
        from services.mind.moments import IslandNotice, MomentCandidate

        now = self.store.clock.now()
        today = now.date().isoformat()
        if not _local() or not self.enabled():
            return
        if now.hour >= self.config.morning_end_hour:
            with self.store.connection() as db:
                db.execute("UPDATE dream_mornings SET decision='window ended' WHERE date<=? AND decision='pending'", (today,))
            return
        quiet = self.policy.settings.policy.quiet_hours
        if not self.policy.ready() or (quiet is not None and quiet.contains(now)):
            return
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM dreams WHERE date=? AND finished IS NOT NULL', (yesterday,)).fetchone()
            pending = db.execute("SELECT 1 FROM dream_mornings WHERE date=? AND decision='pending'", (today,)).fetchone()
        if row is None or pending is None:
            return
        draw, text, ingredients = None, '', json.loads(row['ingredients'])
        if row['text'] and not self.approved():
            return
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db) or not db.execute(
                "SELECT 1 FROM dream_mornings WHERE date=? AND decision='pending'", (today,),
            ).fetchone():
                return
            if row['text']:
                data = json.loads(row['report'])
                if not self.bus.sensor_enabled(Sensor.TASK, db=db):
                    data['due_today'] = None
                text = row['text'] + '\n' + OvernightReport(**data).line()
            if not text:
                decision = 'no safe dream'
            elif not safe(text, self.config) or any(not self.bus.sensor_enabled(Sensor(i['sensor']), db=db) for i in ingredients):
                decision = 'privacy or consent'
            elif db.execute("SELECT 1 FROM dream_mornings WHERE date>? AND date<? "
                            "AND decision IN ('offered','proposing','delivery uncertain')",
                            ((now.date() - timedelta(days=self.config.delivery_gap_days)).isoformat(), today)).fetchone():
                decision = 'rate limited'
            else:
                draw = self.store.random.random()
                probability = self.policy.preferences(db=db).chance(self.config.delivery_probability)
                decision = 'proposing' if draw < probability else 'rate limited'
            db.execute('UPDATE dream_mornings SET decision=?,draw=? WHERE date=?', (decision, draw, today))
        if decision != 'proposing':
            return
        receipt = json.loads(row['receipt'])
        score = receipt['candidates'][receipt['selected']]['weirdness']
        candidate = MomentCandidate(
            Sensor.DREAM.value, IslandNotice(text), self.config.urgency, max(i['intimacy'] for i in ingredients),
            (), Sensor.DREAM.value, f'Selected Dream for {yesterday} from {len(ingredients)} opted-in ingredients. '
            f'The best eligible grammar candidate scored {score:.2f} for weirdness.',
            'inside_jokes' if any(i['kind'] == 'joke' for i in ingredients) else None,
        )
        outcome = 'withheld by Moments'
        try:
            if self.policy.submit(candidate) is candidate:
                outcome = 'offered'
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            outcome = 'delivery uncertain'
            logger.warning('Dream delivery unavailable (%s)', type(error).__name__)
        with self.store.connection() as db:
            db.execute('UPDATE dream_mornings SET decision=? WHERE date=?', (outcome, today))

    async def run(self) -> None:
        first_launch = True
        while True:
            try:
                await asyncio.to_thread(self.tick, first_launch=first_launch)
                first_launch = False
                await asyncio.to_thread(self.deliver)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                logger.warning('Dream worker unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.config.check_seconds)


def bind(job: DreamJob | None) -> None:
    global _active
    _active = job


def enabled() -> bool:
    job = _active
    return job is not None and job.enabled()


def briefing_ready(today: str) -> None:
    job = _active
    if job is not None and _local():
        try:
            job.note_morning(today)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Dream could not record the morning briefing (%s)', type(error).__name__)


def _history(config) -> list[str]:
    path = cognition.path.resolve()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not table(db, 'dreams'):
            return []
        rows = db.execute('SELECT * FROM dreams ORDER BY date DESC LIMIT ?', (config.history_limit,)).fetchall()
    lines = []
    for row in rows:
        text = row['text']
        title = f"{row['date']} ({row['mood']})" if text and safe(text, config) else row['date']
        if row['report'] is None:
            lines.append(f'{title}\nRun started without a completed report.')
            continue
        data = json.loads(row['report'])
        summary = OvernightReport(**data)
        text = text if text and safe(text, config) else 'No Dream available.'
        issues = f" Incomplete steps include {', '.join(summary.issues)}." if summary.issues else ''
        lines.append(f'{title}\n{text}\n{summary.line(history=True)} '
                     f'{summary.threads_created} memory threads, {summary.orphans_removed} orphans, '
                     f'{summary.databases_vacuumed} vacuums and {summary.logs_rotated} log rotations.{issues}')
    return lines


def cli(args: list[str]) -> int:
    if args == ['off']:
        EventBus().kill_sensor(Sensor.DREAM, store=StateStore(cognition.path))
        print('Dream is off.')
        return 0
    config = load_settings()
    if args == ['on']:
        if not config.sensors.dream:
            print('Enable sensors.dream in your local alive configuration first.')
            return 1
        StateStore(cognition.path).set('sensors', Sensor.DREAM.value, True)
        print('Dream is enabled.')
        return 0
    if args:
        print('Use friday dreams, friday dreams off, or friday dreams on.')
        return 2
    print('\n\n'.join(_history(config.dream)) or 'No Dream history yet.')
    return 0
