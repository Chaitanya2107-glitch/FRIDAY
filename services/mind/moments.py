"""Deterministic admission and auditable local delivery for unsolicited moments."""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Annotated
from pydantic import Field
from pydantic.dataclasses import dataclass

from core.alive_config import AlivePreferences, AliveSettings
from core.alive_events import (PAYLOAD, BondBehaviour, Count, EventName, Identifier, MomentProposed,
                               MomentSpoken, OwnerMood, Sensor, UnitScore)
from core.state_store import StateStore
from services.event_bus import EventBus, event_bus
from services.friday_island_server.runtime import island_policy as island_policy
from services.mind.bond import BondLedger, FALLBACK_FEATURE, ROAST_REQUEST_FEATURE, TIER_FEATURE
from services.mind.cognition import Cognition, cognition, redact
from services.mind.etiquette import DesktopInputs, Etiquette, NAMESPACE, explain_assessment
from services.mind.etiquette_settings import EtiquetteSettings, load_settings as load_etiquette
from services.mind.jokes import FEATURE as JOKE_FEATURE, JokeEngine
from services.mind import landmarks
from services.mind.life_state import REASONS
from services.mind.owner_state import OwnerContext
from services.mind.push import FEATURE_PREFIX as PUSH_PREFIX, PushBandit
from services.mind.speech_budget import SpeechBudget, digest
from services.remote.context import remote_origin

if TYPE_CHECKING:
    from services.mind.bond_settings import BondSettings
    from services.mind.emotional_residue import EmotionalResidue
logger = logging.getLogger(__name__)
Line = Annotated[str, Field(min_length=1, max_length=4000, pattern=r'\S')]
TYPING_GUARD = 'you are typing'
CALL_GUARD = 'another app is using the microphone'
TEMPORARY_GUARDS = {TYPING_GUARD, CALL_GUARD, 'desktop display is suppressed',
                    'exam mode', 'focus', 'gaming mode or activity is active'}
PRESENTATION_KINDS = ('', 'etiquette_glow', 'etiquette_peek', 'etiquette_expanded')
LOCAL_NOTICES = (Sensor.DREAM, Sensor.ODDS, Sensor.LANDMARKS, Sensor.BODY_DOUBLE, Sensor.ROUTINE,
                 Sensor.WAGERS, Sensor.WORLD_STATE, Sensor.MILESTONES)

@dataclass(frozen=True, config=PAYLOAD)
class IslandNotice:
    text: Line


