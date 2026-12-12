"""Existing local evidence and deterministic scoring for landmark episodes."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import dist
from unicodedata import category, normalize

from core.alive_config import LandmarkSettings
from core.alive_events import EventName, Sensor
from services.mind.cognition import redact
from services.mind.coaching_metrics import seconds

OWNER, SCHEDULE, PROJECT = range(1, 4)
HOUR = 3600
MINUTE = 60
WORK_CATEGORIES = {'coding', 'study'}


def _normal(text: str) -> str:
    return ''.join(c for c in normalize('NFKC', text).casefold() if category(c) != 'Cf')


def words(text: str) -> str:
    return ' '.join(re.findall(r'[^\W_]+', _normal(text)))


def has_phrase(normal: str, phrase: str) -> bool:
    key = words(phrase)
    return bool(key and f' {key} ' in f' {normal} ')


def safe(text: str, cfg: LandmarkSettings) -> bool:
    from services.activity.log import PRIVATE_TITLE
    from services.mind.care_safeguard import matches
    from services.screen_watch.capture import PRIVATE

    if not isinstance(text, str):
        return False
    clean, normal = _normal(text), words(text)
    return bool(normal and redact(text) == text and '[credential removed]' not in clean and 'bearer [removed]' not in clean
                and not PRIVATE_TITLE.search(clean) and not PRIVATE.search(clean) and not matches(clean)
                and not any(_normal(term) in clean or has_phrase(normal, term) for term in cfg.excluded_terms))


def tags(text: str, cfg: LandmarkSettings) -> set[str]:
    normalized = words(text)
    return {tag for tag, phrases in cfg.tags.items() if any(has_phrase(normalized, phrase) for phrase in phrases)}


def allowed(tags: Iterable[str], cfg: LandmarkSettings) -> bool:
    return not (set(tags) & (set(cfg.sensitive_tags) - set(cfg.allowed_sensitive_tags)))


def excerpt(text: str, limit: int) -> str:
    value = ' '.join(text.split())
    if len(value) <= limit:
        return value
    return value[:limit + 1].rsplit(' ', 1)[0][:limit].rstrip()


def stamp(value: str, now: datetime) -> float:
    parsed = datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=now.tzinfo)).timestamp()


def table(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@dataclass(frozen=True)
class Scheduled:
    identity: str
    title: str
    subject: str
    due: float
    completed: float | None
    done: bool
    tag: str

    @property
    def entities(self) -> tuple[str, ...]:
        return (self.subject,) if self.subject else ()


def agenda(now: datetime, cfg: LandmarkSettings) -> list[Scheduled]:
    from services.college.store import item_id
    from services.college.work import is_exam
    from services.proactive.deadlines import load

    rows = []
    for item in load(include_done=True):
        title = item['what']
        if not safe(title, cfg):
            continue
        subject = item.get('subject', '')
        due = stamp(item['due'], now)
        completed = stamp(item['completed_at'], now) if item.get('done') and item.get('completed_at') else None
        rows.append(Scheduled(item_id(item), title, subject if safe(subject, cfg) else '', due,
                              completed, bool(item.get('done')), 'exam' if is_exam(item) else 'deadline'))
    return rows


@dataclass(frozen=True)
class Entry:
    kind: int
    key: int
    at: float
    text: str
    tags: frozenset[str]
    entities: tuple[str, ...] = ()
    outcome: str | None = None
    explicit: bool = False


def _outcome(text: str) -> str | None:
    match = re.search(r'\b(?:i|we)\s+(?:passed|failed|won|finished|submitted|launched|shipped|completed)\b[^.!?]*',
                      text, re.I)
    return match[0] if match else None


def entries(db, start: float, now: datetime, cfg: LandmarkSettings, calendar: list[Scheduled],
            labels: dict[str, tuple[str, ...]], tag_key, *, task: bool) -> list[Entry]:
    from services.mind.dialogue import Dialogue

    end = now.timestamp()
    result = []
    if table(db, 'owner_episodes'):
        hidden = Dialogue.hidden_sources(db)
        for row in db.execute("SELECT id,channel,text,noted,recall_withheld FROM owner_episodes "
                              "WHERE channel IN ('chat','voice','landmark') ORDER BY id"):
            if row['recall_withheld'] or row['id'] in hidden or not safe(row['text'], cfg):
                continue
            at = stamp(row['noted'], now)
            if not start <= at <= end:
                continue
            text = row['text']
            normal = words(text)
            entities = tuple(name for name, aliases in labels.items() if any(has_phrase(normal, alias) for alias in aliases))
            result.append(Entry(OWNER, row['id'], at, text, frozenset(tags(text, cfg)), entities, _outcome(text),
                                row['channel'] == 'landmark' or any(has_phrase(normal, p) for p in cfg.importance_phrases)))
    for row in calendar:
        if row.completed is not None and start <= row.completed <= end:
            result.append(Entry(SCHEDULE, tag_key(row.identity), row.completed, row.title,
                                frozenset({row.tag, *tags(row.title, cfg)}), row.entities, 'Completed'))
    if task and table(db, 'workspace_executions'):
        for key, at, title in db.execute("""
            SELECT id,created,json_extract(payload,'$.project.name') FROM workspace_executions
            WHERE task_id=0 AND created BETWEEN ? AND ?
            AND json_extract(payload,'$.workflow') IN ('project_session','project_execution')
            AND json_type(payload,'$.project.name')='text'
        """, (start, end)):
            if safe(title, cfg):
                result.append(Entry(PROJECT, key, at, title, frozenset(tags(title, cfg)), (title,)))
    return sorted(result, key=lambda item: (item.at, item.kind, item.key))


@dataclass(frozen=True)
class Emotion:
    at: float
    valence: float
    charge: float
    deviation: float = 0.
    apology: bool = False


def affect(db, on, start: float, end: float) -> list[Emotion]:
    values = []
    if on(Sensor.AFFECT):
        for at, value in db.execute("""
            SELECT at,json_extract(payload,'$.value') FROM foundation_event_log
            WHERE topic=? AND at BETWEEN ? AND ? AND json_extract(payload,'$.metric')='stress'
            AND json_extract(payload,'$.value') IS NOT NULL
        """, (EventName.OWNER_SIGNAL, start, end)):
            values.append(Emotion(at, -value, value))
        if table(db, 'inner_weather_decisions'):
            for at, v, a, s, intensity, b1, b2, b3 in db.execute("""
                SELECT at,json_extract(receipt,'$.mood.valence'),json_extract(receipt,'$.mood.arousal'),
                       json_extract(receipt,'$.mood.social_energy'),json_extract(receipt,'$.mood.intensity'),
                       json_extract(receipt,'$.baseline[0]'),json_extract(receipt,'$.baseline[1]'),
                       json_extract(receipt,'$.baseline[2]')
                FROM inner_weather_decisions WHERE action IN ('published','startup') AND at BETWEEN ? AND ?
            """, (start, end)):
                if all(type(value) in (int, float) for value in (v, a, s, intensity, b1, b2, b3)):
                    values.append(Emotion(at, v, intensity, dist((v, a, s), (b1, b2, b3))))
    if on(Sensor.RESIDUE) and table(db, 'residue_decisions'):
        for at, valence, hurt, apology in db.execute("""
            SELECT e.at,json_extract(e.payload,'$.valence'),json_extract(e.payload,'$.hurt'),
                   EXISTS (SELECT 1 FROM json_each(r.receipt,'$.charges') WHERE json_extract(value,'$.kind')='apology')
            FROM foundation_event_log e JOIN residue_decisions r ON r.id=json_extract(e.payload,'$.decision_id')
            WHERE e.topic=? AND e.at BETWEEN ? AND ?
        """, (EventName.RESIDUE_CHANGED, start, end)):
            values.append(Emotion(at, valence, max(hurt, abs(valence)), apology=bool(apology)))
    return sorted(values, key=lambda point: point.at)


def bond_markers(db, start: float, end: float) -> list[float]:
    return [r[0] for r in db.execute('SELECT at FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ? ORDER BY at',
                                    (EventName.BOND_TIER_UP, start, end))]


def curve(points: list[Emotion]) -> tuple[float, float, float] | None:
    if not points:
        return None
    peak = max(points, key=lambda point: point.charge)
    return points[0].valence, peak.valence, points[-1].valence


def clusters(items: list[Entry], now: datetime, gap: float, privacy: list[tuple[float, float]]):
    group = []
    for item in items:
        if any(a <= item.at < b for a, b in privacy):
            if group:
                yield group
                group = []
            continue
        if group and (item.at - group[-1].at >= gap
                      or datetime.fromtimestamp(item.at, now.tzinfo).date() != datetime.fromtimestamp(group[0].at, now.tzinfo).date()
                      or any(group[-1].at < b and a < item.at for a, b in privacy)):
            yield group
            group = []
        group.append(item)
    if group:
        yield group


def weighted(values: dict, weights: dict) -> float:
    return min(1., sum(values[name] * weight for name, weight in weights.items()) / sum(weights.values()))


@dataclass(frozen=True)
class Episode:
    title: str
    snapshots: tuple[str, ...]
    tags: tuple[str, ...]
    curve: tuple[float, float, float] | None
    outcome: str | None
    entities: tuple[str, ...]
    salience: float
    inputs: dict


def evaluate(items: list[Entry], now: datetime, cfg: LandmarkSettings, calendar: list[Scheduled],
             emotions: list[Emotion], bond: list[float], activity: list[dict], privacy: list[tuple[float, float]]) -> Episode:
    began, ended = items[0].at, items[-1].at
    window = cfg.emotion_window_seconds
    focus_start, focus_end = began - cfg.idle_gap_seconds, min(now.timestamp(), ended + cfg.idle_gap_seconds)
    for a, b in privacy:
        if b <= began:
            focus_start = max(focus_start, b)
        elif a >= ended:
            focus_end = min(focus_end, a)
    low, high = max(focus_start, began - window), min(focus_end, ended + window)
    mood = [e for e in emotions if low <= e.at <= high]
    all_tags = set().union(*(i.tags for i in items))
    if any(cfg.late_night.contains(datetime.fromtimestamp(i.at, now.tzinfo)) for i in items):
        all_tags.add('late_night')
    if any(e.apology for e in mood):
        all_tags.add('apology')
    raised = any(low <= at <= high for at in bond)
    if raised:
        all_tags.add('milestone')
    entity_names = dict.fromkeys(name for item in items for name in item.entities)
    stakes = 0.
    for row in calendar:
        if not began - cfg.attention_hours * HOUR <= row.due <= ended + cfg.attention_hours * HOUR:
            continue
        if any(has_phrase(words(i.text), row.title) or
               (row.subject and has_phrase(words(i.text), row.subject)) for i in items):
            all_tags.add(row.tag)
            all_tags.update(tags(row.title, cfg))
            entity_names.update(dict.fromkeys(row.entities))
            stakes = max(stakes, cfg.exam_stakes if row.tag == 'exam' else cfg.deadline_stakes)
    if not stakes:
        stakes = cfg.exam_stakes if 'exam' in all_tags else cfg.deadline_stakes if 'deadline' in all_tags else 0.
    mentions = Counter(term for item in items for term in set(words(name) for name in item.entities) | item.tags)
    focus = seconds((max(focus_start, row['start']), min(focus_end, row['end']))
                    for row in activity if row['category'] in WORK_CATEGORIES)
    importance = any(i.explicit for i in items)
    features = {
        'emotion': min(1., max((e.charge for e in mood), default=0.)), 'time': min(1., focus / (cfg.focus_minutes * MINUTE)),
        'stakes': stakes, 'repetition': min(1., max(0, max(mentions.values(), default=0) - 1) / cfg.repeat_mentions),
        'entities': min(1., len(entity_names) / cfg.entity_limit),
        'deviation': min(1., max((e.deviation for e in mood), default=0.) / cfg.deviation_scale),
        'bond': float(raised or 'apology' in all_tags), 'important': float(importance),
    }
    outcome = next((excerpt(i.outcome, cfg.excerpt_characters) for i in reversed(items) if i.outcome), None)
    result = bool(outcome and all_tags.intersection({'exam', 'deadline', 'win', 'launch'}))
    score = max(weighted(features, cfg.salience_weights), cfg.importance_floor if importance else 0.,
                cfg.outcome_floor if result else 0.)
    features['known_outcome'] = int(result)
    ordered = sorted(items, key=lambda i: (not i.explicit, not bool(i.tags), i.kind != OWNER, i.at))
    title = excerpt(ordered[0].text, cfg.title_characters)
    snapshots = tuple(dict.fromkeys(excerpt(i.text, cfg.excerpt_characters) for i in ordered))[:cfg.snapshot_limit]
    return Episode(title, snapshots, tuple(sorted(all_tags)), curve(mood), outcome, tuple(entity_names)[:cfg.entity_limit],
                   score, features)
