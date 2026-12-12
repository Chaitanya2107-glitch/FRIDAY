"""Opted-in episodic memory and local recall through Moments."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from core.alive_config import LandmarkSettings, load_settings
from core.alive_events import EventName, LandmarkSaved, Sensor
from core.logger import logger
from core.state_store import StateStore
from services.activity_plugin import approved_foreground
from services.automation.system_control import AutomationError
from services.event_bus import EventBus
from services.mind import landmark_store as ledger
from services.mind.brain_memory import BrainMemory
from services.mind.cognition import Cognition, cognition
from services.mind.landmark_inputs import (
    HOUR, OWNER, SCHEDULE, affect, agenda, bond_markers, clusters, curve, entries, evaluate, safe, tags, weighted, words,
)
from services.mind.landmark_store import FEATURE, PREFIX, Landmark
from services.mind.odds_inputs import activity_rows

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

GENERAL_TAGS = {'late_night', 'milestone'}


@dataclass(frozen=True)
class Situation:
    key: int
    tags: frozenset[str]
    entities: tuple[str, ...]
    curve: tuple[float, float, float] | None
    source: int = OWNER


@dataclass(frozen=True)
class Match:
    item: Landmark
    score: float
    inputs: dict


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    return not (remote_request.get() or remote_origin.get() or conversation_only.get())


def _distinct(values: tuple[float, float, float] | None, cfg: LandmarkSettings) -> bool:
    return values is not None and max(values) - min(values) >= cfg.emotion_recall_span


def rank(items: list[Landmark], situation: Situation, now: datetime, cfg: LandmarkSettings) -> list[Match]:
    found = []
    topical = situation.tags - GENERAL_TAGS
    names = {words(name) for name in situation.entities}
    emotion_only = not (topical or names)
    weights = cfg.recall_weights
    if emotion_only:
        if not weights['emotion'] or not _distinct(situation.curve, cfg):
            return []
        weights = {key: weights[key] for key in ('emotion', 'recency', 'salience')}
    for item in items:
        older = (now.timestamp() - item.ended) / HOUR
        overlap = topical.intersection(item.tags)
        same = names & {words(name) for name in item.entities}
        if older < cfg.recall_age_hours:
            continue
        similarity = 0.
        if item.emotion_curve is not None and situation.curve is not None:
            similarity = 1 - sum(abs(a - b) for a, b in zip(item.emotion_curve, situation.curve, strict=True)) / 6
        if emotion_only:
            if (similarity < cfg.emotion_recall_similarity or not _distinct(item.emotion_curve, cfg)
                    or set(item.tags).intersection(cfg.sensitive_tags)):
                continue
        elif not (overlap or same):
            continue
        inputs = {
            'tags': len(overlap) / len(topical) if topical else 0.,
            'entities': len(same) / len(names) if names else 0.,
            'recency': 2 ** (-older / (24 * cfg.recency_half_life_days)),
            'salience': item.salience, 'emotion': max(0., min(1., similarity)),
        }
        found.append(Match(item, weighted(inputs, weights), inputs))
    return sorted(found, key=lambda entry: (-entry.score, -entry.item.ended, entry.item.id))[:cfg.top_k]


def _line(item: Landmark, cfg: LandmarkSettings, level: int) -> str:
    tag = next((name for name in ('exam', 'deadline', *item.tags) if name in item.tags and name != 'late_night'), 'situation')
    template = cfg.personal_template if level else cfg.neutral_template
    return template.format(date=datetime.fromisoformat(item.date).strftime('%d %b'), tag=tag.replace('_', ' '), title=item.title)


def _visible(db, bus, cfg: LandmarkSettings, item: Landmark) -> bool:
    return ledger.allowed_now(db, item, cfg, lambda sensor: bus.sensor_enabled(sensor, db=db))


def valid(policy: MomentPolicy, db, key: str) -> bool:
    if not policy.bus.sensor_enabled(Sensor.LANDMARKS, db=db):
        return False
    item = ledger.get(db, ledger.ident(key))
    return item is not None and _visible(db, policy.bus, policy.settings.landmarks, item)


def require(policy: MomentPolicy, db, key: str) -> None:
    if not valid(policy, db, key):
        raise LookupError('The landmark is unavailable.')


def present(policy: MomentPolicy, proposal: int, mode: int) -> str | None:
    """Resolve queued metadata against live consent and the retained extract."""
    if type(proposal) is not int or not 0 < proposal < 2**63 or not _local() or approved_foreground() is None:
        return None
    with policy.store.connection() as db:
        row = db.execute("""
            SELECT d.cooldown_key,json_extract(e.payload,'$.intimacy_level')
            FROM moment_decisions d JOIN foundation_event_log e ON e.id=d.proposal_id
            WHERE d.proposal_id=? AND d.result='admitted' AND json_extract(e.payload,'$.feature')=?
        """, (proposal, FEATURE)).fetchone()
        if row is None or not valid(policy, db, row[0]):
            return None
        level = row[1]
        if level and (policy.bond is None or
                      not policy.bond.allows('moment', level, profile=policy.bond.profile(db=db))):
            return None
        item = ledger.get(db, ledger.ident(row[0]))
        line = _line(item, policy.settings.landmarks, level)
        if mode == 2 and policy.etiquette is not None:
            limit = policy.etiquette.settings.peek_characters
            if len(line) > limit:
                line = line[:limit - 1].rstrip() + '…'
        return line if safe(line, policy.settings.landmarks) else None


class Landmarks:
    def __init__(self, store: StateStore, bus: EventBus, cfg: LandmarkSettings, *,
                 policy: MomentPolicy | None = None, calendar=agenda, activity=activity_rows,
                 foreground=approved_foreground):
        self.store, self.bus, self.cfg, self.policy = store, bus, cfg, policy
        self.calendar, self.activity, self.foreground = calendar, activity, foreground
        self.secret = ledger.schema(store)

    def _token(self, data: str) -> int:
        return ledger.token(self.secret, data)

    def _labels(self, db) -> dict[str, tuple[str, ...]]:
        bond = self.policy.bond if self.policy is not None else None
        if not (self.bus.sensor_enabled(Sensor.BOND, db=db) and self.bus.sensor_enabled(Sensor.BOND_MENTIONS, db=db)):
            return {}
        if bond is None:
            from services.mind.bond_settings import load_settings as load_bond

            labels = load_bond().labels
        else:
            labels = bond.settings.labels
        return {label.name: (label.name, *label.aliases) for label in labels.values()
                if label.kind in {'person', 'project'} and all(safe(a, self.cfg) for a in (label.name, *label.aliases))}

    def _inputs(self, start: datetime, now: datetime):
        calendar = activity = []
        if self.bus.sensor_enabled(Sensor.TASK):
            try:
                calendar = self.calendar(now, self.cfg)
            except (AutomationError, ValueError, OSError):
                logger.debug('Landmark schedule unavailable')
        if self.bus.sensor_enabled(Sensor.ACTIVITY):
            try:
                activity = self.activity(start, now)
            except (ValueError, OSError, sqlite3.Error):
                logger.debug('Landmark activity unavailable')
        return calendar, activity

    def scan(self) -> list[Situation]:
        if not _local() or not self.bus.sensor_enabled(Sensor.LANDMARKS):
            return []
        now = self.store.clock.now()
        stamp = now.timestamp()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=self.cfg.source_days - 1)
        calendar, activity = self._inputs(start, now)
        saved, days = [], set()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            on = lambda sensor: self.bus.sensor_enabled(sensor, db=db)
            if not on(Sensor.LANDMARKS):
                return []
            used = {(row[0], row[1]): row[2] for row in db.execute('SELECT * FROM landmark_sources')}
            calendar = ([item for item in calendar if used.get((SCHEDULE, self._token(item.identity))) != 0]
                        if on(Sensor.TASK) else [])
            activity = activity if on(Sensor.ACTIVITY) else []
            privacy = [(r['start'], r['end']) for r in activity if r['category'] == 'private']
            source = entries(db, start.timestamp(), now, self.cfg, calendar, self._labels(db), self._token, task=on(Sensor.TASK))
            moods = affect(db, on, start.timestamp(), stamp)
            bond = bond_markers(db, start.timestamp(), stamp) if on(Sensor.BOND) else []
            for group in clusters(source, now, self.cfg.idle_gap_seconds, privacy):
                if group[-1].at > stamp - self.cfg.idle_gap_seconds:
                    continue
                unseen = [i for i in group if (i.kind, i.key) not in used]
                if not unseen:
                    continue
                data = evaluate(unseen, now, self.cfg, calendar, moods, bond, activity, privacy)
                day = datetime.fromtimestamp(unseen[0].at, now.tzinfo).date().isoformat()
                if id_ := ledger.record(db, data, unseen, day, stamp, self.cfg.episode_threshold):
                    saved.append(LandmarkSaved(id_, data.salience))
                days.add(day)
            for day in days:
                ledger.update_day(db, day, self.cfg)
        for event in saved:
            def survives(db):
                if ledger.get(db, event.id) is None:
                    raise LookupError('Landmark was forgotten before publication.')

            try:
                self.bus.publish(EventName.LANDMARK_SAVED, event, plugin_id=FEATURE, before_commit=survives)
            except LookupError:
                continue
        previous_private = max((b for a, b in privacy if a <= stamp), default=float('-inf'))
        recent_from = max(previous_private, stamp - min(self.cfg.idle_gap_seconds, self.cfg.emotion_window_seconds))
        recent = curve([point for point in moods if point.at >= recent_from])
        situations = [Situation(self._token(f'due:{item.identity}:{item.due}'),
                                frozenset({item.tag, *tags(item.title, self.cfg)}), item.entities, recent, SCHEDULE)
                      for item in sorted(calendar, key=lambda row: row.due)
                      if not item.done and stamp <= item.due <= (now + timedelta(days=self.cfg.lookahead_days)).timestamp()]
        newest = next((i for i in reversed(source) if i.kind != SCHEDULE and (i.kind, i.key) not in used
                       and stamp - i.at < self.cfg.idle_gap_seconds and not any(a <= i.at < b for a, b in privacy)), None)
        if newest is not None and (newest.tags or newest.entities or _distinct(recent, self.cfg)):
            situations.append(Situation(self._token(f'current:{newest.kind}:{newest.key}'), newest.tags, newest.entities,
                                        recent, newest.kind))
        return situations

    def _claim(self, now: datetime, situations: list[Situation]) -> tuple[int, Match, int] | None:
        cfg, stamp = self.cfg, now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.LANDMARKS, db=db):
                return None
            last, withheld = db.execute("""
                SELECT MAX(CASE WHEN action IN ('submitting','submitted') THEN at END),
                       MAX(CASE WHEN action='withheld' THEN at END) FROM landmark_recalls
            """).fetchone()
            if last is not None and stamp - last < cfg.recall_gap_hours * HOUR:
                return None
            if withheld is not None and stamp - withheld < cfg.recall_retry_seconds:
                return None
            items = [item for item in ledger.list_rows(db, before=stamp - cfg.recall_age_hours * HOUR)
                     if _visible(db, self.bus, cfg, item)]
            if not (self.bus.sensor_enabled(Sensor.AFFECT, db=db) or self.bus.sensor_enabled(Sensor.RESIDUE, db=db)):
                items = [replace(item, emotion_curve=None) for item in items]
            bond = self.policy.bond
            tier = cfg.personal_tier if bond is not None and bond.allows('moment', cfg.personal_tier,
                                                                        profile=bond.profile(db=db, now=now)) else 0
            items = [item for item in items if tier or not set(item.tags).intersection(cfg.sensitive_tags)]
            task_on = self.bus.sensor_enabled(Sensor.TASK, db=db)
            for situation in situations:
                if situation.source != OWNER and not task_on:
                    continue
                if not ledger.allowed(situation.tags, cfg) or db.execute(
                    "SELECT 1 FROM landmark_recalls WHERE occurrence=? AND action IN ('submitting','submitted')",
                    (situation.key,),
                ).fetchone():
                    continue
                matches = rank(items, situation, now, cfg)
                if not matches:
                    continue
                pick = matches[0]
                level = tier if situation.tags - GENERAL_TAGS or situation.entities else 0
                chosen = pick.score >= cfg.recall_threshold and safe(_line(pick.item, cfg, level), cfg)
                for entry in matches:
                    action = 'submitting' if entry is pick and chosen else 'below threshold' if entry is pick else 'alternative'
                    db.execute('INSERT OR REPLACE INTO landmark_recalls VALUES(?,?,?,?,?,?)',
                               (situation.key, entry.item.id, stamp, entry.score, json.dumps(entry.inputs), action))
                if chosen:
                    return situation.key, pick, level
        return None

    def recall(self, situations: list[Situation]) -> bool:
        from services.mind.moments import IslandNotice, MomentCandidate

        policy = self.policy
        if not situations or policy is None or not _local() or not self.bus.sensor_enabled(Sensor.LANDMARKS):
            return False
        now = self.store.clock.now()
        hours = policy.settings.policy.quiet_hours
        if not policy.ready() or (hours is not None and hours.contains(now)) or self.foreground() is None:
            return False
        claim = self._claim(now, situations)
        if claim is None:
            return False
        occurrence, match, tier = claim
        factors = ', '.join(f'{name} {value:.2f}' for name, value in match.inputs.items())
        # Island resolves the literal wording only while the landmark still exists.
        candidate = MomentCandidate(FEATURE, IslandNotice(_line(match.item, self.cfg, tier)), self.cfg.urgency, tier, (),
                                    f'{PREFIX}{match.item.id}', f'Landmark recall scored {match.score:.2f}. {factors}.')
        delivered = False
        try:
            delivered = policy.submit(candidate) is candidate
        finally:
            with self.store.connection() as db:
                db.execute('UPDATE landmark_recalls SET action=? WHERE occurrence=? AND landmark=? AND action=?',
                           ('submitted' if delivered else 'withheld', occurrence, match.item.id, 'submitting'))
        return delivered

    async def run(self):
        while True:
            try:
                situations = await asyncio.to_thread(self.scan)
                await asyncio.to_thread(self.recall, situations)
            except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                logger.debug('Landmark scan unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.cfg.tick_seconds)


def cli(args: list[str]) -> int:
    if not args or args[0] not in {'list', 'forget', 'off', 'on', 'mark'}:
        print('Use friday landmarks list, forget <id>, mark "<event>", on, or off.')
        return 2
    command, *values = args
    if (command in {'list', 'off', 'on'} and values or command == 'mark' and not values
            or command == 'forget' and (len(values) != 1 or not ledger.ident(PREFIX + values[0]))):
        print('Use a valid landmark command and ID or event text.')
        return 2
    if command == 'forget' and not cognition.path.is_file():
        print('No landmark with that ID.')
        return 1
    if command == 'list' and not cognition.path.is_file():
        print('No visible landmarks yet.')
        return 0
    store, bus = StateStore(cognition.path), EventBus()
    if command == 'off':
        bus.kill_sensor(Sensor.LANDMARKS, store=store)
        print('Landmarks are off.')
        return 0
    config = load_settings()
    if command == 'forget':
        with store.connection() as db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('BEGIN IMMEDIATE')
            removed = ledger.forget(db, ledger.ident(PREFIX + values[0]), config.landmarks)
        print('Landmark forgotten.' if removed else 'No landmark with that ID.')
        return int(not removed)
    if command in {'on', 'mark'} and not config.sensors.landmarks:
        print('Landmarks are off. Enable sensors.landmarks in the local alive configuration.')
        return 1
    if command == 'on':
        store.set('sensors', FEATURE, True)
        print('Landmarks are enabled.')
        return 0
    bus.configure_foundation(store, config.foundation_sensors)
    if command == 'mark':
        if not bus.sensor_enabled(Sensor.LANDMARKS):
            print('Landmarks are off. Use friday landmarks on to resume.')
            return 1
        text = ' '.join(values).strip()
        if not 0 < len(text) <= 4000 or not safe(text, config.landmarks):
            print('Use a short event report without excluded text.')
            return 1
        memory = BrainMemory(Cognition(store.path))
        if memory.remember(text, channel='landmark', now=store.clock.now(),
                           admit=lambda db: bus.sensor_enabled(Sensor.LANDMARKS, db=db)) is None:
            print('Local landmark capture is disabled.')
            return 1
        print('Marked as important. It will be scored after the idle gap.')
        return 0
    if bus.sensor_enabled(Sensor.LANDMARKS):
        Landmarks(store, bus, config.landmarks).scan()
    with store.connection() as db:
        items = [item for item in ledger.list_rows(db) if _visible(db, bus, config.landmarks, item)]
    lines = [f'#{i.id} · {i.date} · {i.title} [{", ".join(i.tags)}] ({i.salience:.2f})'
             for i in items[:config.landmarks.history_limit]]
    print('\n'.join(lines) or 'No visible landmarks yet.')
    return 0
