"""Deterministic admission and auditable local delivery for unsolicited moments."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from pydantic import Field
from pydantic.dataclasses import dataclass

from core.alive_config import AliveSettings, load_settings
from core.alive_events import (
    PAYLOAD,
    Count,
    EventName,
    Identifier,
    MomentProposed,
    MomentSpoken,
    OwnerMood,
    Sensor,
    UnitScore,
)
from core.state_store import StateStore
from services.event_bus import EventBus, event_bus
from services.mind.cognition import Cognition, cognition, redact
from services.mind.owner_state import OwnerContext
from services.mind.speech_budget import SpeechBudget, budget, digest
from services.remote.context import remote_origin

logger = logging.getLogger(__name__)
Line = Annotated[str, Field(min_length=1, max_length=4000, pattern=r'\S')]


@dataclass(frozen=True, config=PAYLOAD)
class IslandNotice:
    text: Line


@dataclass(frozen=True, config=PAYLOAD)
class MomentCandidate:
    """The wording and explanation are feature-authored and contain no owner data."""
    feature: Identifier
    text_or_action: Line | IslandNotice
    urgency: UnitScore
    intimacy_level: Count
    mood_tags: tuple[OwnerMood, ...]
    cooldown_key: Identifier
    explanation: Annotated[str, Field(min_length=1, max_length=500, pattern=r'\S')]

    @property
    def text(self) -> str:
        return self.text_or_action.text if isinstance(self.text_or_action, IslandNotice) else self.text_or_action


def existing_guard(now: datetime) -> tuple[str, str]:
    """Keep the established focus, attention and quiet checks on the offline path."""
    from services.desktop_visibility import suppressed
    from services.mind import cognition_context, life_state, speech_budget
    from services.presence.engine import engine

    try:
        context, _, guard = speech_budget.current(now, include_mood=False)
        if guard:
            return context, guard
        if suppressed():
            return context, 'desktop display is suppressed'
        # Island already refreshes presence. Read that result without publishing another phone event.
        with engine.lock:
            presence = dict(engine.value or {'state': 'away', 'confidence': 0})
        behavior = life_state.current(now, live=cognition_context.live_state(now=now, include_mood=False),
                                      presence=presence)
        if behavior.get('can_initiate'):
            return context, ''
        blocks = behavior.get('interruption_blocks', ())
        return context, ', '.join(life_state.REASONS.get(block, block.replace('_', ' ')) for block in blocks) or 'attention unavailable'
    except Exception as error:
        logger.warning('Moment interruption state unavailable (%s)', type(error).__name__)
        return 'unknown|normal|unknown', 'interruption state unavailable'


class MomentPolicy:
    def __init__(
        self, store: StateStore, bus: EventBus, settings: AliveSettings, *,
        deliver: Callable[[str, float], bool],
        ready: Callable[[], bool] = lambda: True,
        guard: Callable[[datetime], tuple[str, str]] = existing_guard,
        speech: SpeechBudget | None = None,
    ):
        self.store, self.bus, self.settings = store, bus, settings
        self.deliver, self.ready, self.guard = deliver, ready, guard
        self.speech = speech if speech is not None else SpeechBudget(Cognition(store.path))
        if self.speech.store.path.resolve() != store.path:
            raise ValueError('Moments and the shared speech budget must use the same SQLite database.')
        self.bus.configure_foundation(store, settings.sensors)
        self.owner = OwnerContext(store, bus, settings.owner)
        store.migrate("""
            CREATE TABLE IF NOT EXISTS moment_decisions (
                proposal_id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, at REAL NOT NULL,
                cooldown_key TEXT NOT NULL, score REAL NOT NULL, result TEXT NOT NULL,
                receipt TEXT NOT NULL, speech_id INTEGER
            );
            CREATE INDEX IF NOT EXISTS moment_decision_batch ON moment_decisions(batch_id, proposal_id);
            CREATE INDEX IF NOT EXISTS moment_decision_cooldown ON moment_decisions(cooldown_key, at)
                WHERE speech_id IS NOT NULL;
        """)

    def submit(self, *candidates: MomentCandidate) -> MomentCandidate | None:
        """Evaluate a batch and release at most one moment. Delivery happens after admission commits."""
        from services.automation.intent import remote_request

        if not candidates or remote_origin.get() or remote_request.get():
            return None
        if any(type(candidate) is not MomentCandidate for candidate in candidates):
            raise ValueError('Submit MomentCandidate instances.')

        now = self.store.clock.now()
        stamp = now.timestamp()
        lines = [redact(candidate.text) for candidate in candidates]
        proposals = []
        for candidate, line in zip(candidates, lines, strict=True):
            proposal = self.bus.publish(EventName.MOMENT_PROPOSED, MomentProposed(
                candidate.feature, candidate.urgency, candidate.intimacy_level, candidate.mood_tags,
                candidate.cooldown_key, 'text' if isinstance(candidate.text_or_action, str) else 'notice',
                digest(line),
            ))
            if proposal is None:
                raise RuntimeError('The durable moments event bus is unavailable.')
            proposals.append(proposal['log_id'])

        context, interruption = self.guard(now)
        hours = self.settings.policy.quiet_hours
        quiet = 'configured quiet hours' if hours is not None and hours.contains(now) else ''
        if not self.ready():
            interruption = interruption or 'no authenticated Island connection'

        with self.speech.admission() as db:
            batch = db.execute('SELECT COALESCE(MAX(batch_id),0)+1 FROM moment_decisions').fetchone()[0]
            availability = self.speech.availability(db, now, context, daily_limit=self.settings.policy.daily_limit)
            receipts = []
            for candidate in candidates:
                last = db.execute('SELECT MAX(at) FROM moment_decisions WHERE cooldown_key=? AND speech_id IS NOT NULL',
                                  (candidate.cooldown_key,)).fetchone()[0]
                remaining = max(0, last + self.settings.policy.cooldown_seconds - stamp) if last is not None else 0
                filters = {'quiet_hours': quiet, 'interruption': interruption,
                           'cooldown': f'cooldown ({remaining:.0f} seconds remaining)' if remaining else '',
                           'speech_budget': availability['budget_reason']}
                # P3 Bond tier and P6 etiquette will add filters here before ranking.
                receipts.append({'explanation': redact(candidate.explanation), 'filters': filters, 'budget': availability})
            eligible = [i for i, receipt in enumerate(receipts) if not any(receipt['filters'].values())]
            # Submission order breaks urgency ties deterministically.
            winner = max(eligible, key=lambda i: candidates[i].urgency, default=None)
            speech_id = None
            if winner is not None:
                speech_id = self.speech.reserve(
                    db, now, 'moment', lines[winner], context='', mood='not assessed', availability=availability,
                    reason=receipts[winner]['explanation'], evidence={'proposal_id': proposals[winner]},
                    source=f'moment:{proposals[winner]}',
                )
                if speech_id is None:
                    receipts[winner]['filters']['speech_budget'] = 'shared speech reservation declined'
                    eligible.remove(winner)
                    winner = None
            for i, (proposal, candidate, receipt) in enumerate(zip(proposals, candidates, receipts, strict=True)):
                result = 'admitted' if i == winner else 'lower priority' if i in eligible else 'withheld'
                db.execute('INSERT INTO moment_decisions VALUES(?,?,?,?,?,?,?,?)',
                           (proposal, batch, stamp, candidate.cooldown_key, candidate.urgency, result,
                            json.dumps(receipt, ensure_ascii=False), speech_id if i == winner else None))

        if winner is None:
            return None
        candidate = candidates[winner]
        try:
            accepted = self.deliver(lines[winner], stamp) is True
        except Exception as error:
            logger.warning('Island moment delivery failed (%s)', type(error).__name__)
            accepted = False
        if accepted:
            self.bus.publish(EventName.MOMENT_SPOKEN, MomentSpoken(proposals[winner], speech_id, candidate.feature),
                             before_commit=lambda db: self.speech.finish_in(db, speech_id, True))
            return candidate
        self.speech.finish(speech_id, False)
        return None

    def why_last(self) -> str:
        return why_last(self.store)


def why_last(store: StateStore | None = None) -> str:
    """Explain the latest decision batch, including every withheld candidate."""
    if store is None:
        if not cognition.path.is_file():
            return 'No moment decisions recorded.'
        store = StateStore(cognition.path)
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='moment_decisions'").fetchone():
            return 'No moment decisions recorded.'
        rows = db.execute("""
            SELECT d.*, e.payload, s.decision AS delivery
            FROM moment_decisions d JOIN foundation_event_log e ON e.id=d.proposal_id
            LEFT JOIN speech_decisions s ON s.id=d.speech_id
            WHERE d.batch_id=(SELECT MAX(batch_id) FROM moment_decisions)
            ORDER BY d.proposal_id
        """).fetchall()
    if not rows:
        return 'No moment decisions recorded.'
    summary = []
    for row in rows:
        proposal, receipt = json.loads(row['payload']), json.loads(row['receipt'])
        outcome = {'submitted': 'sent to Island', 'failed': 'Island delivery failed',
                   'reserved': 'admitted, delivery unconfirmed'}.get(row['delivery'], row['result'])
        reasons = ', '.join(reason for reason in receipt['filters'].values() if reason)
        speaking = receipt['budget']
        summary.append(
            f"{proposal['feature']} {proposal['output_kind']} (urgency {row['score']:.2f}) was {outcome}. "
            f"{receipt['explanation']} "
            + (f"Blocked by {reasons}. " if reasons else "")
            + f"Daily speaking budget before this batch was {speaking['used']}/{speaking['limit']}."
        )
    return '\n'.join(summary)


class Demo:
    def __init__(self, policy: MomentPolicy):
        self.policy, self.store = policy, policy.store

    def tick(self) -> MomentCandidate | None:
        settings = self.policy.settings.demo
        if not settings.enabled:
            return None
        stamp = self.store.clock.now().timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            due = self.store.get('demo', 'next_proposal_at', db=db)
            if due is None or stamp >= due:
                self.store.set('demo', 'next_proposal_at', stamp + settings.interval_minutes * 60, db=db)
            if due is None or stamp < due:
                return None
        return self.policy.submit(MomentCandidate(
            feature='demo', text_or_action='The offline moments demo reached Island.', urgency=0,
            intimacy_level=0, mood_tags=(), cooldown_key='demo', explanation='The configured demo interval elapsed.',
        ))


def island_policy(*, store: StateStore | None = None, bus: EventBus = event_bus,
                  settings: AliveSettings | None = None) -> MomentPolicy:
    from services.desktop_visibility import suppressed
    from services.friday_island_server import events
    from services.mind.care_safeguard import active as care_paused
    from services.quiet_mode import suppresses

    def deliver(text: str, stamp: float) -> bool:
        if suppresses() or suppressed() or care_paused(stamp):
            return False
        # Transient notices stay on Island, out of conversation history and phone mirroring.
        return events.publish('notification', text, transient=True, at=stamp, require_listener=True)

    config = settings if settings is not None else load_settings()
    local_store = store if store is not None else StateStore(cognition.path)
    shared_budget = budget if store is None else None
    return MomentPolicy(local_store, bus, config,
                        deliver=deliver, ready=events.live_connected, speech=shared_budget)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Offline FRIDAY moments.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('why_last', help='Explain the latest moment decision')
    kill = commands.add_parser('kill_sensor', help='Persistently disable a foundation sensor')
    kill.add_argument('sensor', type=Sensor, choices=list(Sensor))
    args = parser.parse_args()
    if args.command == 'kill_sensor':
        event_bus.kill_sensor(args.sensor, store=StateStore(cognition.path))
        print(f'Collection disabled for {args.sensor}.')
    else:
        print(why_last())
