"""An opt-in local ledger of preferences for FRIDAY's reply style."""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, get_args

from core.alive_events import BondCue, BondInput, BondTierUp, EventName, Sensor
from core.logger import logger
from services.mind.bond_settings import SCORES, BondSettings, Score

if TYPE_CHECKING:
    from core.state_store import StateStore
    from services.event_bus import EventBus
    from services.mind.emotional_residue import EmotionalResidue
    from services.mind.moments import MomentPolicy

SOURCE = 'bond'
TIER_FEATURE = 'bond-tier-up'
FALLBACK_FEATURE = 'bond-style-fallback'
ROAST_REQUEST_FEATURE = 'bond-roast-request'
_CARE = {'unprompted_checkins', 'late_night_concern'}
_words = re.compile(r'[^\W_]+', re.UNICODE)
_active: BondLedger | None = None


def _normalized(text: str) -> str:
    return ' '.join(_words.findall(unicodedata.normalize('NFKC', text).casefold()))


def _zeros() -> dict[Score, float]:
    return dict.fromkeys(SCORES, 0.)


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    return not (remote_request.get() or remote_origin.get() or conversation_only.get())


@dataclass(frozen=True)
class Profile:
    enabled: bool
    scores: dict[Score, float]
    tier: int
    active_days: int
    restraint: str = ''


