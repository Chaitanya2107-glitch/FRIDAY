"""Local weekly learning, one check-in per deviation, and scoped reaction receipts."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from core.alive_events import Sensor
from core.state_store import StateStore, SystemClock
from services.activity import routine_inputs
from services.activity.routine_model import (
    RoutineSettings,
    Span,
    Surprise,
    Week,
    load_settings,
    slot,
)

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

logger = logging.getLogger(__name__)
SENSOR = Sensor.ROUTINE
LOCAL_ONLY = 'Weekly routine is available only on this computer.'
INACTIVE = {'away', 'idle', 'class'}
REACTIONS = {"i'm fine": 'dismissed', 'im fine': 'dismissed', 'stop asking': 'dismissed',
             'please stop asking': 'dismissed', 'exam tomorrow': 'exam', 'i have an exam tomorrow': 'exam'}
DISPLAY = {'away': 'Away', 'class': 'Class', 'coding': 'Code', 'study': 'Study', 'game': 'Game',
           'media': 'Media', 'social': 'Social', 'idle': 'Idle', 'other': 'Other'}
_live: Routine | None = None


class Routine:
    def __init__(self, policy: MomentPolicy, settings: RoutineSettings, *,
                 activity=routine_inputs.activity, active=routine_inputs.active_desktop, schedule=routine_inputs.schedule):
        self.policy, self.store, self.bus = policy, policy.store, policy.bus
        self.settings, self.activity, self.active, self.schedule = settings, activity, active, schedule
        self.lock = threading.RLock()
        self.next_tick = float('-inf')
        self.store.migrate("""
            CREATE TABLE IF NOT EXISTS routine_reviews (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS routine_reviews_at ON routine_reviews(at);
            CREATE TABLE IF NOT EXISTS routine_episodes (
                key TEXT PRIMARY KEY, pattern TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL,
                from_at REAL NOT NULL, to_at REAL NOT NULL, state TEXT NOT NULL, assessment TEXT NOT NULL,
                retry REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL, reaction TEXT
            );
            CREATE INDEX IF NOT EXISTS routine_pending ON routine_episodes(status,retry);
            CREATE TABLE IF NOT EXISTS routine_preferences (
                pattern TEXT PRIMARY KEY, increase REAL NOT NULL, explained_until REAL NOT NULL
            );
        """)

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                logger.warning('Routine evaluation unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.settings.tick_seconds)

    def _review(self, stamp: float, action: str, **evidence) -> None:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(SENSOR, db=db):
                return
            db.execute('INSERT INTO routine_reviews(at,action,evidence) VALUES(?,?,?)',
                       (stamp, action, json.dumps(evidence, allow_nan=False)))
        self.bus.publish('routine.review', {'at': stamp, 'action': action, **evidence}, plugin_id='routine')

    def tick(self) -> None:
        with self.lock:
            now = self.store.clock.now()
            stamp = now.timestamp()
            if stamp < self.next_tick:
                return
            self.next_tick = stamp + self.settings.tick_seconds
            if not self.bus.sensor_enabled(SENSOR):
                return
            self._prune(stamp)
            if not self.active():
                return
            rows = self.activity((now - timedelta(days=self.settings.history_days)).timestamp(), stamp, zone=now.tzinfo)
            if not rows or stamp - rows[-1].end > self.settings.fresh_seconds or rows[-1].state in INACTIVE:
                self._review(stamp, 'silent', reason='no recent active desktop observation')
                return
            current = rows[-1]
            model = Week(self.settings, rows[:-1], now)
            score, reason = model.score(current, now)
            if score is None:
                self._review(stamp, 'silent', reason=reason, observed_days=model.observed_days)
            else:
                self._consider(now, current, score, model.observed_days)
            if model.ready(now):
                self._offer(now, rows)

    def _prune(self, stamp: float) -> None:
        cutoff = stamp - self.settings.receipt_days * 86400
        with self.store.connection() as db:
            db.execute('DELETE FROM routine_reviews WHERE at<?', (cutoff,))
            db.execute('DELETE FROM routine_episodes WHERE at<?', (cutoff,))
            db.execute("UPDATE routine_episodes SET status='expired' WHERE status='pending' AND expires<=?", (stamp,))

    def _identity(self, now: datetime, current: Span, score: Surprise) -> tuple[str, str, str]:
        cfg = self.settings
        observed = datetime.fromtimestamp(current.start, now.tzinfo)
        nighttime = now.hour >= cfg.night_start_hour or now.hour < cfg.night_end_hour
        began_at_night = observed.hour >= cfg.night_start_hour or observed.hour < cfg.night_end_hour
        if nighttime or began_at_night:
            anchor = now if nighttime else observed
            night = anchor.date() - timedelta(days=anchor.hour < cfg.night_end_hour)
            kind = 'night' if score.expected in {'away', 'idle'} and score.expected_probability >= cfg.dominant_probability else 'curious'
            return f'routine.night.{night.isoformat()}', 'night', kind
        key = f'routine.activity.{int(current.start)}.{current.state}'
        if score.expected == 'game' and score.expected_probability >= cfg.dominant_probability:
            return key, f'game.{slot(now)}', 'game'
        if (current.state in {'coding', 'study'} and observed.date() == now.date()
                and cfg.night_end_hour <= observed.hour <= now.hour < cfg.early_hour):
            return key, 'early', 'early'
        return key, f'{slot(now)}.{current.state}', 'curious'

    def _consider(self, now: datetime, current: Span, score: Surprise, days: int) -> None:
        stamp = now.timestamp()
        key, pattern, kind = self._identity(now, current, score)
        evidence = asdict(score) | {'observed_days': days, 'state': current.state,
                                    'minutes': (current.end - current.start) / 60, 'slot': slot(now)}
        with self.store.connection() as db:
            preference = db.execute('SELECT increase,explained_until FROM routine_preferences WHERE pattern=?', (pattern,)).fetchone()
            known = db.execute('SELECT status FROM routine_episodes WHERE key=?', (key,)).fetchone()
        increase, explained_until = preference or (0., 0.)
        threshold = self.settings.surprise_threshold + increase
        evidence['threshold'] = threshold
        if score.normalized < threshold or explained_until > stamp or known:
            reason = ('already explained' if explained_until > stamp else 'episode already considered' if known
                      else 'below surprise threshold')
            self._review(stamp, 'silent', reason=reason, **evidence)
            return
        if self._scheduled(now):
            self._review(stamp, 'silent', reason='scheduled college block', **evidence)
            return
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(SENSOR, db=db):
                return
            db.execute('INSERT OR IGNORE INTO routine_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)',
                       (key, pattern, kind, stamp, current.start, current.end, current.state,
                        json.dumps(evidence, allow_nan=False), stamp, stamp + self.settings.pending_hours * 3600, 'pending'))
        self._review(stamp, 'pending', episode=key, **evidence)

    def _scheduled(self, now: datetime) -> bool:
        stamp = now.timestamp()
        return any(block.start <= stamp < block.end for block in self.schedule(now, self.settings.exam_minutes))

    def _offer(self, now: datetime, history: list[Span]) -> None:
        cfg, stamp = self.settings, now.timestamp()
        with self.store.connection() as db:
            episode = db.execute("SELECT * FROM routine_episodes WHERE status='pending' AND retry<=? AND expires>? "
                                 "ORDER BY at, key LIMIT 1", (stamp, stamp)).fetchone()
        if episode is None:
            return
        key = episode['key']
        if not any(row.state == episode['state'] and row.start <= episode['from_at'] and row.end >= episode['to_at']
                   for row in history):
            with self.store.connection() as db:
                db.execute("UPDATE routine_episodes SET status='removed' WHERE key=?", (key,))
            self._review(stamp, 'silent', reason='source observation removed', episode=key)
            return
        reason, candidate = self._candidate(now, episode)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            sent = db.execute("SELECT 1 FROM moment_decisions m JOIN etiquette_deliveries e USING (proposal_id) "
                              "WHERE m.cooldown_key=? AND (e.outcome IS NULL OR e.outcome NOT IN ('failed','unseen'))",
                              (key,)).fetchone() if self.policy.etiquette is not None else None
            if sent:
                db.execute("UPDATE routine_episodes SET status='sent' WHERE key=?", (key,))
                return
            if not self.bus.sensor_enabled(SENSOR, db=db) or not db.execute(
                    "UPDATE routine_episodes SET retry=? WHERE key=? AND retry<=? AND status='pending'",
                    (stamp + cfg.retry_minutes * 60, key, stamp)).rowcount:
                return
        if candidate is None:
            self._review(stamp, 'deferred', reason=reason, episode=key)
            return
        if not self.active():
            self._review(stamp, 'deferred', reason='local activity is paused or private', episode=key)
            return
        accepted = self.policy.submit(candidate) is not None
        if accepted:
            with self.store.connection() as db:
                db.execute("UPDATE routine_episodes SET status='sent' WHERE key=?", (key,))
        self._review(stamp, 'delivered' if accepted else 'deferred', reason='Moments policy evaluated the check-in', episode=key)

    def _candidate(self, now, episode):
        from services.mind.moments import IslandNotice, MomentCandidate

        hours = self.policy.settings.policy.quiet_hours
        if hours is not None and hours.contains(now):
            return 'configured quiet hours', None
        if self.policy.etiquette is None or not self.bus.sensor_enabled(Sensor.ETIQUETTE):
            return 'interruption etiquette is off', None
        bond = self.policy.bond
        behavior = 'unprompted_checkins'
        prior = datetime.fromtimestamp(episode['at'], now.tzinfo)
        after_night = prior.date() != now.date() or (prior.hour < self.settings.night_end_hour <= now.hour)
        kind = episode['kind']
        if kind == 'night' and bond is not None and bond.allows('late_night_concern'):
            behavior = 'late_night_concern'
            text = 'You were at the desk during your usual quiet hours. Everything okay?' if after_night else (
                'You’re at the desk later than usual. Everything okay?')
        elif kind == 'night':
            text = 'Last night looked different from usual. New plan?' if after_night else (
                'It’s usually quiet at your desk now. New plan?')
        else:
            text = {'game': 'Your usual game slot took a different turn. Change of plans?',
                    'early': 'An earlier start than usual today. Nice.',
                    'curious': 'Your routine took a different turn. New plan?'}[kind]
        if bond is None or not bond.allows(behavior):
            return 'Bond care permission unavailable', None
        if self._scheduled(now):
            return 'scheduled college block', None
        return '', MomentCandidate(
            feature=SENSOR, text_or_action=IslandNotice(text), urgency=self.settings.urgency, intimacy_level=0,
            mood_tags=(), cooldown_key=episode['key'], explanation=explain(json.loads(episode['assessment'])),
            bond_behaviour=behavior,
        )


def explain(evidence: dict) -> str:
    if 'normalized' not in evidence:
        return f"Routine stayed quiet because {evidence.get('reason', 'it had no comparable observations')}."
    transition = f"{evidence['transition']:.0%}" if evidence['transition'] is not None else 'unmeasured'
    dwell = f"{evidence['dwell']:.0%}" if evidence['dwell'] is not None else 'unmeasured'
    return (f"Routine expected {DISPLAY[evidence['expected']].lower()} ({evidence['expected_probability']:.0%}) "
            f"and observed {DISPLAY[evidence['state']].lower()} for {evidence['minutes']:.0f} minutes. "
            f"Activity {evidence['activity']:.0%}, transition {transition}, dwell {dwell}. "
            f"Normalized surprise {evidence['normalized']:.2f} with threshold {evidence['threshold']:.2f} "
            f"across {evidence['calibration_points']} recent comparisons.")


def bind(job: Routine | None) -> None:
    global _live
    _live = job


def prepare(policy: MomentPolicy | None) -> Routine | None:
    if policy is None or not policy.settings.sensors.routine:
        return None
    try:
        return Routine(policy, load_settings())
    except (OSError, ValueError, TypeError, sqlite3.Error) as error:
        logger.warning('Routine startup unavailable (%s)', type(error).__name__)
        return None


def match(text: str) -> str | None:
    text = ' '.join(text.strip(' .!?/').casefold().replace('’', "'").split())
    text = re.sub(r'^(?:friday[ ,]+|please )+', '', text)
    if text in {'routine', 'routine on', 'routine off', 'why routine'}:
        return text
    if text.startswith('routine explain '):
        reason = text.removeprefix('routine explain ')
        return 'explain.' + ('exam' if re.search(r'\bexam\b', reason) else 'schedule' if 'schedule' in reason else 'other')
    return None


def local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin
    from services.screen_watch.commands import local_request

    return local_request.get() and not (remote_request.get() or remote_origin.get() or conversation_only.get())


def _visible(db, stamp: float, settings: RoutineSettings):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='etiquette_deliveries'").fetchone():
        return None
    return db.execute("""
        SELECT r.* FROM (
            SELECT m.cooldown_key FROM etiquette_deliveries e JOIN moment_decisions m USING (proposal_id)
            WHERE e.shown=1 AND e.at BETWEEN ? AND ? ORDER BY e.at DESC,e.proposal_id DESC LIMIT 1
        ) last JOIN routine_episodes r ON r.key=last.cooldown_key
    """, (stamp - settings.feedback_minutes * 60, stamp)).fetchone()


def react(store: StateStore, settings: RoutineSettings, reason: str) -> str | None:
    if reason not in {'dismissed', 'exam', 'schedule', 'other'}:
        return None
    stamp = store.clock.now().timestamp()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if store.get('sensors', SENSOR, True, db=db) is not True:
            return None
        episode = _visible(db, stamp, settings)
        if episode is None:
            return None
        if episode['reaction']:
            return 'existing'
        db.execute('UPDATE routine_episodes SET reaction=? WHERE key=?', (reason, episode['key']))
        if reason == 'dismissed':
            db.execute('INSERT INTO routine_preferences VALUES(?,?,0) ON CONFLICT(pattern) DO UPDATE '
                       'SET increase=MIN(?,increase+excluded.increase)',
                       (episode['pattern'], min(settings.threshold_step, settings.max_threshold_increase),
                        settings.max_threshold_increase))
        else:
            db.execute('INSERT INTO routine_preferences VALUES(?,0,?) ON CONFLICT(pattern) DO UPDATE '
                       'SET explained_until=MAX(explained_until,excluded.explained_until)',
                       (episode['pattern'], stamp + settings.explained_hours * 3600))
        db.execute('INSERT INTO routine_reviews(at,action,evidence) VALUES(?,?,?)',
                   (stamp, 'feedback', json.dumps({'episode': episode['key'], 'reason': reason})))
    return 'recorded'


def grid(model: Week, scheduled: dict[int, str], settings: RoutineSettings) -> str:
    lines = ['Weekly routine', 'Hour    Mon     Tue     Wed     Thu     Fri     Sat     Sun']
    for hour in range(24):
        cells = []
        for day in range(7):
            key = day * 24 + hour
            histogram = model.buckets.get(key)
            if key in scheduled:
                name = scheduled[key].title() + '*'
            elif histogram:
                state, _ = histogram.most_common(1)[0]
                name = DISPLAY[state]
            else:
                name = '·'
            cells.append(name.ljust(7))
        lines.append(f'{hour:02d}:00   ' + ' '.join(cells).rstrip())
    lines.append(f'Observed days {model.observed_days}. Minimum for check-ins {settings.min_observed_days} '
                 f'within at least {settings.min_history_days} elapsed days.')
    lines.append('* Scheduled class, lab or exam. · No observation. Away means the display was locked or off.')
    return '\n'.join(lines)


def execute(command: str) -> tuple[bool, str]:
    from core.alive_config import load_settings as load_alive
    from services.mind.cognition import cognition

    if not local():
        return False, LOCAL_ONLY
    job = _live
    clock = job.store.clock if job is not None else SystemClock()
    if command == 'routine off':
        store = job.store if job is not None else StateStore(cognition.path, clock=clock)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            store.set('sensors', SENSOR, False, db=db)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='routine_episodes'").fetchone():
                db.execute("UPDATE routine_episodes SET status='cancelled' WHERE status='pending'")
        return True, 'Routine learning is off.'
    configured = job is not None or load_alive().sensors.routine
    if not configured:
        return False, 'Routine is off. Set sensors.routine to true in your local alive config and restart FRIDAY.'
    if command == 'routine on':
        store = job.store if job is not None else StateStore(cognition.path, clock=clock)
        store.set('sensors', SENSOR, True)
        return True, 'Routine learning is on.'
    store = job.store if job is not None else StateStore(cognition.path, clock=clock) if cognition.path.is_file() else None
    if store is not None and store.get('sensors', SENSOR, True) is not True:
        return False, 'Routine is paused. Use friday routine on to resume.'
    settings = job.settings if job is not None else load_settings()
    now = clock.now()
    if command == 'routine':
        reader = job.activity if job is not None else routine_inputs.activity
        schedule = job.schedule if job is not None else routine_inputs.schedule
        history = reader((now - timedelta(days=settings.history_days)).timestamp(), now.timestamp(), zone=now.tzinfo)
        blocks = schedule(now, settings.exam_minutes, days=7)
        return True, grid(Week(settings, history, now), routine_inputs.schedule_slots(blocks, now,
                          settings.schedule_overlap_minutes), settings)
    if store is not None:
        with store.connection() as db:
            initialized = db.execute("SELECT 1 FROM sqlite_master WHERE name='routine_reviews'").fetchone()
        if initialized and command.startswith('explain.'):
            outcome = react(store, settings, command.partition('.')[2])
            if outcome == 'existing':
                return True, 'That check-in already has your feedback.'
            if outcome == 'recorded':
                if job is not None:
                    job.bus.publish('routine.feedback', {'at': now.timestamp(), 'kind': 'explained'}, plugin_id='routine')
                return True, 'I marked that deviation as explained.'
        elif initialized and command == 'why routine':
            with store.connection() as db:
                row = db.execute("SELECT evidence,action FROM routine_reviews WHERE action IN ('silent','pending') "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
            if row is not None:
                evidence = json.loads(row['evidence'])
                note = f" Decision was silence because {evidence['reason']}." if row['action'] == 'silent' and 'normalized' in evidence else ''
                return True, explain(evidence) + note
    return False, 'There is no recent routine check-in to review.'


async def local_command(text: str, *, explicit_only=False) -> tuple[bool, str] | None:
    command = match(text)
    if command is not None:
        try:
            return await asyncio.to_thread(execute, command)
        except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
            return False, 'Local routine history or schedule is unavailable.'
    words = ' '.join(text.strip(' .!?').casefold().replace('’', "'").split())
    if explicit_only or (words not in REACTIONS and words != 'why did you do that') or _live is None or not local():
        return None
    job = _live
    try:
        if not await asyncio.to_thread(job.bus.sensor_enabled, SENSOR):
            return None
        if reason := REACTIONS.get(words):
            outcome = await asyncio.to_thread(react, job.store, job.settings, reason)
            if outcome == 'existing':
                return True, 'That check-in already has your feedback.'
            if outcome == 'recorded':
                job.bus.publish('routine.feedback', {'at': job.store.clock.now().timestamp(), 'kind': reason}, plugin_id='routine')
                return True, ('I’ll ask less about that pattern.' if reason == 'dismissed'
                              else 'I marked that deviation as explained.')
        else:
            def visible():
                with job.store.connection() as db:
                    row = _visible(db, job.store.clock.now().timestamp(), job.settings)
                    return explain(json.loads(row['assessment'])) if row is not None else None
            if explanation := await asyncio.to_thread(visible):
                return True, explanation
    except (OSError, ValueError, sqlite3.Error) as error:
        logger.debug('Routine reaction unavailable (%s)', type(error).__name__)
    return None


def cli(text: str) -> int:
    result = asyncio.run(local_command(text, explicit_only=True))
    if result is None:
        return 2
    ok, message = result
    print(message)
    return 0 if ok else 1