@dataclass(frozen=True, config=PAYLOAD)
class MomentCandidate:
    """Feature-authored wording is ephemeral. Explanations use minimized local evidence."""
    feature: Identifier
    text_or_action: Line | IslandNotice
    urgency: UnitScore
    intimacy_level: Count
    mood_tags: tuple[OwnerMood, ...]
    cooldown_key: Identifier
    explanation: Annotated[str, Field(min_length=1, max_length=500, pattern=r'\S')]
    bond_behaviour: BondBehaviour | None = None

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
        bond_settings: BondSettings | None = None,
        present: Callable[[int, int, str, float, float], bool] | None = None,
        present_push: Callable[[int, int, str, float, float], bool] | None = None,
        present_local: Callable[[str, int, int, str, float, float | None], bool] | None = None,
        etiquette_settings: EtiquetteSettings | None = None,
        etiquette_inputs: Callable[[datetime], DesktopInputs] | None = None,
    ):
        self.store, self.bus, self.settings = store, bus, settings
        self.deliver, self.ready, self.guard = deliver, ready, guard
        self.residue: EmotionalResidue | None = None
        self.speech = speech if speech is not None else SpeechBudget(Cognition(store.path))
        if self.speech.store.path.resolve() != store.path:
            raise ValueError('Moments and the shared speech budget must use the same SQLite database.')
        self.bus.configure_foundation(store, settings.foundation_sensors)
        self.owner = OwnerContext(store, bus, settings.owner)
        self.jokes = JokeEngine(self) if self.bus.sensor_enabled(Sensor.JOKES) else None
        self.push = PushBandit(self) if settings.sensors.push else None
        self.present = present
        self.present_push = present_push
        self.present_local = present_local
        self.etiquette: Etiquette | None = None
        if self.bus.sensor_enabled(Sensor.ETIQUETTE):
            try:
                self.etiquette = Etiquette(store, bus, etiquette_settings or load_etiquette(), etiquette_inputs)
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.warning('Interruption etiquette startup unavailable (%s)', type(error).__name__)
        self.bond: BondLedger | None = None
        if self.bus.sensor_enabled(Sensor.BOND):
            from services.mind.bond_settings import load_settings as load_bond

            try:
                self.bond = BondLedger(store, bus, bond_settings if bond_settings is not None else load_bond())
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.warning('Bond Ledger startup unavailable (%s)', type(error).__name__)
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

    def preferences(self, *, db=None) -> AlivePreferences:
        defaults = self.settings.policy.preferences
        saved = self.store.get('alive', 'preferences', None, db=db)
        return AlivePreferences.model_validate(saved) if saved is not None else defaults

    def save_preferences(self, value: str) -> AlivePreferences:
        prefs = AlivePreferences.model_validate_json(value)
        self.store.set('alive', 'preferences', prefs.model_dump())
        return prefs

    def submit(self, *candidates: MomentCandidate, residue_claim: int | None = None,
               _deferred: int | None = None) -> MomentCandidate | None:
        """Evaluate a batch and release at most one moment. Delivery happens after admission commits."""
        from services.automation.intent import remote_request

        if not candidates or remote_origin.get() or remote_request.get():
            return None
        if any(type(candidate) is not MomentCandidate for candidate in candidates):
            raise ValueError('Submit MomentCandidate instances.')
        if any(candidate.feature == FALLBACK_FEATURE for candidate in candidates):
            raise ValueError('Moments owns the neutral style fallback.')
        if any(c.feature == JOKE_FEATURE and c.bond_behaviour != JOKE_FEATURE for c in candidates):
            raise ValueError('Callbacks require the inside-joke Bond permission.')
        if any(c.feature == Sensor.ROUTINE and c.bond_behaviour not in {'unprompted_checkins', 'late_night_concern'}
               for c in candidates):
            raise ValueError('Routine check-ins require Bond care permission.')
        now = self.store.clock.now()
        stamp = now.timestamp()
        etiquette = self.etiquette
        inputs = etiquette.observe(now) if etiquette is not None else None
        fallback = None
        fallback_rules = self.bond.settings.fallback if self.bond is not None else None
        if (fallback_rules is not None and any(c.intimacy_level and c.feature not in (TIER_FEATURE, *LOCAL_NOTICES) for c in candidates)
                and self.bus.sensor_enabled(Sensor.BOND)
                and self.store.random.random() < self.preferences().chance(fallback_rules.probability)):
            fallback = len(candidates)
            candidates += (MomentCandidate(FALLBACK_FEATURE, IslandNotice(fallback_rules.line), fallback_rules.urgency,
                                          0, (), FALLBACK_FEATURE, 'A neutral style cue replaced a higher-tier proposal.'),)
        lines = [redact(candidate.text) for candidate in candidates]
        proposals = []
        for candidate, line in zip(candidates, lines, strict=True):
            payload = MomentProposed(candidate.feature, candidate.urgency, candidate.intimacy_level, candidate.mood_tags,
                                     candidate.cooldown_key, 'text' if isinstance(candidate.text_or_action, str) else 'notice', digest(line))
            fence = (lambda db: landmarks.require(self, db, candidate.cooldown_key)) if candidate.feature == Sensor.LANDMARKS else None
            try:
                proposal = self.bus.publish(EventName.MOMENT_PROPOSED, payload, before_commit=fence)
            except LookupError:
                return None
            if proposal is None:
                raise RuntimeError('The durable moments event bus is unavailable.')
            proposals.append(proposal['log_id'])
        context, interruption = self.guard(now)
        from services.phone_signals.context import FEATURES as PHONE_FEATURES, local_source as phone_source
        phone_off = any(c.feature in PHONE_FEATURES for c in candidates) and phone_source() is None
        hours = self.settings.policy.quiet_hours
        quiet = 'configured quiet hours' if hours is not None and hours.contains(now) else ''
        connected = self.ready()
        if not connected:
            interruption = interruption or 'no authenticated Island connection'
        with etiquette.lock if etiquette is not None else nullcontext(), self.speech.admission() as db:
            batch = db.execute('SELECT COALESCE(MAX(batch_id),0)+1 FROM moment_decisions').fetchone()[0]
            preferences = self.preferences(db=db)
            availability = self.speech.availability(db, now, context,
                                                    daily_limit=self.settings.policy.daily_limit,
                                                    preferences=preferences)
            if inputs is not None and not self.bus.sensor_enabled(Sensor.ETIQUETTE, db=db):
                inputs = None
            needs_bond = (inputs is not None or fallback is not None or
                          any(c.intimacy_level or c.bond_behaviour or c.feature == TIER_FEATURE for c in candidates))
            profile = self.bond.profile(db=db, now=now) if needs_bond and self.bond is not None else None
            tier = profile.tier if profile is not None else 0
            owner = self.owner.snapshot(now, db=db) if inputs is not None else None
            hurt = self.residue.hurt(db, stamp) if owner is not None and self.residue is not None else 0.
            residue_feature = None
            if self.residue is not None:
                from services.mind.emotional_residue import SOURCE

                residue_feature = SOURCE
                residue_on = self.bus.sensor_enabled(Sensor.RESIDUE, db=db)
                residue_hold = residue_on and self.residue.holding(db, stamp)
                current_claim = residue_on and self.residue.use_claim(db, residue_claim)
            receipts = []
            modes, defer = [], []
            for index, candidate in enumerate(candidates):
                last = db.execute('SELECT MAX(at) FROM moment_decisions WHERE cooldown_key=? AND speech_id IS NOT NULL',
                                  (candidate.cooldown_key,)).fetchone()[0]
                cooldown = self.settings.policy.cooldown_seconds
                if index == fallback:
                    cooldown = max(cooldown, fallback_rules.cooldown_hours * 3600)
                remaining = max(0, last + cooldown - stamp) if last is not None else 0
                filters = {'quiet_hours': quiet, 'interruption': interruption,
                           'cooldown': f'cooldown ({remaining:.0f} seconds remaining)' if remaining else '',
                           'speech_budget': availability['budget_reason']}
                if preferences.quiet_day:
                    filters['quiet_day'] = 'quiet day is on'
                if phone_off and candidate.feature in PHONE_FEATURES:
                    filters['phone_context'] = 'phone context is disabled'
                if candidate.feature == JOKE_FEATURE:
                    filters['callback'] = (self.jokes.admit(db, now, candidate.cooldown_key) if self.jokes is not None
                                           else 'callback collection is disabled')
                push = candidate.feature.startswith(PUSH_PREFIX)
                if push:
                    filters['push'] = self.push.admit(db, candidate.feature, now) if self.push else 'push learning is off'
                dream = candidate.feature == Sensor.DREAM
                local_notice = candidate.feature in LOCAL_NOTICES
                if local_notice and not self.bus.sensor_enabled(Sensor(candidate.feature), db=db):
                    filters[candidate.feature] = f'{candidate.feature.capitalize()} is off'
                if inputs is None and (candidate.feature in (Sensor.ROUTINE, Sensor.WAGERS, Sensor.WORLD_STATE, Sensor.MILESTONES) or
                        candidate.feature == Sensor.BODY_DOUBLE and candidate.cooldown_key == 'body_double.stall'):
                    filters['etiquette'] = 'Interruption etiquette is off'
                if candidate.feature == Sensor.WAGERS and candidate.bond_behaviour != 'wagers':
                    filters['bond_behaviour'] = 'Wagers require Bond permission'
                if candidate.feature == Sensor.WORLD_STATE:
                    from services.mind.world_state import daily_delivery

                    if not candidate.intimacy_level:
                        filters['bond'] = 'World notices require Bond permission'
                    if inputs is not None and daily_delivery(db, candidate.cooldown_key):
                        filters['world'] = 'This world notice was already offered today'
                if candidate.feature == Sensor.MILESTONES and inputs is not None:
                    from services.mind.milestones import admission

                    filters['milestone_receipt'] = admission(db, candidate.cooldown_key, stamp)
                if candidate.feature == Sensor.LANDMARKS and not landmarks.valid(self, db, candidate.cooldown_key):
                    filters['landmarks'] = 'the landmark is unavailable'
                if residue_feature is not None:
                    if candidate.feature == residue_feature and not residue_on:
                        filters['residue'] = 'interaction residue is disabled'
                    elif candidate.feature == residue_feature and not current_claim:
                        filters['residue'] = 'a newer interaction superseded the residue moment'
                    elif candidate.feature != residue_feature and residue_hold:
                        filters['residue'] = 'waiting after a recent interaction'
                receipt = {'explanation': redact(candidate.explanation), 'filters': filters, 'budget': availability,
                           'preferences': preferences.model_dump(), 'context': context}
                level = candidate.intimacy_level
                if (preferences.intimacy < 1 and (level or candidate.bond_behaviour)
                        and max(1, level) > preferences.intimacy * (len(self.bond.settings.tiers) - 1 if self.bond else 1)):
                    filters['intimacy'] = 'above the selected intimacy level'
                if level or candidate.bond_behaviour or index == fallback:
                    receipt['bond'] = {'tier': profile.tier if profile is not None else 0, 'requested_level': level,
                                       'scores': profile.scores if profile is not None else {},
                                       'behaviour': candidate.bond_behaviour}
                if level and (self.bond is None or not self.bond.allows('moment', level, profile=profile)):
                    filters['bond'] = ('Bond Ledger is off' if self.bond is None else self.bond.reason('moment', level, profile))
                elif candidate.feature == TIER_FEATURE and (profile is None or not profile.enabled or level != profile.tier):
                    filters['bond'] = 'reply style tier changed before the notice'
                elif candidate.feature == ROAST_REQUEST_FEATURE:
                    filters['style_request'] = 'the requested roast already received a direct reply'
                if candidate.bond_behaviour:
                    required = max(1, level)
                    if self.bond is None or not self.bond.allows(candidate.bond_behaviour, required, profile=profile):
                        filters['bond_behaviour'] = ('Bond Ledger is off' if self.bond is None else
                                                     self.bond.reason(candidate.bond_behaviour, required, profile))
                display_level = 0
                if owner is not None:
                    assessment = etiquette.assess(db, now, inputs, tier=tier, urgency=candidate.urgency,
                                                  flow=owner.flow, mood=owner.mood_guess, hurt=hurt)
                    receipt['etiquette'] = asdict(assessment)
                    display_level = assessment.level
                    if connected and interruption == TYPING_GUARD and (
                            display_level <= 1 or assessment.break_reason == 'window switch after recent input'):
                        filters['interruption'] = ''
                        receipt['legacy_typing_guard'] = interruption
                    if connected and inputs.call and interruption == CALL_GUARD and assessment.urgency == 'critical':
                        filters['interruption'] = ''
                        receipt['critical_exception'] = CALL_GUARD
                    if not display_level:
                        filters['etiquette'] = ('waiting for a natural break' if assessment.urgency == 'low' and not assessment.break_reason
                                                else f'{assessment.state} state and receptiveness require silence')
                    if assessment.remaining:
                        filters['etiquette_cooldown'] = f'adaptive cooldown ({assessment.remaining:.0f} seconds remaining)'
                    if not connected:
                        filters['island'] = 'no authenticated Island connection'
                    if (candidate.feature == JOKE_FEATURE or push or local_notice) and display_level == 1:
                        filters['text_display'] = 'receptiveness permits only a glow'
                    if dream and display_level == 2 and len(lines[index]) > etiquette.settings.peek_characters:
                        filters['text_display'] = 'the full dream and report need a longer notice'
                    if candidate.feature == Sensor.WAGERS and display_level == 2 and len(lines[index]) > etiquette.settings.peek_characters:
                        filters['text_display'] = 'the full wager needs a longer notice'
                    if candidate.feature == Sensor.MILESTONES and display_level == 2 and len(lines[index]) > etiquette.settings.peek_characters:
                        filters['text_display'] = 'the full milestone needs a longer notice'
                    waiting_for_return = (candidate.feature == 'phone_returning' and
                                          filters['interruption'] == REASONS['owner_away'])
                    if (_deferred is None and index != fallback and not (push or local_notice) and candidate.feature not in (residue_feature, JOKE_FEATURE)
                            and assessment.urgency == 'low' and any(filters.values()) and not inputs.private
                            and assessment.state != 'sleep' and not any(value for key, value in filters.items()
                                                                       if key not in {'interruption', 'etiquette', 'etiquette_cooldown'})
                            and (not filters['interruption'] or filters['interruption'] in TEMPORARY_GUARDS or waiting_for_return)):
                        defer.append(index)
                elif _deferred is not None:
                    filters['etiquette'] = 'interruption etiquette was disabled before release'
                if _deferred is not None:
                    receipt['queued_proposal_id'] = _deferred
                modes.append(display_level)
                receipts.append(receipt)
            eligible = [i for i, receipt in enumerate(receipts) if i != fallback and not any(receipt['filters'].values())]
            if fallback is not None:
                alternative = receipts[fallback]
                replaces = next((i for i in range(fallback) if profile.enabled and not profile.restraint
                                 and candidates[i].feature not in (TIER_FEATURE, *LOCAL_NOTICES) and candidates[i].intimacy_level > profile.tier
                                 and [key for key, value in receipts[i]['filters'].items() if value] == ['bond']), None)
                if replaces is not None and not eligible:
                    alternative['replaces_proposal_id'] = proposals[replaces]
                    if not any(alternative['filters'].values()):
                        eligible.append(fallback)
                else:
                    alternative['filters']['style_fallback'] = 'no otherwise eligible higher-tier proposal to replace'
            # Submission order breaks urgency ties deterministically.
            winner = max(eligible, key=lambda i: candidates[i].urgency, default=None)
            speech_id = None
            visible_until = None
            plain_push = False
            if winner is not None:
                evidence = {'proposal_id': proposals[winner]}
                mode = modes[winner]
                if mode:
                    evidence['level'] = mode
                if mode == 2 and len(lines[winner]) > etiquette.settings.peek_characters:
                    lines[winner] = lines[winner][:etiquette.settings.peek_characters - 1].rstrip() + '…'
                if 'replaces_proposal_id' in receipts[winner]:
                    evidence['replaces_proposal_id'] = receipts[winner]['replaces_proposal_id']
                checkin = candidates[winner].bond_behaviour in {'unprompted_checkins', 'late_night_concern'}
                speech_id = self.speech.reserve(
                    db, now, PRESENTATION_KINDS[mode] or 'moment', lines[winner],
                    context=context if checkin and not mode else '', mood='not assessed', availability=availability,
                    reason=receipts[winner]['explanation'], evidence=evidence,
                    source=f'moment:{proposals[winner]}',
                )
                if speech_id is None:
                    receipts[winner]['filters']['speech_budget'] = 'shared speech reservation declined'
                    eligible.remove(winner)
                    winner = None
                elif mode:
                    visible_until = etiquette.reserve(db, proposals[winner], mode, now)
                if speech_id is not None and candidates[winner].feature == JOKE_FEATURE:
                    self.jokes.reserve(db, candidates[winner].cooldown_key, proposals[winner], speech_id, mode)
                if speech_id is not None and candidates[winner].feature.startswith(PUSH_PREFIX):
                    plain_push = mode == 0 and self.present_push is not None
                    self.push.reserve(db, now, proposals[winner], speech_id, -1 if plain_push else mode)
            for i, (proposal, candidate, receipt) in enumerate(zip(proposals, candidates, receipts, strict=True)):
                if candidate.feature == Sensor.LANDMARKS and not db.execute(
                        'SELECT 1 FROM foundation_event_log WHERE id=?', (proposal,)).fetchone():
                    continue
                result = 'admitted' if i == winner else 'lower priority' if i in eligible else 'withheld'
                if i in defer:
                    if etiquette.enqueue(db, proposal, candidate.cooldown_key, stamp):
                        result = 'queued'
                    else:
                        receipt['filters']['queue'] = 'queue full or a similar proposal is already waiting'
                db.execute('INSERT INTO moment_decisions VALUES(?,?,?,?,?,?,?,?)',
                           (proposal, batch, stamp, candidate.cooldown_key, candidate.urgency, result,
                            json.dumps(receipt, ensure_ascii=False), speech_id if i == winner else None))
                if result == 'queued':
                    etiquette.pending[proposal] = candidate
        if winner is None:
            return None
        candidate = candidates[winner]
        try:
            if candidate.feature == JOKE_FEATURE and not self.jokes.deliverable(candidate.cooldown_key):
                accepted = False
            elif candidate.feature.startswith(PUSH_PREFIX) and not self.push.deliverable(candidate.feature):
                accepted = False
            elif candidate.feature in LOCAL_NOTICES and not self.bus.sensor_enabled(Sensor(candidate.feature)):
                accepted = False
            elif candidate.feature in LOCAL_NOTICES and self.present_local is not None:
                accepted = ((not mode or self.bus.sensor_enabled(Sensor.ETIQUETTE))
                            and self.present_local(candidate.feature, proposals[winner], mode,
                                                   lines[winner], stamp, visible_until) is True)
            elif candidate.feature.startswith(PUSH_PREFIX) and self.present_push is not None:
                until = visible_until if visible_until is not None else stamp + self.settings.push.presentation_seconds
                accepted = ((not mode or self.bus.sensor_enabled(Sensor.ETIQUETTE))
                            and self.present_push(proposals[winner], mode, lines[winner], stamp, until) is True)
            elif visible_until is None:
                accepted = self.deliver(lines[winner], stamp) is True
            else:
                level = modes[winner]
                accepted = (self.present is not None and self.bus.sensor_enabled(Sensor.ETIQUETTE)
                            and self.present(proposals[winner], level, lines[winner] if level > 1 else '',
                                             stamp, visible_until) is True)
        except Exception as error:
            logger.warning('Island moment delivery failed (%s)', type(error).__name__)
            accepted = False
        if plain_push:
            self.speech.finish(speech_id, accepted)
            return candidate if accepted else None
        if visible_until is not None:
            self.speech.finish(speech_id, accepted)
            if not accepted:
                etiquette.fail(proposals[winner])
            return candidate if accepted else None
        if not accepted:
            self.speech.finish(speech_id, False)
            return None

        def finish(db):
            if candidate.feature == Sensor.LANDMARKS:
                landmarks.require(self, db, candidate.cooldown_key)
            self.speech.finish_in(db, speech_id, True)

        try:
            self.bus.publish(EventName.MOMENT_SPOKEN, MomentSpoken(proposals[winner], speech_id, candidate.feature), before_commit=finish)
        except LookupError:
            self.speech.finish(speech_id, False)
            return None
        return candidate

    def tick_etiquette(self) -> MomentCandidate | None:
        etiquette = self.etiquette
        if etiquette is None:
            return None
        now = self.store.clock.now()
        stamp = now.timestamp()
        with etiquette.lock:
            if stamp < etiquette.next_status:
                return None
            etiquette.next_status = stamp + etiquette.settings.status_interval_seconds
            inputs = etiquette.observe(now)
            if inputs is None:
                with self.store.connection() as db:
                    etiquette.disable_pending(db, stamp)
                return None
            hours = self.settings.policy.quiet_hours
            can_release = bool(etiquette.pending and self.ready() and (hours is None or not hours.contains(now))
                               and self.guard(now)[1] in {'', TYPING_GUARD})
            deferred = None
            with self.speech.admission() as db:
                if not self.bus.sensor_enabled(Sensor.ETIQUETTE, db=db):
                    etiquette.disable_pending(db, stamp)
                    return None
                feedback = etiquette.expire_deliveries(db, stamp)
                etiquette.expire_queue(db, stamp)
                owner = self.owner.snapshot(now, db=db)
                tier = self.bond.profile(db=db, now=now).tier if self.bond is not None else 0
                signals = {'flow': owner.flow, 'mood': owner.mood_guess,
                           'hurt': self.residue.hurt(db, stamp) if self.residue is not None else 0.}
                assessment = etiquette.assess(db, now, inputs, tier=tier, urgency=etiquette.settings.urgency.low_below, **signals)
                if can_release and assessment.break_reason and not assessment.remaining:
                    if etiquette.assess(db, now, inputs, tier=tier, urgency=0., **signals).level:
                        deferred = etiquette.take(db, stamp)
                gap, remaining = etiquette.cooldown(db, stamp)
                self.store.set(NAMESPACE, 'status', {'assessment': asdict(assessment), 'at': stamp, 'gap': gap['gap'],
                                                     'ready_at': stamp + remaining, 'pending': len(etiquette.pending)}, db=db)
        for event in feedback:
            etiquette.publish_delivery(event)
        return self.submit(deferred[1], _deferred=deferred[0]) if deferred is not None else None

    def why_last(self) -> str:
        return why_last(self.store)


def why_last(store: StateStore | None = None) -> str:
    """Explain the latest decision batch, including every withheld candidate."""
    from services.mind.emotional_residue import explain_last

    if store is None:
        if not cognition.path.is_file():
            return 'No moment decisions recorded.'
        store = StateStore(cognition.path)
    residue = explain_last(store)
    with store.connection() as db:
        if db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                      "AND name IN ('moment_decisions','speech_decisions')").fetchone()[0] != 2:
            return residue or 'No moment decisions recorded.'
        rows = db.execute("""
            SELECT d.*, e.payload, s.decision AS delivery
            FROM moment_decisions d JOIN foundation_event_log e ON e.id=d.proposal_id
            LEFT JOIN speech_decisions s ON s.id=d.speech_id
            WHERE d.batch_id=(SELECT MAX(batch_id) FROM moment_decisions)
            ORDER BY d.proposal_id
        """).fetchall()
    if not rows:
        return residue or 'No moment decisions recorded.'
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
            + (' ' + explain_assessment(receipt['etiquette']) if 'etiquette' in receipt else '')
        )
    return '\n'.join([*summary, residue] if residue else summary)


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
