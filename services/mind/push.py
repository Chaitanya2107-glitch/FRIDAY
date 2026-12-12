"""Route a target-aware nudge through Moments and observe local feedback."""
from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from datetime import datetime
from hashlib import blake2b
from math import ceil
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field, model_validator
from pydantic.dataclasses import dataclass

from core.alive_config import load_settings
from core.alive_events import PAYLOAD, Count, EventName, PushFeedback, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.cognition import cognition, redact
from services.mind.push_bandit import (
    ACKNOWLEDGED, APP, ARMS, CONTEXT_VALUES, DISMISSED, FILE, SHOWN, SILENCE, STARTED, TASK,
    PushContext, PushLedger, Stage, available_tables, stats, why,
)

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

logger = logging.getLogger(__name__)
FEATURE_PREFIX = 'push.'
TargetId = Annotated[int, Field(gt=0, lt=2**63)]
Caption = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]
PROCESS = re.compile(r'[a-z0-9_. -]+', re.I | re.ASCII)
ACK = {'yes', 'okay', 'ok', 'thanks', 'got it', 'review it', 'i will', "i'll do it"}
STOP = {'stop', 'stop nudges', 'stop asking', 'stop asking about this', 'dismiss', 'not now',
        'turn off nudges', 'stop task followups'}
_active: PushBandit | None = None


def file_key(value: str) -> str:
    path = PureWindowsPath(value)
    if not path.is_absolute() or len(path.drive) != 2 or not path.name or '..' in path.parts:
        return ''
    return path.as_posix().casefold()


@dataclass(frozen=True, config=PAYLOAD)
class NudgeTarget:
    kind: Literal['task', 'app', 'file']
    key: TargetId | Annotated[str, Field(min_length=1, max_length=512)]
    label: Caption

    @model_validator(mode='after')
    def key_matches_kind(self):
        if self.kind == 'task':
            valid = type(self.key) is int
        elif isinstance(self.key, str):
            valid = bool(PROCESS.fullmatch(self.key)) if self.kind == 'app' else bool(file_key(self.key))
        else:
            valid = False
        if not valid:
            raise ValueError('Use a saved task ID, a process name, or an absolute local Windows file path.')
        return self


@dataclass(frozen=True, config=PAYLOAD)
class NudgeRequest:
    goal: Caption
    target_task: NudgeTarget
    deadline_at: Annotated[float, Field(gt=0)] | None = None
    stale_days: Count | None = None
    offer: TargetId | None = None

    @model_validator(mode='after')
    def workspace_offer_matches(self):
        if self.offer is not None and self.target_task.kind != 'task':
            raise ValueError('A saved follow-up must target a saved task.')
        return self


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin
    from services.screen_watch.commands import local_request

    return local_request.get() and not (remote_origin.get() or remote_request.get() or conversation_only.get())


def _window():
    from services.activity_plugin import approved_foreground

    return approved_foreground()


def _nearest_deadline(now: datetime) -> float | None:
    from services.proactive import deadlines

    stamps = []
    for row in deadlines.load():
        if row.get('done') or row.get('completed'):
            continue
        try:
            due = datetime.fromisoformat(row['due'])
            if due.tzinfo is None:
                due = due.replace(tzinfo=now.tzinfo)
            stamps.append(due.timestamp())
        except (TypeError, ValueError, KeyError):
            continue
    return min(stamps, default=None)


def _offer_token(db, ident):
    row = db.execute('SELECT token FROM workspace_followups WHERE rowid=?', (ident,)).fetchone()
    return row[0] if row is not None else None


