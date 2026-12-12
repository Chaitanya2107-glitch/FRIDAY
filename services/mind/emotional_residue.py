"""Classify explicit local interactions and replay their decaying affect from SQLite."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import yaml
from pydantic import Field, model_validator

from core.alive_config import Settings
from core.alive_events import EventName, Identifier, ResidueChanged, Sensor, UnitScore
from core.logger import logger
from plugins.mood.rules import MOODS

if TYPE_CHECKING:
    from core.state_store import StateStore
    from services.mind.moments import MomentPolicy

SOURCE = 'emotional-residue'
DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'config' / 'emotional_residue.yaml'
NEGATIVE = {'rudeness', 'dismissal', 'being_ignored'}
SOCIAL = NEGATIVE | {'apology'}
Sensitivity = Literal['low', 'normal', 'high']
TextKind = Literal['rudeness', 'dismissal', 'apology', 'thanks', 'praise', 'affection']
Positive = Annotated[float, Field(gt=0)]
Nonnegative = Annotated[float, Field(ge=0)]
Signed = Annotated[float, Field(ge=-1, le=1)]
Gains = Annotated[list[Signed], Field(min_length=3, max_length=3)]
Count = Annotated[int, Field(gt=0)]
Line = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]
PARTS = re.compile(r'([^,.;!?\n]+)([,.;!?\n]*)')


class ChargeRule(Settings):
    magnitude: Signed
    half_life_minutes: Positive


class RepairRule(Settings):
    fraction: UnitScore
    matches: list[Literal['rudeness', 'dismissal', 'being_ignored']]


class ResidueSettings(Settings):
    sensitivity: Sensitivity
    sensitivity_scales: dict[Sensitivity, Positive]
    phrases: dict[TextKind, dict[Identifier, list[Line]]]
    lead_in: list[Line]
    address: list[Line]
    interrupted_stop: list[Line]
    banter_cues: list[Line]
    casual_banter: list[Identifier]
    max_characters: Count
    caps_min_letters: Count
    emphasis_marks: Count
    emphasis_multiplier: Annotated[float, Field(ge=1)]
    charges: dict[Identifier, ChargeRule]
    repairs: dict[Identifier, RepairRule]
    shown_repair_multiplier: Annotated[float, Field(ge=1)]
    repair_spam_minutes: Positive
    repeat_repair_scale: Annotated[float, Field(ge=0, lt=1)]
    min_forgiveness_repair: UnitScore
    ignored_after_minutes: Positive
    suggestion_decline_scale: UnitScore
    suggestion_history_minutes: Positive
    fast_weights: Gains
    slow_weights: Gains
    withdrawal_threshold: Annotated[float, Field(gt=0, le=1)]
    chatty_cap: UnitScore
    humour_multiplier: UnitScore
    glow_multiplier: UnitScore
    quiet_pose: str
    quiet_glow: Annotated[str, Field(pattern=r'^#[0-9a-fA-F]{6}$')]
    quiet_base_minutes: Positive
    quiet_extra_minutes: Nonnegative
    forgiveness_delay_seconds: Nonnegative
    moment_window_minutes: Positive
    forgiveness_urgency: UnitScore
    reengage_urgency: UnitScore
    forgiveness_line: Line
    reengage_line: Line
    retention_half_lives: Positive
    receipt_history_days: Count

    @model_validator(mode='after')
    def check_tables(self):
        if self.sensitivity_scales.keys() != {'low', 'normal', 'high'} or self.quiet_pose not in MOODS:
            raise ValueError('Configure all sensitivity levels and an existing Mochi pose.')
        if self.phrases.keys() != {'rudeness', 'dismissal', 'apology', 'thanks', 'praise', 'affection'}:
            raise ValueError('Configure all text charge types.')
        if self.charges.keys() != self.phrases.keys() | {'being_ignored', 'suggestion_accepted'} or any(
                rule.magnitude == 0 or (rule.magnitude < 0) != (kind in NEGATIVE)
                for kind, rule in self.charges.items()):
            raise ValueError('Configure a correctly signed magnitude and half-life for every charge.')
        if self.repairs.keys() != {'apology', 'thanks', 'suggestion_accepted'}:
            raise ValueError('Configure apology, thanks and accepted-suggestion repairs.')
        return self


def load_settings(path: Path | str | None = None) -> ResidueSettings:
    selected = path or os.getenv('FRIDAY_RESIDUE_CONFIG') or DEFAULT_PATH
    with Path(selected).expanduser().resolve().open(encoding='utf-8-sig') as source:
        try:
            return ResidueSettings.model_validate(yaml.safe_load(source))
        except yaml.YAMLError as error:
            raise ValueError('Invalid emotional residue YAML.') from error


def words(text: str) -> str:
    return ' '.join(text.casefold().replace('\u2019', "'").split())


def alternatives(phrases: list[str]) -> str:
    return '|'.join(re.escape(phrase) for phrase in sorted(map(words, phrases), key=len, reverse=True)) or r'(?!)'


def bounded(value: float) -> float:
    return max(-1., min(1., value))


def local_input() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import remote_origin

    return not (remote_request.get() or remote_origin.get())


@dataclass(frozen=True)
class Charge:
    kind: str
    trigger: str
    magnitude: float = 0.
    emphatic: bool = False


class Classifier:
    def __init__(self, settings: ResidueSettings):
        self.settings = settings
        self.phrases = {words(phrase): (kind, trigger) for kind, groups in settings.phrases.items()
                        for trigger, phrases in groups.items() for phrase in phrases}
        self.fillers = set(map(words, settings.lead_in + settings.address))
        self.stops = set(map(words, settings.interrupted_stop))
        self.cues = set(map(words, settings.banter_cues))
        self.leading = re.compile(rf'^(?:(?:{alternatives(settings.lead_in)}) )+')
        self.trailing = re.compile(rf'(?: (?:{alternatives(settings.address)}))+$')
        self.playful = re.compile(rf' (?:{alternatives(settings.banter_cues)})$')

    def charge(self, kind: str, trigger: str, scale: float = 1., *, emphatic=False) -> Charge:
        settings = self.settings
        magnitude = settings.charges[kind].magnitude * scale
        if kind in NEGATIVE:
            magnitude *= settings.sensitivity_scales[settings.sensitivity]
        if emphatic:
            magnitude *= settings.emphasis_multiplier
        return Charge(kind, trigger, bounded(magnitude), emphatic)

    def classify(self, text: str, *, banter_allowed=False, interrupted=False) -> tuple[tuple[Charge, ...], bool]:
        settings = self.settings
        if not isinstance(text, str) or len(text) > settings.max_characters:
            return (Charge('neutral', 'unmatched'),), False
        parts = PARTS.findall(unicodedata.normalize('NFKC', text))
        found: dict[str, Charge] = {}
        standalone = True
        for i, (raw, punctuation) in enumerate(parts):
            phrase = words(raw)
            if not phrase or phrase in self.fillers or phrase in self.cues:
                continue
            plain = self.playful.sub('', phrase)
            playful = plain != phrase or (i + 1 < len(parts) and words(parts[i + 1][0]) in self.cues)
            plain = self.trailing.sub('', self.leading.sub('', plain))
            match = self.phrases.get(phrase) or self.phrases.get(plain)
            if match is None and interrupted and plain in self.stops:
                match = ('dismissal', 'playback_stop')
            if match is None or '?' in punctuation:
                standalone = False
                break  # A command or narrative is not evidence that a later phrase was addressed to FRIDAY.
            kind, trigger = match
            if kind in NEGATIVE and playful and (banter_allowed or trigger in settings.casual_banter):
                found.setdefault('neutral', Charge('neutral', f'banter_{trigger}'))
                continue
            emphatic = kind in NEGATIVE and (punctuation.count('!') >= settings.emphasis_marks or
                         raw.isupper() and sum(c.isalpha() for c in raw) >= settings.caps_min_letters)
            found.setdefault(kind, self.charge(kind, trigger, emphatic=emphatic))
        return tuple(found.values()) or (Charge('neutral', 'unmatched'),), standalone


@dataclass(frozen=True)
class Reading:
    fast: float = 0.
    slow: float = 0.
    hurt: float = 0.
    episode: int | None = None
    enabled: bool = False


class EmotionalResidue:
    def __init__(self, policy: MomentPolicy, settings: ResidueSettings, *,
                 banter_allowed: Callable[[], bool] = lambda: False):
        self.policy, self.store, self.bus = policy, policy.store, policy.bus
        self.settings, self.classifier = settings, Classifier(settings)
        self.banter_allowed = banter_allowed  # P3 can supply its opt-in banter tier here.
        self.store.migrate('''
            CREATE TABLE IF NOT EXISTS residue_items (
                id INTEGER PRIMARY KEY, type TEXT NOT NULL, magnitude REAL NOT NULL,
                created_at REAL NOT NULL, half_life REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS residue_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, receipt TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS residue_suggestions (
                id TEXT PRIMARY KEY, at REAL NOT NULL, outcome TEXT NOT NULL
            );
        ''')

    def _state(self, db):
        return self.store.get(SOURCE, 'state', {}, db=db)

    def _items(self, db, stamp):
        return db.execute('SELECT * FROM residue_items WHERE created_at<=?', (stamp,)).fetchall()

    @staticmethod
    def _decayed(row, stamp):
        return row['magnitude'] * math.exp2(-(stamp - row['created_at']) / row['half_life'])

    def reading(self, db: sqlite3.Connection, stamp: float, slow_tau: float) -> Reading:
        from services.mind.inner_weather import _carry

        if not self.bus.sensor_enabled(Sensor.RESIDUE, db=db):
            return Reading()
        fast = slow = hurt = 0.
        for row in self._items(db, stamp):
            elapsed = stamp - row['created_at']
            value = self._decayed(row, stamp)
            fast += value
            hurt -= min(0., value)
            slow += row['magnitude'] * _carry(elapsed, row['half_life'] / math.log(2), slow_tau,
                                             math.exp2(-elapsed / row['half_life']), math.exp(-elapsed / slow_tau))
        episode = self._state(db).get('episode') if hurt >= self.settings.withdrawal_threshold else None
        return Reading(bounded(fast), bounded(slow), min(1., hurt), episode, True)

    def holding(self, db: sqlite3.Connection, stamp: float) -> bool:
        return (self.bus.sensor_enabled(Sensor.RESIDUE, db=db) and self._state(db).get('quiet_until', 0.) > stamp)

    def hurt(self, db: sqlite3.Connection, stamp: float) -> float:
        if not self.bus.sensor_enabled(Sensor.RESIDUE, db=db):
            return 0.
        return min(1., -sum(min(0., self._decayed(row, stamp)) for row in self._items(db, stamp)))

    def mark_shown(self, episode: int) -> None:
        with self.store.connection() as db:
            state = self._state(db)
            if state.get('episode') != episode or state.get('shown') is not False:
                return
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db)
            if (state.get('episode') == episode and state.get('shown') is False
                    and self.bus.sensor_enabled(Sensor.RESIDUE, db=db)):
                state['shown'] = True
                self.store.set(SOURCE, 'state', state, db=db)

    def use_claim(self, db: sqlite3.Connection, claim: int | None) -> bool:
        state = self._state(db)
        if claim is None or state.get('claim') != claim:
            return False
        state.pop('claim')
        self.store.set(SOURCE, 'state', state, db=db)
        return True

    @staticmethod
    def _receipt(db, stamp, **details) -> int:
        return db.execute('INSERT INTO residue_decisions(at,receipt) VALUES(?,?)',
                          (stamp, json.dumps(details, allow_nan=False))).lastrowid

    def _repair(self, db, stamp, state, applied, items):
        settings = self.settings
        attempts = [charge for charge in applied if charge.kind in settings.repairs]
        if not attempts:
            return None
        previous = state.get('last_repair')
        scale = previous[1] * settings.repeat_repair_scale if (
            previous and stamp - previous[0] < settings.repair_spam_minutes * 60) else 1.
        state['last_repair'] = [stamp, scale]
        shown = state.get('shown') is True
        boost = settings.shown_repair_multiplier if shown else 1.
        repair = max(attempts, key=lambda charge: settings.repairs[charge.kind].fraction)
        rule = settings.repairs[repair.kind]
        fraction = min(1., rule.fraction * scale * boost)
        cancelled = 0.
        for row in items:
            if row['type'] in rule.matches:
                cancelled -= self._decayed(row, stamp) * fraction
                db.execute('UPDATE residue_items SET magnitude=? WHERE id=?',
                           (row['magnitude'] * (1 - fraction), row['id']))
        return {'trigger': repair.trigger, 'types': rule.matches, 'cancelled': cancelled,
                'fraction': fraction, 'scale': scale, 'shown': shown}

    def _apply(self, db, stamp, charges, *, standalone=False, created_at=None):
        settings = self.settings
        state = self._state(db)
        previous = state.copy()
        items = self._items(db, stamp)
        was_withdrawn = sum(-self._decayed(row, stamp) for row in items if row['magnitude'] < 0) >= settings.withdrawal_threshold
        repair = self._repair(db, stamp, state, charges, items)
        for charge in charges:
            magnitude = charge.magnitude * (repair['scale'] if repair and charge.kind in settings.repairs else 1.)
            if magnitude:
                at = stamp if created_at is None else created_at
                half_life = settings.charges[charge.kind].half_life_minutes * 60
                if stamp - at > half_life * settings.retention_half_lives:
                    continue
                db.execute('INSERT INTO residue_items(type,magnitude,created_at,half_life) VALUES(?,?,?,?)',
                           (charge.kind, magnitude, at, half_life))
        values = [self._decayed(row, stamp) for row in self._items(db, stamp)]
        hurt = min(1., -sum(value for value in values if value < 0))
        withdrawn = hurt >= settings.withdrawal_threshold
        strong_hit = any(charge.magnitude <= -settings.withdrawal_threshold for charge in charges)
        forgives = (repair is not None and repair['scale'] == 1. and repair['cancelled'] > 0
                    and repair['cancelled'] >= settings.min_forgiveness_repair)
        new_episode = withdrawn and (strong_hit or not was_withdrawn and any(c.magnitude < 0 for c in charges))
        if new_episode:
            due = stamp + 60 * (settings.quiet_base_minutes + settings.quiet_extra_minutes * hurt)
            state.pop('claim', None)
            state.update(quiet_until=due, shown=False, pending=['reengage', due])
        elif forgives:
            if not state.get('pending') or state['pending'][0] != 'forgiveness':
                state.pop('claim', None)
                state['pending'] = ['forgiveness', stamp + settings.forgiveness_delay_seconds]
            if not withdrawn:
                state.pop('quiet_until', None)
                state.pop('shown', None)
                state.pop('episode', None)
        quiet = standalone and (forgives or any(charge.kind in SOCIAL for charge in charges))
        action = 'quiet reply' if quiet else 'updated' if any(c.magnitude for c in charges) else 'neutral'
        decision = self._receipt(db, stamp, action=action, sensitivity=settings.sensitivity,
                                 charges=[asdict(charge) for charge in charges], repair=repair, created_at=created_at,
                                 hurt=hurt, valence=bounded(sum(values)), pending=state.get('pending'),
                                 quiet_until=state.get('quiet_until'))
        if new_episode:
            state['episode'] = decision
        if state != previous:
            self.store.set(SOURCE, 'state', state, db=db)
        return ResidueChanged(decision, bounded(sum(values)), hurt, quiet)

    def note(self, text: str, *, interrupted=False) -> ResidueChanged | None:
        if not local_input() or not self.bus.sensor_enabled(Sensor.RESIDUE):
            return None
        charges, standalone = self.classifier.classify(text, interrupted=interrupted, banter_allowed=self.banter_allowed())
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.RESIDUE, db=db):
                return None
            result = self._apply(db, self.store.clock.now().timestamp(), charges, standalone=standalone)
        self._publish(result)
        return result

    def _publish(self, result: ResidueChanged) -> None:
        try:
            self.bus.publish(EventName.RESIDUE_CHANGED, result, plugin_id=SOURCE)
        except (OSError, sqlite3.Error) as error:
            logger.debug('Residue event unavailable (%s)', type(error).__name__)

    def suggestion(self, ident: str, outcome: Literal['sent', 'responding', 'declined', 'accepted', 'failed']) -> None:
        if not local_input():
            return
        if not isinstance(ident, str) or re.fullmatch(r'[a-f0-9]{32}', ident) is None:
            raise ValueError('Use the local habit suggestion ID.')
        results = []
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.RESIDUE, db=db):
                return
            stamp = self.store.clock.now().timestamp()
            if outcome == 'sent':
                if db.execute("INSERT OR IGNORE INTO residue_suggestions VALUES(?,?,'pending')", (ident, stamp)).rowcount:
                    self._receipt(db, stamp, action='suggestion delivered')
            elif outcome in {'responding', 'declined', 'accepted', 'failed'}:
                row = db.execute("SELECT * FROM residue_suggestions WHERE id=? AND outcome IN ('pending','ignored','responding')",
                                 (ident,)).fetchone()
                if row is None:
                    return
                due = row['at'] + self.settings.ignored_after_minutes * 60
                if row['outcome'] == 'pending' and stamp >= due:
                    results.append(self._ignore(db, stamp, due))
                db.execute('UPDATE residue_suggestions SET outcome=? WHERE id=?', (outcome, ident))
                if outcome == 'responding':
                    self._receipt(db, stamp, action='suggestion action started')
                elif outcome == 'declined':
                    charge = self.classifier.charge('dismissal', 'suggestion_declined', self.settings.suggestion_decline_scale)
                elif outcome == 'accepted':
                    charge = self.classifier.charge('suggestion_accepted', 'suggestion_accepted')
                else:
                    charge = Charge('neutral', 'suggestion_failed')
                if outcome != 'responding':
                    results.append(self._apply(db, stamp, (charge,)))
            else:
                raise ValueError('Use a known suggestion outcome.')
        for result in results:
            self._publish(result)

    def _ignore(self, db, stamp, due):
        charge = self.classifier.charge('being_ignored', 'suggestion_timeout')
        return self._apply(db, stamp, (charge,), created_at=due)

    def tick(self) -> None:
        from services.mind.moments import IslandNotice, MomentCandidate

        settings = self.settings
        if not self.bus.sensor_enabled(Sensor.RESIDUE):
            return
        connected = self.policy.ready()
        changed = []
        offer = None
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.RESIDUE, db=db):
                return
            now = self.store.clock.now()
            stamp = now.timestamp()
            state = self._state(db)
            day = now.date().isoformat()
            if day != state.get('maintenance_day'):
                db.execute('DELETE FROM residue_items WHERE created_at + half_life * ? < ?',
                           (settings.retention_half_lives, stamp))
                db.execute('DELETE FROM residue_decisions WHERE at<?', (stamp - settings.receipt_history_days * 86400,))
                state['maintenance_day'] = day
                self.store.set(SOURCE, 'state', state, db=db)
            for row in db.execute("SELECT id, at FROM residue_suggestions WHERE outcome='pending' AND at<=? ORDER BY at",
                                  (stamp - settings.ignored_after_minutes * 60,)).fetchall():
                db.execute("UPDATE residue_suggestions SET outcome='ignored' WHERE id=?", (row['id'],))
                changed.append(self._ignore(db, stamp, row['at'] + settings.ignored_after_minutes * 60))
            db.execute("DELETE FROM residue_suggestions WHERE outcome!='pending' AND at<?",
                       (stamp - settings.suggestion_history_minutes * 60,))
            state = self._state(db)
            pending = state.get('pending')
            if pending and stamp >= pending[1]:
                kind, due = pending
                expired = stamp >= due + settings.moment_window_minutes * 60
                if expired or connected:
                    state.pop('pending')
                    ident = self._receipt(db, stamp, action=f'{kind} expired' if expired else f'{kind} proposed')
                    if not expired:
                        state['claim'] = ident
                        offer = kind, ident
                    self.store.set(SOURCE, 'state', state, db=db)
        for result in changed:
            self._publish(result)
        if offer and self.bus.sensor_enabled(Sensor.RESIDUE):
            kind, claim = offer
            forgiveness = kind == 'forgiveness'
            try:
                self.policy.submit(MomentCandidate(
                    feature=SOURCE, text_or_action=IslandNotice(settings.forgiveness_line if forgiveness else settings.reengage_line),
                    urgency=settings.forgiveness_urgency if forgiveness else settings.reengage_urgency,
                    intimacy_level=0, mood_tags=(), cooldown_key=SOURCE,
                    explanation=('An opted-in repair reduced the latest negative residue.' if forgiveness else
                                 'The quiet interval after an interaction elapsed.'),
                    bond_behaviour='unprompted_checkins' if not forgiveness and self.policy.bond is not None else None,
                ), residue_claim=claim)
            except (OSError, sqlite3.Error, RuntimeError) as error:
                logger.warning('Residue moment unavailable (%s)', type(error).__name__)


def explain_last(store: StateStore) -> str:
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='residue_decisions' AND type='table'").fetchone():
            return ''
        row = db.execute('''SELECT receipt FROM residue_decisions WHERE json_type(receipt, '$.charges') IS NOT NULL
                         ORDER BY id DESC LIMIT 1''').fetchone()
        repair = db.execute('''SELECT json_extract(receipt,'$.repair') FROM residue_decisions
                            WHERE json_type(receipt, '$.repair')='object' ORDER BY id DESC LIMIT 1''').fetchone()
    if row is None:
        return ''
    entry = json.loads(row[0])
    matches = ', '.join(f"{c['kind'].replace('_', ' ')} ({c['trigger']} {c['magnitude']:+.2f})" for c in entry['charges'])
    detail = (f"Emotional residue matched {matches} at {entry['sensitivity']} sensitivity. "
              f"Valence {entry['valence']:+.2f}, hurt {entry['hurt']:.2f}. Action was {entry['action']}.")
    if repair:
        recent = json.loads(repair[0])
        shown = ' after showing a quieter expression' if recent['shown'] else ''
        detail += (f" Latest repair matched {recent['trigger']}{shown} and removed {recent['cancelled']:.2f} "
                   f"of negative residue (repeat scale {recent['scale']:.2f}).")
    return detail