class BondLedger:
    def __init__(self, store: StateStore, bus: EventBus, settings: BondSettings):
        self.store, self.bus, self.settings = store, bus, settings
        self.residue: EmotionalResidue | None = None
        self._stress_until = self._next_tick = float('-inf')
        self._matchers = {key: set(map(_normalized, getattr(settings, key)))
                          for key in ('thanks', 'helpful', 'quick_positive', 'vent_prefixes')}
        self._boundaries = set(map(self._reaction, settings.boundary))
        self._playback_boundaries = set(map(self._reaction, settings.playback_boundary))
        self._laughter = {self._reaction(phrase) for phrase in settings.laughter}
        labels: dict[str, set[str]] = {}
        for ident, label in settings.labels.items():
            for name in {label.name, *label.aliases}:
                if key := _normalized(name):
                    labels.setdefault(key, set()).add(ident)
        self._labels = {name: next(iter(ids)) for name, ids in labels.items() if len(ids) == 1}
        store.migrate('''
            CREATE TABLE IF NOT EXISTS bond_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, receipt TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS bond_decision_time ON bond_decisions(at);
            CREATE TABLE IF NOT EXISTS bond_mentions (
                label_id TEXT PRIMARY KEY, mention_count INTEGER NOT NULL, day TEXT NOT NULL, daily_count INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bond_previous_mentions (
                label_id TEXT PRIMARY KEY, day TEXT NOT NULL, daily_count INTEGER NOT NULL
            );
        ''')
        if bus.sensor_enabled(Sensor.BOND):
            with store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                # An opt-in session starts after the activity and task receipts already recorded.
                if bus.sensor_enabled(Sensor.BOND, db=db):
                    latest = db.execute('SELECT COALESCE(MAX(id),0) FROM foundation_event_log').fetchone()[0]
                    store.set(SOURCE, 'cursor', latest, db=db)

    def _state(self, db):
        return self.store.get(SOURCE, 'state', {
            'scores': _zeros(), 'tier': 0, 'active_days': 0, 'day': '', 'last_active': '',
            'counts': {}, 'gains': _zeros(), 'boundary_until': 0., 'highest_notice': 0,
        }, db=db)

    def _roll_day(self, state, day: date) -> dict[Score, float]:
        saved = state['day']
        if saved and day.isoformat() <= saved:
            return {}
        faded = {}
        if saved and state['last_active']:
            active = date.fromisoformat(state['last_active'])
            grace = self.settings.freshness_grace_days
            idle = max(0, (day - active).days - grace)
            counted = max(0, (date.fromisoformat(saved) - active).days - grace)
            if idle > counted:
                for name, half_life in self.settings.freshness_half_life_days.items():
                    before = state['scores'][name]
                    after = before * 2 ** (-(idle - counted) / half_life)
                    state['scores'][name] = after
                    faded[name] = before - after
        state.update(day=day.isoformat(), counts={}, gains=_zeros())
        return faded

    def _tier(self, state) -> int:
        return max(i for i, tier in enumerate(self.settings.tiers)
                   if state['active_days'] >= tier.active_days
                   and all(state['scores'][key] >= score for key, score in tier.minimum.items()))

    def profile(self, *, db=None, now: datetime | None = None) -> Profile:
        with self.store.connection() if db is None else nullcontext(db) as conn:
            if not _local() or not self.bus.sensor_enabled(Sensor.BOND, db=conn):
                return Profile(False, _zeros(), 0, 0)
            now = now if now is not None else self.store.clock.now()
            state = self._state(conn)
            self._roll_day(state, now.date())
            stamp = now.timestamp()
            reason = ''
            if stamp < state['boundary_until']:
                reason = 'optional styles are paused after a request for quiet'
            elif stamp < self._stress_until:
                reason = 'optional styles are temporarily paused'
            elif self.residue is not None and self.residue.holding(conn, stamp):
                reason = 'optional styles are paused while residue calls for quiet'
            return Profile(True, state['scores'], self._tier(state), state['active_days'], reason)

    def reason(self, behaviour: str, level: int, profile: Profile) -> str:
        """Explain a style permission for the current profile."""
        if type(level) is not int or level < 0:
            return 'invalid style level'
        if behaviour in {'moment', 'roast'} and level == 0:
            return ''
        if not profile.enabled:
            return 'Bond Ledger is off'
        if profile.restraint:
            return profile.restraint
        tier = self.settings.tiers[profile.tier]
        if behaviour == 'moment':
            return f'current style tier {profile.tier} permits less than level {level}' if level > profile.tier else ''
        if behaviour in {'roast', 'banter'}:
            return f'the current style tier permits roast level {tier.roast_level}' if tier.roast_level < level else ''
        if not self.settings.opt_in.get(behaviour, False):
            return 'this optional style needs a separate opt-in'
        if behaviour not in tier.behaviours or level > profile.tier:
            return 'the current style tier does not include this option'
        if behaviour in _CARE and profile.scores['care_license'] < self.settings.care_minimum:
            return 'the task check-in preference has insufficient accepted-help evidence'
        return ''

    def allows(self, behaviour: str, level: int = 1, *, profile: Profile | None = None) -> bool:
        return not self.reason(behaviour, level, profile if profile is not None else self.profile())

    def tier(self) -> int:
        return self.profile().tier

    def score(self, name: Score) -> float:
        return self.profile().scores[name]

    def banter_allowed(self) -> bool:
        from services.automation.personality import is_on

        return is_on() and self.allows('banter')

    @staticmethod
    def _receipt(db, now, **data) -> None:
        db.execute('INSERT INTO bond_decisions(at,receipt) VALUES(?,?)',
                   (now.timestamp(), json.dumps(data, allow_nan=False)))

    def _points(self, state, cue):
        rule = self.settings.weights[cue]
        count = state['counts'].get(cue, 0)
        if count >= rule.daily_cap:
            return {'cue': cue, 'daily_cap': True, 'scale': 0., 'gain': {}}
        state['counts'][cue] = count + 1
        scale = self.settings.repeat_scale ** count
        gains = {}
        for name, points in rule.points.items():
            gain = min(points * scale, self.settings.daily_gain[name] - state['gains'][name], 100 - state['scores'][name])
            gains[name] = max(0., gain)
            state['scores'][name] += gains[name]
            state['gains'][name] += gains[name]
        return {'cue': cue, 'daily_cap': False, 'scale': scale, 'gain': gains}

    def _advance(self, db, now, state, cues, labels=()):
        before = state['scores'].copy()
        day = now.date()
        previous_day = state['day']
        faded = self._roll_day(state, day)
        if state['day'] != previous_day:
            cutoff = (now - timedelta(days=self.settings.receipt_days)).timestamp()
            db.execute('DELETE FROM bond_decisions WHERE at<?', (cutoff,))
        applied = []
        if 'boundary' in cues:
            state['boundary_until'] = max(state['boundary_until'], now.timestamp() + self.settings.boundary_pause_minutes * 60)
            applied.append({'cue': 'boundary', 'pause_until': state['boundary_until']})
        else:
            active = state['last_active']
            if cues and state['day'] == day.isoformat() and (not active or active < state['day']):
                state['active_days'] += 1
                state['last_active'] = state['day']
                if active == (day - timedelta(days=1)).isoformat():
                    applied.append(self._points(state, 'consistency'))
                applied.append(self._points(state, 'presence'))
            applied.extend(self._points(state, cue) for cue in cues if cue != 'presence')
        counted = self._mentions(db, state['day'], labels) if labels and self.bus.sensor_enabled(Sensor.BOND_MENTIONS, db=db) else 0
        previous = state['tier']
        tier = self._tier(state)
        state['tier'] = tier
        if state.get('notice') and state['notice'][0] != tier:
            state.pop('notice')
        if self.settings.tier_notice.enabled and tier > state['highest_notice']:
            state['highest_notice'] = tier
            state['notice'] = [tier, now.timestamp() + self.settings.tier_notice.delay_seconds]
        if cues or faded or counted or tier != previous:
            self._receipt(db, now, action='score', cues=cues, awards=applied, freshness=faded,
                          before=before, scores=state['scores'], previous_tier=previous, tier=tier,
                          counted_mentions=counted, active_days=state['active_days'])
        return BondTierUp(previous, tier) if tier > previous else None

    def _mentions(self, db, day, labels):
        counted = 0
        archive = self.bus.sensor_enabled(Sensor.DREAM, db=db)
        yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat() if archive else None
        if archive:
            db.execute('DELETE FROM bond_previous_mentions WHERE day<?', (yesterday,))
        for ident in set(labels):
            if ident in self.settings.labels:
                if archive:
                    db.execute('INSERT OR REPLACE INTO bond_previous_mentions '
                               'SELECT label_id,day,daily_count FROM bond_mentions WHERE label_id=? AND day=?',
                               (ident, yesterday))
                counted += db.execute('''INSERT INTO bond_mentions VALUES(?,1,?,1)
                    ON CONFLICT(label_id) DO UPDATE SET mention_count=mention_count+1, day=excluded.day,
                    daily_count=CASE WHEN day=excluded.day THEN daily_count+1 ELSE 1 END
                    WHERE day<excluded.day OR (day=excluded.day AND daily_count<?)''',
                                      (ident, day, self.settings.mention_daily_cap)).rowcount
        return counted

    def mentions(self) -> list[dict]:
        if not _local():
            return []
        with self.store.connection() as db:
            if not (self.bus.sensor_enabled(Sensor.BOND, db=db) and self.bus.sensor_enabled(Sensor.BOND_MENTIONS, db=db)):
                return []
            rows = db.execute('SELECT label_id,mention_count FROM bond_mentions WHERE mention_count>=? '
                              'ORDER BY mention_count DESC,label_id', (self.settings.mention_minimum,)).fetchall()
        return [{'name': label.name, 'kind': label.kind, 'mention_count': row['mention_count']}
                for row in rows if (label := self.settings.labels.get(row['label_id'])) is not None]

    def _publish_tier(self, raised: BondTierUp | None) -> None:
        if raised is not None:
            try:
                self.bus.publish(EventName.BOND_TIER_UP, raised, plugin_id=SOURCE)
            except (OSError, sqlite3.Error) as error:
                logger.debug('Bond tier event unavailable (%s)', type(error).__name__)

    def record(self, *cues: BondCue, labels: tuple[str, ...] = ()) -> None:
        if not _local() or not (cues or labels):
            return
        if any(cue not in get_args(BondCue) for cue in cues):
            raise ValueError('Use a known Bond cue.')
        cues = tuple(dict.fromkeys(cues))
        raised = None

        def persist(db):
            nonlocal raised
            state = self._state(db)
            now = self.store.clock.now()
            raised = self._advance(db, now, state, cues, labels)
            self.store.set(SOURCE, 'state', state, db=db)

        self.bus.publish(EventName.BOND_INPUT, BondInput(cues), plugin_id=SOURCE, before_commit=persist)
        self._publish_tier(raised)

    @staticmethod
    def _reaction(text):
        return ' '.join(text.casefold().strip(' .!?,').replace('\ufe0f', '').split())

    def note_turn(self, text: str, *, interrupted=False, stressed=False) -> None:
        if not _local() or not self.bus.sensor_enabled(Sensor.BOND):
            return
        if not isinstance(text, str):
            raise ValueError('Use submitted local text for feedback.')
        if stressed:
            self.pause_for_stress()
            return
        clean = _normalized(text[:self.settings.max_turn_characters])
        if any(clean == prefix or clean.startswith(prefix + ' ') for prefix in self._matchers['vent_prefixes']):
            self.pause_for_stress()
            return
        if len(text) > self.settings.max_turn_characters:
            return
        reaction = self._reaction(text)
        if reaction in self._boundaries or interrupted and reaction in self._playback_boundaries:
            self.record('boundary')
            return
        cues: list[BondCue] = []
        if clean in self._matchers['thanks']:
            cues.append('thanks')
        if clean in self._matchers['helpful']:
            cues.append('help_accepted')
        if reaction in self._laughter or clean in self._matchers['quick_positive'] and self._recent_joke():
            cues.append('laughter')
        labels = ()
        if self._labels and self.bus.sensor_enabled(Sensor.BOND_MENTIONS):
            padded = f' {clean} '
            labels = tuple(ident for name, ident in self._labels.items() if f' {name} ' in padded)
        self.record(*cues, labels=labels)

    def _recent_joke(self):
        from services.mind import humour

        joke = humour.load().get('pending') or {}
        at = joke.get('at')
        return (joke.get('kind') in {'requested', 'roast'} and type(at) in {float, int}
                and 0 <= self.store.clock.now().timestamp() - at <= self.settings.quick_positive_seconds)

    def pause_for_stress(self):
        self._stress_until = max(self._stress_until, self.store.clock.now().timestamp() + self.settings.stress_pause_minutes * 60)

    def _events(self, db, now):
        cursor = self.store.get(SOURCE, 'cursor', 0, db=db)
        rows = db.execute('SELECT * FROM foundation_event_log WHERE id>? AND topic IN (?,?,?) '
                          'ORDER BY id LIMIT ?', (cursor, EventName.APP_SWITCHED, EventName.TASK_COMPLETED,
                                                  EventName.BODY_DOUBLE_COMPLETED, self.settings.event_batch)).fetchall()
        if rows:
            self.store.set(SOURCE, 'cursor', rows[-1]['id'], db=db)
        cues = []
        for row in rows:
            if row['at'] > now.timestamp() or datetime.fromtimestamp(row['at'], now.tzinfo).date() != now.date():
                continue
            if (row['topic'] == EventName.APP_SWITCHED and row['plugin_id'] == 'activity'
                    and self.bus.sensor_enabled(Sensor.ACTIVITY, db=db) and json.loads(row['payload']).get('category')):
                if 'presence' not in cues:
                    cues.append('presence')
            elif (row['topic'] == EventName.TASK_COMPLETED and row['plugin_id'] == 'friday'
                  and self.bus.sensor_enabled(Sensor.TASK, db=db)):
                cues.append('milestone')
            elif (row['topic'] == EventName.BODY_DOUBLE_COMPLETED and row['plugin_id'] == Sensor.BODY_DOUBLE
                  and self.bus.sensor_enabled(Sensor.BODY_DOUBLE, db=db)):
                cues.append('milestone')
        return tuple(cues)

    def tick(self, policy: MomentPolicy, *, force=False) -> None:
        from services.mind.moments import IslandNotice, MomentCandidate

        now = self.store.clock.now()
        stamp = now.timestamp()
        if not force and stamp < self._next_tick:
            return
        self._next_tick = stamp + self.settings.tick_seconds
        if not _local() or not self.bus.sensor_enabled(Sensor.BOND):
            return
        connected = policy.ready()
        offers = []
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.BOND, db=db):
                return
            state = self._state(db)
            previous = json.dumps(state)
            raised = self._advance(db, now, state, self._events(db, now))
            for key, window in (('notice', self.settings.tier_notice.window_minutes),
                                ('style_request', self.settings.fallback.window_minutes)):
                pending = state.get(key)
                if pending and stamp >= pending[1]:
                    expired = stamp >= pending[1] + window * 60
                    if expired or connected:
                        state.pop(key)
                        self._receipt(db, now, action=f'{key} expired' if expired else f'{key} submitted', tier=pending[0])
                        if not expired:
                            offers.append((key, pending[0]))
            if json.dumps(state) != previous:
                self.store.set(SOURCE, 'state', state, db=db)
        self._publish_tier(raised)
        candidates = []
        for key, level in offers:
            if key == 'notice':
                notice = self.settings.tier_notice
                candidates.append(MomentCandidate(TIER_FEATURE, IslandNotice(notice.line), notice.urgency,
                                                  level, (), TIER_FEATURE, 'A new local reply style tier became available.'))
            else:
                candidates.append(MomentCandidate(ROAST_REQUEST_FEATURE, IslandNotice('Requested roast.'),
                                                  self.settings.fallback.urgency, level, (), ROAST_REQUEST_FEATURE,
                                                  'An explicit request exceeded the current roast level.'))
        if candidates:
            policy.submit(*candidates)

    def permit_roast(self, level: int, *, appropriate: bool) -> bool:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            now = self.store.clock.now()
            profile = self.profile(db=db, now=now)
            reason = self.reason('roast', level, profile) or ('' if appropriate else 'the humour guard chose a plain reply')
            if profile.enabled:
                self._receipt(db, now, action='roast', level=level, tier=profile.tier, scores=profile.scores,
                              allowed=not reason, reason=reason)
                if reason and appropriate and not profile.restraint and self.settings.fallback.probability:
                    required = next((i for i, tier in enumerate(self.settings.tiers) if tier.roast_level >= level), None)
                    state = self._state(db)
                    if required is not None and required > profile.tier and not state.get('style_request'):
                        state['style_request'] = [required, now.timestamp() + self.settings.fallback.delay_seconds]
                        self.store.set(SOURCE, 'state', state, db=db)
            return not reason

    def explain(self) -> str:
        profile = self.profile()
        if not profile.enabled:
            return 'Bond Ledger is off. Standard reply style is active.'
        with self.store.connection() as db:
            row = db.execute('SELECT receipt FROM bond_decisions WHERE json_extract(receipt,\'$.action\')=\'score\' '
                             'ORDER BY id DESC LIMIT 1').fetchone()
            roast = db.execute('SELECT receipt FROM bond_decisions WHERE json_extract(receipt,\'$.action\')=\'roast\' '
                               'ORDER BY id DESC LIMIT 1').fetchone()
        tier = self.settings.tiers[profile.tier]
        scores = ', '.join(f"{name.replace('_', ' ')} {value:.1f}" for name, value in profile.scores.items())
        details = [f'Style tier {profile.tier} ({tier.name}). Scores out of 100 are {scores}.',
                   f'Profile has {profile.active_days} active days and supports roast level {tier.roast_level}.']
        if profile.restraint:
            details.append(profile.restraint.capitalize() + '.')
        if row is not None:
            entry = json.loads(row['receipt'])
            causes = ', '.join(item['cue'].replace('_', ' ') for item in entry['awards']) or 'daily presence was already counted'
            if entry['freshness']:
                causes = 'idle-time freshness adjustment' + (f' and {causes}' if entry['awards'] else '')
            details.append(f'The latest score decision used {causes}.')
        if roast is not None:
            attempt = json.loads(roast['receipt'])
            details.append(f"Last roast request at level {attempt['level']} " +
                           ('was permitted.' if attempt['allowed'] else f"was kept light because {attempt['reason']}."))
        return ' '.join(details)


def bind(ledger: BondLedger | None) -> None:
    global _active
    _active = ledger


def local_ledger() -> BondLedger | None:
    return _active if _active is not None and _local() else None


def allows(behaviour: str, level: int = 1) -> bool:
    ledger = local_ledger()
    try:
        return (ledger.allows(behaviour, level) if ledger is not None else
                behaviour in {'moment', 'roast'} and type(level) is int and level == 0)
    except (OSError, sqlite3.Error) as error:
        logger.debug('Bond style permission unavailable (%s)', type(error).__name__)
        return False


def tier() -> int:
    ledger = local_ledger()
    return ledger.tier() if ledger is not None else 0


def score(name: Score) -> float:
    if name not in SCORES:
        raise KeyError(name)
    ledger = local_ledger()
    return ledger.score(name) if ledger is not None else 0.


def explain() -> str:
    ledger = local_ledger()
    return ledger.explain() if ledger is not None else 'Bond Ledger is off. Standard reply style is active.'


def note_help() -> None:
    if ledger := local_ledger():
        try:
            ledger.record('help_accepted')
        except (OSError, sqlite3.Error) as error:
            logger.debug('Bond help receipt unavailable (%s)', type(error).__name__)