class PushBandit:
    def __init__(self, policy: MomentPolicy):
        self.policy, self.store, self.bus = policy, policy.store, policy.bus
        self.config = policy.settings.push
        self.ledger = PushLedger(self.store, self.bus, self.config)
        self.next_tick = float('-inf')

    def _tag(self, name: str) -> int:
        return int.from_bytes(blake2b(name.encode(), key=self.ledger.salt, digest_size=8).digest(), 'big') >> 1

    def _app(self, name: str) -> int:
        return self._tag(name.casefold().strip().removesuffix('.exe'))

    def _target(self, target: NudgeTarget) -> tuple[int, int]:
        if target.kind == 'task':
            return TASK, target.key
        if target.kind == 'app':
            return APP, self._app(target.key)
        return FILE, self._tag(file_key(target.key))

    def _matches(self, window, kind, target) -> bool:
        if kind == APP:
            return self._app(window['app']) == target
        title = window['title']
        ends = [len(title), *(match.start() for match in re.finditer(r' (?:-|–|—) ', title))]
        return any(self._tag(key) == target for end in ends if (key := file_key(title[:end])))

    def _context(self, request: NudgeRequest | None, now: datetime) -> PushContext:
        from services.mind.emotion import local_inner_weather

        owner = self.policy.owner.snapshot(now)
        weather = local_inner_weather()
        mood = weather.published.label if weather is not None and weather.published is not None else owner.mood_guess
        if mood not in CONTEXT_VALUES[2]:
            mood = 'unknown'
        scores = [(getattr(owner, label) or 0., label) for label in ('stuck', 'tired', 'bored')]
        score, label = max(scores)
        due = request.deadline_at if request else None
        deadlines_allowed = self.bus.sensor_enabled(Sensor.TASK)
        if due is None and deadlines_allowed:
            due = _nearest_deadline(now)
        pressure = 'none' if deadlines_allowed else 'unknown'
        if due is not None:
            minutes = (due - now.timestamp()) / 60
            pressure = ('overdue' if minutes < 0 else 'close' if minutes <= self.config.deadline_close_minutes
                        else 'soon' if minutes <= self.config.deadline_soon_minutes else 'none')
        bond = self.policy.bond.profile(now=now).tier if self.policy.bond is not None else 0
        return PushContext(owner.time_of_day, owner.current_activity or 'unknown', mood,
                           label if score >= self.config.owner_state_min and score > 0 else 'unknown',
                           pressure, bond)

    def phone_style(self, styles: tuple[str, ...]) -> tuple[str, str]:
        """Reuse task-nudge posteriors without recording a task-start trial."""
        now = self.store.clock.now()
        arms = {'gentle': ARMS.index('soft_question'), 'evidence': ARMS.index('evidence')}
        with self.store.connection() as db:
            if not self.bus.sensor_enabled(Sensor.PUSH, db=db):
                return styles[0], ''
            draws = self.ledger.draws(db, self._context(None, now).key(),
                                      now.timestamp(), {arms[style] for style in styles})
        scores = {style: draws[arms[style]][3] for style in styles}
        chosen = max(scores, key=scores.__getitem__)
        return chosen, 'P5 style scores ' + ', '.join(f'{style}={score:.3f}' for style, score in scores.items()) + f'; selected {chosen}.'

    def _fact(self, request, now) -> str:
        if request.deadline_at is not None:
            remaining = ceil((request.deadline_at - now.timestamp()) / 60)
            if remaining <= 0:
                return 'The saved deadline has passed.'
            return f"The saved deadline is {remaining} {'minute' if remaining == 1 else 'minutes'} away."
        if request.stale_days is not None:
            days = request.stale_days
            return f"This task has gone {days} {'day' if days == 1 else 'days'} without a saved update."
        return ''

    def request(self, request: NudgeRequest):
        """Return the recorded selection, including silence and withheld proposals."""
        from services.automation import personality
        from services.mind.moments import IslandNotice, MomentCandidate

        if type(request) is not NudgeRequest:
            raise ValueError('Submit a NudgeRequest.')
        if not _local() or not self.bus.sensor_enabled(Sensor.PUSH):
            return None
        self.reconcile()
        now = self.store.clock.now()
        kind, key = self._target(request.target_task)
        window = _window() if self.policy.ready() else None
        arms = set()
        fact = self._fact(request, now)
        if window is not None and (kind == TASK or self.bus.sensor_enabled(Sensor.ACTIVITY)):
            excluded = {'bet_hook'}
            if not fact:
                excluded.add('evidence')
            if not personality.is_on():
                excluded.add('humour')
            arms = {i for i, arm in enumerate(ARMS) if arm not in excluded}
        chosen = self.ledger.select(self._context(request, now), arms, kind, key, request.offer)
        if chosen is None:
            return None
        if chosen.arm == SILENCE:
            hours = self.policy.settings.policy.quiet_hours
            if self.policy.guard(now)[1] or (hours is not None and hours.contains(now)):
                self.withhold(chosen.id)
            return chosen
        arm = ARMS[chosen.arm]
        line = self.store.random.choice(self.config.templates[arm]).format(
            target=redact(' '.join(request.target_task.label.split())), goal=redact(' '.join(request.goal.split())),
            minutes=self.config.countdown_minutes, fact=fact,
        )
        accepted = self.policy.submit(MomentCandidate(
            f'{FEATURE_PREFIX}{chosen.id}', IslandNotice(line), self.config.urgency, 0, (), 'push',
            f'Thompson sampling selected {arm.replace("_", " ")} for push trial {chosen.id}.',
        ))
        if accepted is None:
            self.withhold(chosen.id)
        self.reconcile()
        return chosen

    def admit(self, db, feature, now) -> str:
        from services.mind import task_followups

        row = self.ledger.pending(db)
        if not self.bus.sensor_enabled(Sensor.PUSH, db=db):
            return 'push learning is off'
        if (row is None or feature != f"{FEATURE_PREFIX}{row['id']}" or row['stage'] != Stage.PLANNED
                or row['proposal'] is not None or row['expires'] <= now.timestamp()):
            return 'no current push request'
        if row['target_kind'] != TASK and not self.bus.sensor_enabled(Sensor.ACTIVITY, db=db):
            return 'foreground feedback is off'
        if row['offer'] is not None:
            offer = task_followups.claimable(db, _offer_token(db, row['offer']), now)
            if offer is None or offer['task_id'] != row['target']:
                return 'the saved task follow-up is no longer available'
        return ''

    def reserve(self, db, now, proposal, speech, mode):
        from services.mind import task_followups

        row = self.ledger.pending(db)
        if row['offer'] is not None:
            token = _offer_token(db, row['offer'])
            task_followups.claim_in(db, token, now)
        db.execute('UPDATE push_trials SET proposal=?,speech=?,mode=? WHERE id=?', (proposal, speech, mode, row['id']))

    def deliverable(self, feature: str) -> bool:
        from services.mind import task_followups

        if not self.bus.sensor_enabled(Sensor.PUSH):
            return False
        with self.store.connection() as db:
            row = self.ledger.pending(db)
            allowed = (row is not None and feature == f"{FEATURE_PREFIX}{row['id']}"
                       and row['stage'] == Stage.PLANNED and self.store.clock.now().timestamp() < row['expires']
                       and (row['target_kind'] == TASK or self.bus.sensor_enabled(Sensor.ACTIVITY, db=db)))
            if allowed and row['offer'] is not None:
                allowed = task_followups.still_submitting(db, _offer_token(db, row['offer']), self.store.clock.now())
        return allowed and _window() is not None

    def withhold(self, ident: int):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.ledger.pending(db)
            if row is not None and row['id'] == ident and row['stage'] in (Stage.PLANNED, Stage.SILENT):
                self.ledger._discard(db, row, Stage.WITHHELD, self.store.clock.now().timestamp(), self._discard_offer)

    @staticmethod
    def _show_offer(db, ident, proposal, now):
        from services.mind import reference_context, task_followups

        expires = now.timestamp() + reference_context.TTL_SECONDS
        task_followups.settle_in(db, _offer_token(db, ident), 'submitted', proposal, now, reference_expires=expires)

    @staticmethod
    def _discard_offer(db, ident):
        db.execute("UPDATE workspace_followups SET state=CASE WHEN state='submitting' THEN 'failed' ELSE 'withheld' END "
                   "WHERE rowid=? AND state IN ('candidate','submitting')", (ident,))

    def reconcile(self):
        self.ledger.reconcile(self._show_offer, self._discard_offer)

    def tick(self):
        stamp = self.store.clock.now().timestamp()
        if stamp < self.next_tick:
            return
        self.next_tick = stamp + self.config.tick_seconds
        self.reconcile()
        with self.store.connection() as db:
            row = self.ledger.pending(db)
        if row is None or row['stage'] not in (Stage.VISIBLE, Stage.SILENT) or row['target_kind'] == TASK:
            return
        window = _window()
        if window is None:
            return
        match = self._matches(window, row['target_kind'], row['target'])
        if match == row['focus_match']:
            return
        if match and row['focus_match'] == 0:
            self.signal(STARTED, expected=row['id'])
        else:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if self.bus.sensor_enabled(Sensor.PUSH, db=db) and self.bus.sensor_enabled(Sensor.ACTIVITY, db=db):
                    db.execute('UPDATE push_trials SET focus_match=? WHERE id=? AND stage IN (2,3)', (int(match), row['id']))

    def signal(self, code: int, *, expected: int | None = None):
        self.reconcile()
        with self.store.connection() as db:
            row = self.ledger.pending(db)
            if (row is None or row['stage'] not in (Stage.VISIBLE, Stage.SILENT)
                    or (expected is not None and row['id'] != expected)
                    or (row['stage'] == Stage.SILENT and code != STARTED)):
                return
            if code != STARTED and db.execute(
                "SELECT 1 FROM foundation_event_log WHERE topic IN (?,?) AND id>? "
                "AND json_extract(payload,'$.proposal_id')!=? LIMIT 1",
                (EventName.MOMENT_SPOKEN, EventName.MOMENT_PRESENTED, row['anchor'], row['proposal']),
            ).fetchone():
                return  # A bare chat reply cannot be attributed after a different moment.
        self.bus.publish(EventName.PUSH_FEEDBACK, PushFeedback(row['id'], code), plugin_id='push')
        self.reconcile()

    def island_feedback(self, proposal: int, action: str) -> bool | None:
        """Plain Island notices use the same feedback controls with Etiquette off."""
        if not _local() or not 0 < proposal < 2**63:
            return False
        self.reconcile()
        stamp = self.store.clock.now().timestamp()
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM push_trials WHERE proposal=?', (proposal,)).fetchone()
            if row is None:
                return None
            if (not self.bus.sensor_enabled(Sensor.PUSH, db=db)
                    or row['stage'] in (Stage.WITHHELD, Stage.CANCELLED)):
                return False
            if row['mode'] != -1:
                return None
            code = {'shown': SHOWN, 'accepted': ACKNOWLEDGED, 'dismissed': DISMISSED, 'snoozed': DISMISSED}.get(action)
            expected = Stage.PLANNED if code == SHOWN else Stage.VISIBLE
            if row['stage'] != expected or code is None or not row['at'] <= stamp <= row['expires']:
                return False
        receipt = self.bus.publish(EventName.PUSH_FEEDBACK, PushFeedback(row['id'], code), plugin_id='push')
        self.reconcile()
        return receipt is not None


