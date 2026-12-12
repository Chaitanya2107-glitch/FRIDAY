"""Build a surreal line from bounded, already-collected local metadata."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from random import Random
from typing import TYPE_CHECKING
from unicodedata import category, normalize

from core.alive_config import DreamSettings, DreamTone
from core.alive_events import EventName, Sensor
from services.mind.cognition import redact

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

TONES = {
    'content': 'cosy', 'low_battery': 'cosy', 'bright': 'silly', 'smug': 'silly', 'playful': 'silly',
    'restless': 'anxious', 'grumpy': 'anxious', 'lonely': 'lonely',
}
EMOTIONS = {
    'content': 'calm', 'low_battery': 'weariness', 'bright': 'glee', 'smug': 'pride',
    'playful': 'playfulness', 'restless': 'restlessness', 'grumpy': 'grumpiness', 'lonely': 'loneliness',
    'positive': 'glee', 'low': 'a low mood', 'tense': 'tension', 'tired': 'weariness',
}


@dataclass(frozen=True)
class Ingredient:
    label: str
    kind: str
    sensor: Sensor
    count: int
    at: float
    intimacy: int = 0


@dataclass(frozen=True)
class Dream:
    text: str | None
    ingredients: tuple[Ingredient, ...]
    mood: DreamTone
    receipt: dict


def _normalized(text: str) -> str:
    return ''.join(c for c in normalize('NFKC', text).casefold() if category(c) != 'Cf')


def _fold(text: str) -> str:
    return ' '.join(re.findall(r'[^\W_]+', _normalized(text)))


def safe(text: str, config: DreamSettings) -> bool:
    from services.activity.log import PRIVATE_TITLE
    from services.screen_watch.capture import PRIVATE

    normalized, value = _normalized(text), _fold(text)
    return bool(value and not PRIVATE_TITLE.search(normalized) and not PRIVATE.search(normalized) and redact(text) == text
                and not any(_normalized(term) in normalized or (needle and needle in value)
                            for term in config.sensitive_terms if (needle := _fold(term)) or term.strip()))


def table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def current_tone() -> DreamTone:
    from services.mind.emotion import local_inner_weather

    weather = local_inner_weather()
    published = weather.published if weather is not None else None
    return TONES.get(published.label, 'cosy') if published is not None else 'cosy'


def _deadline_inputs(start: datetime, end: datetime, tier: int, config: DreamSettings):
    from services.proactive.deadlines import load

    first, last = start.timestamp(), end.timestamp()
    items, due_today = [], 0
    for row in load(include_done=True):
        due = datetime.fromisoformat(row['due']).replace(tzinfo=end.tzinfo)
        if due.date() == end.date() and not row.get('done'):
            due_today += 1
        marked = [due.timestamp()]
        dates = [change['noted'] for change in row.get('history', ())]
        if row.get('created'):
            dates.append(row['created'])
        for value in dates:
            stamp = datetime.fromisoformat(value)
            marked.append(stamp.replace(tzinfo=end.tzinfo).timestamp() if stamp.tzinfo is None else stamp.timestamp())
        stamps = [stamp for stamp in marked if first <= stamp < last]
        if stamps and safe(row['what'], config):
            items.append(Ingredient(row['what'] if tier else 'a deadline', 'deadline',
                                    Sensor.TASK, len(stamps), max(stamps), tier))
    return items, due_today


def collect(policy: MomentPolicy, start: datetime, end: datetime):
    """Read a local calendar day using scenario labels, categories and scores."""
    from services.automation.system_control import AutomationError

    first, last = start.timestamp(), end.timestamp()
    span = first, last
    config = policy.settings.dream
    now = policy.store.clock.now()
    items, peaks, issues = [], [], []
    due_today = None
    with policy.store.connection() as db:
        db.execute('BEGIN')
        on = lambda sensor: policy.bus.sensor_enabled(sensor, db=db)
        profile = policy.bond.profile(db=db, now=now) if policy.bond is not None else None
        wanted = config.personal_bond_tier
        tier = wanted if profile is not None and policy.bond.allows('moment', wanted, profile=profile) else 0
        if on(Sensor.ACTIVITY):
            for label, count, at in db.execute("""
                SELECT json_extract(payload,'$.category'),COUNT(*),MAX(at) FROM foundation_event_log
                WHERE topic=? AND at>=? AND at<? AND json_extract(payload,'$.category') IS NOT NULL
                GROUP BY 1 ORDER BY 1
            """, (EventName.APP_SWITCHED, *span)):
                items.append(Ingredient(label, 'activity', Sensor.ACTIVITY, count, at))
        task = on(Sensor.TASK)
        if task and table(db, 'workspace_executions'):
            for label, count, at in db.execute("""
                SELECT json_extract(payload,'$.project.name'),COUNT(*),MAX(created) FROM workspace_executions
                WHERE task_id=0 AND created>=? AND created<?
                AND json_extract(payload,'$.workflow') IN ('project_session','project_execution')
                AND json_type(payload,'$.project.name')='text' GROUP BY 1 ORDER BY 1
            """, span):
                if safe(label, config):
                    items.append(Ingredient(label if tier else 'a project', 'project', Sensor.TASK, count, at, tier))
        if tier and on(Sensor.BOND_MENTIONS) and table(db, 'bond_mentions'):
            day = start.date().isoformat()
            for key, count in db.execute("""
                SELECT label_id,daily_count FROM bond_mentions WHERE day=?
                UNION SELECT label_id,daily_count FROM bond_previous_mentions WHERE day=? ORDER BY label_id
            """, (day, day)):
                label = policy.bond.settings.labels.get(key)
                if label is not None and label.kind in {'person', 'project'} and all(safe(a, config) for a in label.aliases):
                    items.append(Ingredient(label.name, label.kind, Sensor.BOND_MENTIONS, count, (first + last) / 2, tier))
        if (tier and on(Sensor.JOKES) and policy.bond.allows('inside_jokes', tier, profile=profile)
                and table(db, 'joke_callbacks')):
            for label, count, at in db.execute("""
                SELECT j.label,COUNT(u.proposal)+(j.created>=? AND j.created<?),
                       MAX(COALESCE(MAX(u.seen),j.created),CASE WHEN j.created<? THEN j.created ELSE 0 END)
                FROM joke_callbacks j LEFT JOIN joke_uses u ON j.id=u.callback AND u.seen>=? AND u.seen<?
                WHERE j.retired IS NULL AND (u.proposal IS NOT NULL OR j.created>=? AND j.created<?)
                GROUP BY j.id ORDER BY j.id
            """, (*span, last, *span, *span)):
                items.append(Ingredient(label, 'joke', Sensor.JOKES, count, at, tier))
        if on(Sensor.AFFECT):
            if table(db, 'inner_weather_decisions'):
                peaks = db.execute("""
                    SELECT json_extract(receipt,'$.mood.label'),json_extract(receipt,'$.mood.intensity'),at
                    FROM inner_weather_decisions WHERE at>=? AND at<?
                    AND json_type(receipt,'$.mood.intensity') IN ('integer','real')
                    ORDER BY at
                """, span).fetchall()
            if not peaks:
                peaks = db.execute("""
                    SELECT json_extract(payload,'$.mood'),1.0,at FROM foundation_event_log
                    WHERE topic=? AND at>=? AND at<? AND json_extract(payload,'$.mood') IS NOT NULL
                """, (EventName.OWNER_MOOD_CHANGED, *span)).fetchall()
            peaks = [(label, min(1., max(0., intensity)), at) for label, intensity, at in peaks if label in EMOTIONS]
            if peaks:
                label, _, at = max(peaks, key=lambda item: (item[1], item[2], item[0]))
                items.append(Ingredient(EMOTIONS[label], 'emotion', Sensor.AFFECT, 1, at))
    if task:
        try:
            deadlines, due_today = _deadline_inputs(start, end, tier, config)
            items.extend(deadlines)
        except (AutomationError, OSError, ValueError):
            issues.append('deadline inputs')
    return items, peaks, due_today, issues


def generate(items: list[Ingredient], peaks, span: tuple[float, float], mood: DreamTone,
             config: DreamSettings, rng: Random, *, peek_limit: int | None = None) -> Dream:
    start, end = span
    grouped = {}
    rejected = 0
    for item in items:
        label = ' '.join(item.label.split())
        if not (start <= item.at < end and safe(label, config)):
            rejected += 1
            continue
        key = _fold(label), item.sensor
        previous = grouped.get(key)
        count = item.count + (previous.count if previous else 0)
        at = max(item.at, previous.at if previous else item.at)
        grouped[key] = Ingredient(label, item.kind, item.sensor, count, at, item.intimacy)
    ranked = []
    for item in grouped.values():
        recency = config.recency_floor + (1 - config.recency_floor) * (item.at - start) / (end - start)
        charge = 1 + max((intensity for _, intensity, at in peaks
                          if abs(at - item.at) <= config.emotion_window_minutes * 60), default=0.)
        ranked.append((item.count * charge * recency, item, charge, recency))
    ranked.sort(key=lambda value: (-value[0], value[1].kind, _fold(value[1].label)))
    receipt = {'mood': mood, 'blocked_ingredients': rejected, 'inputs': dict(Counter(i.kind for i in items)),
               'salience': [{'kind': item.kind, 'count': item.count, 'charge': charge, 'recency': recency, 'score': score}
                            for score, item, charge, recency in ranked],
               'candidates': [], 'selected': None, 'peek_limit': peek_limit}
    selected, kinds, labels = [], set(), set()
    for _, item, *_ in ranked:
        kind = 'work' if item.kind in {'activity', 'project'} else item.kind
        key = _fold(item.label)
        if kind not in kinds and key not in labels:
            selected.append(item)
            kinds.add(kind)
            labels.add(key)
        if len(selected) == config.ingredient_limit:
            break
    for _, item, *_ in ranked:
        if len(selected) >= 3:
            break
        key = _fold(item.label)
        if key not in labels:
            selected.append(item)
            labels.add(key)
    if len(selected) < 3:
        receipt['action'] = 'insufficient_ingredients'
        return Dream(None, (), mood, receipt)
    candidates = []
    for index in range(config.candidate_count):
        labels = [item.label for item in selected]
        rng.shuffle(labels)
        actors = ', '.join(labels[:-1]) + ' and ' + labels[-1]
        verb = rng.choice(tuple(config.verbs))
        metaphor = rng.choice(tuple(config.metaphors))
        setting, role, subject = rng.choice(config.settings[mood]), rng.choice(config.roles), rng.choice(config.subjects)
        ending = rng.choice(config.endings[mood])
        line = f'{setting} in a laptop. You, {role}. Me, {subject}. {actors} {verb} like {metaphor}. {ending}'
        score = (config.verbs[verb] + config.metaphors[metaphor]) / 2
        reason = ('private' if not safe(line, config) else 'length' if len(line) > config.max_characters else
                  'too_weird' if score > config.weirdness_limit else '')
        receipt['candidates'].append({'index': index, 'weirdness': score, 'characters': len(line), 'withheld': reason})
        if not reason:
            candidates.append((score, -index, line))
    if not candidates:
        receipt['action'] = 'no_safe_candidate'
        return Dream(None, (), mood, receipt)
    compact = [entry for entry in candidates if peek_limit is not None and len(entry[2]) <= peek_limit]
    _, winner, text = max(compact or candidates)
    receipt.update(action='generated', selected=-winner)
    return Dream(text, tuple(selected), mood, receipt)
