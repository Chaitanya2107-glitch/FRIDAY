"""Local milestone ledger and the clocked worker that submits celebrations to Moments."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime
from string import Template
from threading import RLock
from typing import TYPE_CHECKING

from core.alive_events import Sensor
from services.mind import milestone_inputs as inputs
from services.mind import milestone_report as reporting

if TYPE_CHECKING:
    from core.state_store import StateStore
    from services.event_bus import EventBus
    from services.mind.moments import MomentPolicy

logger = logging.getLogger(__name__)
SENSOR = Sensor.MILESTONES
OFF = 'Milestones are off. Enable sensors.milestones in the local alive config and restart FRIDAY.'
LOCAL_ONLY = 'Milestone records are available on the desktop.'
KEY = re.compile(r'milestones\.(major|small)\.([1-9][0-9]{0,17})\Z', re.ASCII)
FEATURE = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z', re.ASCII)
_live: Milestones | None = None


def delivery_key(ident: int, major: bool) -> str:
    return f"milestones.{'major' if major else 'small'}.{ident}"


def delivered(db, key: str) -> bool:
    from services.mind.world_state import daily_delivery

    return daily_delivery(db, key)


def admission(db, key: str, stamp: float) -> str:
    match = KEY.fullmatch(key)
    if match is None or 'milestone_awards' not in inputs.tables(db):
        return 'No matching milestone receipt'
    row = db.execute('SELECT state,major,expires FROM milestone_awards WHERE id=?', (int(match[2]),)).fetchone()
    if row is None or row['state'] != 'pending' or row['expires'] <= stamp or bool(row['major']) != (match[1] == 'major'):
        return 'This milestone is closed'
    return 'This milestone was already presented' if delivered(db, key) else ''


def major_notice(store, proposal: int) -> bool:
    with store.connection() as db:
        row = db.execute('SELECT cooldown_key FROM moment_decisions WHERE proposal_id=?', (proposal,)).fetchone()
    return bool(row and (match := KEY.fullmatch(row['cooldown_key'])) and match[1] == 'major')


def anniversary(day: date, years: int) -> date | None:
    year = day.year + years
    if year > date.max.year:
        return None
    try:
        return day.replace(year=year)
    except ValueError:
        return day.replace(year=year, day=28)


class Milestones:
    def __init__(self, store: StateStore, bus: EventBus, rules: reporting.Rules, *, policy: MomentPolicy | None = None,
                 history=inputs.read, launches=inputs.native_first_launches, mood=None):
        self.store, self.bus, self.rules, self.policy = store, bus, rules, policy
        self.history, self.launches = history, launches
        self.mood = mood or current_mood
        self.lock = RLock()
        self.next_tick = float('-inf')
        store.migrate("""
            CREATE TABLE IF NOT EXISTS milestone_firsts (
                kind TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(kind,key)
            );
            CREATE TABLE IF NOT EXISTS milestone_awards (
                id INTEGER PRIMARY KEY AUTOINCREMENT, rule TEXT NOT NULL, achievement TEXT NOT NULL,
                value REAL NOT NULL, subject TEXT NOT NULL, earned REAL NOT NULL, expires REAL NOT NULL,
                major INTEGER NOT NULL, state TEXT NOT NULL,
                UNIQUE(rule,achievement)
            );
            CREATE INDEX IF NOT EXISTS milestone_pending ON milestone_awards(state,major,earned);
            CREATE TABLE IF NOT EXISTS milestone_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS milestone_decision_time ON milestone_decisions(at);
        """)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.enabled(db=db) and self.store.get(SENSOR, 'since', db=db) is None:
                self.store.set(SENSOR, 'since', store.clock.now().timestamp(), db=db)

    def enabled(self, *, db=None) -> bool:
        return self.bus.sensor_enabled(SENSOR, db=db)

    def _note(self, db, at, action, **evidence) -> None:
        db.execute('INSERT INTO milestone_decisions(at,action,evidence) VALUES(?,?,?)',
                   (at, action, json.dumps(evidence, allow_nan=False)))
        db.execute('DELETE FROM milestone_decisions WHERE at<?', (at - self.rules.decision_retention_days * 86400,))

    def switch(self, enable: bool) -> None:
        with self.lock, self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            at = self.store.clock.now().timestamp()
            previous = self.enabled(db=db)
            self.store.set('sensors', SENSOR, enable, db=db)
            if enable and not previous:
                self.store.set(SENSOR, 'since', at, db=db)
                self.next_tick = float('-inf')
            if not enable:
                db.execute("UPDATE milestone_awards SET state='disabled' WHERE state='pending'")
            self._note(db, at, 'enabled' if enable else 'disabled')

    def first(self, kind: str, subject: str) -> None:
        if kind not in ('chat', 'feature') or not FEATURE.fullmatch(subject):
            return
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.enabled(db=db):
                db.execute('INSERT OR IGNORE INTO milestone_firsts VALUES(?,?,?)',
                           (kind, subject, self.store.clock.now().timestamp()))

    def import_launches(self) -> None:
        if not self.enabled():
            return
        try:
            now = self.store.clock.now().timestamp()
            rows = [(hashlib.sha256(ident.encode()).hexdigest(), at) for ident, at in self.launches()
                    if isinstance(ident, str) and inputs.numeric(at) and 0 < at <= now]
        except inputs.READ_ERRORS as error:
            logger.debug('Milestone launch input unavailable (%s)', type(error).__name__)
            return
        if rows:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if self.enabled(db=db):
                    db.executemany("INSERT OR IGNORE INTO milestone_firsts VALUES('app',?,?)", rows)

    def _measure(self, now: datetime, start=0., end=None, *, labels=False):
        self.import_launches()
        return reporting.summarize(self.history(self.store, now, start=start, end=end, labels=labels), now, self.rules,
                                   start, end, labels=labels)

    def _crossings(self, rule, totals, now, previous):
        points = sorted(totals.series.get(rule.metric, ()), key=lambda mark: mark.at)
        if rule.kind == 'threshold':
            thresholds = iter(sorted(set(rule.values or self.rules.thresholds)))
            threshold, value = next(thresholds, None), 0.
            for point in points:
                value += point.amount
                while threshold is not None and value >= threshold:
                    yield str(threshold), threshold, point.at, '', rule.major or threshold >= self.rules.major_threshold
                    threshold = next(thresholds, None)
                if threshold is None:
                    break
        elif rule.kind == 'first' and points:
            yield 'first', 1, points[0].at, '', rule.major
        elif rule.kind == 'each':
            for point in points:
                if FEATURE.fullmatch(point.subject):
                    yield point.subject, 1, point.at, point.subject, rule.major
        elif rule.kind == 'record' and points:
            best = max(points, key=lambda mark: mark.amount)
            value = int(best.amount)
            if value >= rule.minimum and (not previous or value >= previous + rule.step):
                yield str(value), value, best.at, '', rule.major
        elif rule.kind == 'anniversary' and rule.metric in totals.origins:
            for years in sorted(set(rule.values)):
                day = anniversary(totals.origins[rule.metric], years)
                if day is not None and day <= now.date():
                    yield str(years), years, reporting.stamp(day, now), 'year' if years == 1 else 'years', rule.major

    def _evaluate(self, totals, now: datetime):
        at = now.timestamp()
        added = []
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db=db):
                return [], False
            changed = self.store.get(SENSOR, 'metrics', db=db) != totals.values
            if changed:
                self.store.set(SENSOR, 'metrics', totals.values, db=db)
            if totals.first_chat_at is not None:
                db.execute("INSERT INTO milestone_firsts VALUES('chat','chat',?) ON CONFLICT(kind,key) DO UPDATE "
                           'SET at=excluded.at WHERE excluded.at < milestone_firsts.at', (totals.first_chat_at,))
            since = self.store.get(SENSOR, 'since', at, db=db)
            highs = dict(db.execute('SELECT rule,MAX(value) FROM milestone_awards GROUP BY rule'))
            for rule in self.rules.rules:
                for achievement, value, earned, subject, major in self._crossings(rule, totals, now, highs.get(rule.id, 0)):
                    expires = earned + self.rules.notice_hours * 3600
                    state = 'pending' if since <= earned <= at < expires else 'historical'
                    row = db.execute('INSERT OR IGNORE INTO milestone_awards(rule,achievement,value,subject,earned,expires,major,state) '
                                     'VALUES(?,?,?,?,?,?,?,?)', (rule.id, achievement, value, subject, earned, expires, major, state))
                    if row.rowcount:
                        receipt = {'award': row.lastrowid, 'rule': rule.id, 'metric': rule.metric, 'value': value,
                                   'observed': totals.values.get(rule.metric), 'chosen': state, 'major': major}
                        self._note(db, at, 'crossing', **receipt)
                        if state == 'pending':
                            added.append(receipt)
        return added, changed

    def _next_notice(self, at):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db=db):
                return None
            has_etiquette = 'etiquette_deliveries' in inputs.tables(db)
            rows = db.execute("SELECT * FROM milestone_awards WHERE state='pending' ORDER BY major DESC,earned,id").fetchall()
            pending = None
            for row in rows:
                key = delivery_key(row['id'], row['major'])
                state = ('delivered' if has_etiquette and delivered(db, key) else 'expired' if row['expires'] <= at else '')
                if state:
                    db.execute('UPDATE milestone_awards SET state=? WHERE id=?', (state, row['id']))
                    self._note(db, at, state, award=row['id'], rule=row['rule'])
                elif pending is None:
                    pending = row
            return pending

    def _notice(self, now: datetime) -> None:
        from services.mind.moments import IslandNotice, MomentCandidate

        at = now.timestamp()
        row = self._next_notice(at)
        if row is None or self.policy is None:
            return
        rule = next((rule for rule in self.rules.rules if rule.id == row['rule']), None)
        if rule is None:
            with self.store.connection() as db:
                db.execute("UPDATE milestone_awards SET state='disabled' WHERE id=?", (row['id'],))
                self._note(db, at, 'disabled', award=row['id'], reason='rule removed')
            return
        if not self.policy.ready() or not self.bus.sensor_enabled(Sensor.ETIQUETTE):
            return
        profile = self.policy.bond.profile(now=now) if self.policy.bond is not None else None
        tier = profile.tier if profile and profile.enabled and not profile.restraint else 0
        mood = self.mood()
        familiar = tier >= self.rules.familiar_tier
        tone = ('quiet' if mood in self.rules.quiet_moods else 'bright' if familiar and mood in self.rules.bright_moods
                else 'familiar' if familiar else 'standard')
        wording = Template(self.rules.templates[rule.template][tone]).substitute(
            value=reporting.formatted(row['value']), label=rule.label, subject=row['subject'].replace('-', ' ').replace('_', ' '))
        key = delivery_key(row['id'], row['major'])
        explanation = (f"Milestone {row['id']} earned from {rule.metric} reaching {row['value']:g}. "
                       f'Mood {mood or "unavailable"}, Bond tier {tier}, wording {tone}.')
        candidate = MomentCandidate(SENSOR, IslandNotice(wording), self.rules.urgency,
                                    self.rules.familiar_tier if tone in ('bright', 'familiar') else 0, (), key, explanation)
        admitted = self.policy.submit(candidate) is not None
        with self.store.connection() as db:
            if admitted:
                db.execute("UPDATE milestone_awards SET state='delivered' WHERE id=? AND state='pending'", (row['id'],))
            self._note(db, at, 'presented' if admitted else 'withheld', award=row['id'], rule=rule.id,
                       metric=rule.metric, value=row['value'], tone=tone, mood=mood, tier=tier, urgency=self.rules.urgency)

    def tick(self) -> None:
        with self.lock:
            now = self.store.clock.now()
            at = now.timestamp()
            if not self.enabled() or at < self.next_tick:
                return
            self.next_tick = at + self.rules.scan_seconds
            totals = self._measure(now)
            added, changed = self._evaluate(totals, now)
            if changed:
                self.bus.publish('milestones.updated', {'at': at, 'metrics': totals.values}, plugin_id=SENSOR)
            for receipt in added:
                self.bus.publish('milestones.earned', receipt, plugin_id=SENSOR)
            self._notice(now)

    def report(self, month: str) -> dict:
        now = self.store.clock.now()
        name, start, end = reporting.month_window(month, now)
        return reporting.report(self._measure(now, start, end, labels=True), name, self.rules)

    def text(self) -> str:
        return reporting.records(self._measure(self.store.clock.now()))

    def why(self) -> str:
        with self.store.connection() as db:
            row = db.execute('SELECT action,evidence FROM milestone_decisions ORDER BY id DESC LIMIT 1').fetchone()
            if row is None:
                return 'No milestone decisions recorded yet.'
            data = json.loads(row['evidence'])
            if row['action'] == 'withheld' and 'moment_decisions' in inputs.tables(db):
                award = db.execute('SELECT major FROM milestone_awards WHERE id=?', (data['award'],)).fetchone()
                moment = db.execute('SELECT receipt FROM moment_decisions WHERE cooldown_key=? ORDER BY proposal_id DESC LIMIT 1',
                                    (delivery_key(data['award'], award['major']),)).fetchone()
                if moment:
                    data['reason'] = ', '.join(value for value in json.loads(moment['receipt'])['filters'].values() if value)
        details = ', '.join(f"{key.replace('_', ' ')} {value}" for key, value in data.items())
        return f"Milestone decision · {row['action']}" + (f'. {details}.' if details else '.')

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (*inputs.READ_ERRORS, RuntimeError) as error:
                logger.debug('Milestone update unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.rules.scan_seconds)


def current_mood() -> str | None:
    from services.mind.emotion import local_inner_weather

    model = local_inner_weather()
    return model.published.label if model and model.published and not model.withdrawn else None


def prepare(policy: MomentPolicy | None) -> Milestones | None:
    if policy is not None and policy.settings.sensors.milestones:
        try:
            return Milestones(policy.store, policy.bus, reporting.load_rules(), policy=policy)
        except inputs.READ_ERRORS as error:
            logger.warning('Milestones unavailable (%s)', type(error).__name__)
    return None


def bind(job: Milestones | None) -> None:
    global _live
    _live = job


def collecting() -> bool:
    return _live is not None


def note_first(kind: str, subject: str) -> None:
    job = _live
    if job is None:
        return
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    if not (remote_origin.get() or remote_request.get() or conversation_only.get()):
        try:
            if job.enabled():
                job.first(kind, subject)
        except inputs.READ_ERRORS as error:
            logger.debug('Milestone first use unavailable (%s)', type(error).__name__)


def action(name: str, value: str = '') -> dict:
    from services.settings_store import publish

    job = _live
    try:
        if job is None:
            return {'ok': False, 'configured': False, 'enabled': False, 'text': OFF}
        if name == 'milestone_switch' and value in ('on', 'off'):
            job.switch(value == 'on')
            return {'ok': True, 'configured': True, 'enabled': value == 'on', 'text': f'Milestones are {value}.'}
        if not job.enabled():
            return {'ok': False, 'configured': True, 'enabled': False, 'text': 'Milestones are paused.'}
        if name == 'milestone_launch' and not value:
            job.import_launches()
            return {'ok': True}
        if name in ('milestone_wrapped', 'milestone_export'):
            with job.lock:
                if not job.enabled():
                    return {'ok': False, 'configured': True, 'enabled': False, 'text': 'Milestones are paused.'}
                view = job.report(value)
                if name == 'milestone_wrapped':
                    return {'ok': True, 'configured': True, 'enabled': True, 'report': view}
                root = inputs.data_root().resolve()
                folder = root / 'reports'
                path = folder / f"FRIDAY-wrapped-{view['month']}.md"
                if folder.is_symlink() or folder.is_junction() or folder.resolve() != folder or path.is_symlink():
                    raise ValueError('The reports folder must stay in local FRIDAY data.')
                publish(path, reporting.markdown(view).encode('utf-8'))
                return {'ok': True, 'text': f'Markdown saved to {path}', 'path': str(path)}
    except ValueError as error:
        return {'ok': False, 'text': str(error)}
    except inputs.READ_ERRORS as error:
        logger.debug('Milestone report unavailable (%s)', type(error).__name__)
        return {'ok': False, 'text': 'Milestone records are temporarily unavailable.'}
    return {'ok': False, 'text': 'Choose a valid milestone action.'}


def match(text: str) -> str:
    value = ' '.join(text.strip(' .!?/').casefold().split()).removeprefix('friday ')
    return value if value in {'records', 'why milestone', 'milestones off', 'milestones on'} else ''


def execute(command: str, job: Milestones | None = None) -> tuple[bool, str]:
    if job is None:
        return False, OFF
    try:
        with job.lock:
            if command in ('milestones on', 'milestones off'):
                value = command.endswith(' on')
                job.switch(value)
                return True, f"Milestones are {'on' if value else 'off'}."
            if not job.enabled():
                return False, 'Milestones are paused. Use milestones on to resume.'
            return True, job.why() if command == 'why milestone' else job.text()
    except inputs.READ_ERRORS as error:
        logger.debug('Milestone records unavailable (%s)', type(error).__name__)
        return False, 'Milestone records are temporarily unavailable.'


async def command(text: str) -> tuple[bool, str] | None:
    from services.mind.routine import local

    value = match(text)
    if value:
        return await asyncio.to_thread(execute, value, _live) if local() else (False, LOCAL_ONLY)


def cli(value: str) -> int:
    from core.alive_config import load_settings
    from core.state_store import StateStore
    from services.event_bus import EventBus
    from services.mind.cognition import cognition

    job, bus = None, None
    try:
        alive = load_settings()
        if alive.sensors.milestones:
            store = StateStore(cognition.path)
            bus = EventBus(clock=store.clock)
            bus.configure_foundation(store, alive.foundation_sensors)
            job = Milestones(store, bus, reporting.load_rules())
        ok, line = execute(value, job)
    except inputs.READ_ERRORS:
        ok, line = False, 'Milestone records are temporarily unavailable.'
    finally:
        if bus is not None:
            bus.close()
    print(line)
    return 0 if ok else 1