def bind(policy: MomentPolicy | None) -> None:
    global _active
    _active = policy.push if policy is not None else None


def local_bandit() -> PushBandit | None:
    return _active if _active is not None and _local() and _active.bus.sensor_enabled(Sensor.PUSH) else None


async def observe_reply(text: str) -> None:
    if _active is None or not _local():
        return
    words = ' '.join(text.strip(' .!?').casefold().split())
    code = ACKNOWLEDGED if words in ACK else DISMISSED if words in STOP else None
    if code is not None:
        try:
            await asyncio.to_thread(_active.signal, code)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.debug('Push acknowledgement unavailable (%s)', type(error).__name__)


def task_progress(path: Path, task: int) -> None:
    """Record an explicit task start from this backend or the native productivity process."""
    if not _local() or type(task) is not int or not 0 < task < 2**63:
        return
    try:
        if _active is not None and _active.store.path == path.resolve():
            store, bus = _active.store, _active.bus
        else:
            config = load_settings()
            if not config.sensors.push or not path.is_file():
                return
            store, bus = StateStore(path), EventBus()
            bus.configure_foundation(store, config.foundation_sensors)
        stamp = store.clock.now().timestamp()
        with store.connection() as db:
            if not bus.sensor_enabled(Sensor.PUSH, db=db) or not available_tables(db):
                return
            row = db.execute('SELECT id FROM push_trials WHERE target_kind=? AND target=? AND stage IN (1,2,3) '
                             'AND at<=? AND expires>=?', (TASK, task, stamp, stamp)).fetchone()
        if row is not None:
            bus.publish(EventName.PUSH_FEEDBACK, PushFeedback(row['id'], STARTED), plugin_id='push')
    except (OSError, ValueError, sqlite3.Error) as error:
        logger.debug('Push task feedback unavailable (%s)', type(error).__name__)


def cli(command: str) -> int:
    if command == 'push-off':
        EventBus().kill_sensor(Sensor.PUSH, store=StateStore(cognition.path))
        print('Push learning is off.')
    elif command == 'push-on':
        if not load_settings().sensors.push:
            print('Enable sensors.push in your local alive configuration first.')
            return 1
        StateStore(cognition.path).set('sensors', Sensor.PUSH.value, True)
        print('Push learning is enabled.')
    elif not cognition.path.is_file():
        print('No push decisions recorded.')
    else:
        store = StateStore(cognition.path)
        print(why(store) if command == 'why-push' else stats(store, load_settings().push))
    return 0
