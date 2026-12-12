"""Local College records and minimized Activity inputs for Odds."""
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta

from core.alive_config import OddsType, OddsUnit
from services.college.models import Estimate, focus_key
from services.mind.cognition import redact

DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


def _local_date(value: str, now: datetime) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        return at.replace(tzinfo=now.tzinfo)
    return at.astimezone(now.tzinfo).replace(tzinfo=None) if now.tzinfo is None else at.astimezone(now.tzinfo)


@dataclass(frozen=True)
class Work:
    id: str
    title: str
    due: datetime
    kind: OddsType
    unit: OddsUnit
    size: float
    remaining: float | None
    target: tuple[str, str] | None
    actual: float | None
    done: bool
    estimated: bool


def _kind(row) -> OddsType:
    from services.college.work import is_exam

    title = row['what'].casefold()
    if is_exam(row) or re.search(r'\brevi(?:se|sion)\b', title):
        return 'revision'
    if re.search(r'\blab\b', title):
        return 'lab report'
    if re.search(r'\b(?:coding|code|programming)\b', title):
        return 'coding'
    if re.search(r'\b(?:reading|read)\b', title):
        return 'reading'
    return 'assignment'


def catalog(now: datetime) -> list[Work]:
    from services.proactive import deadlines

    rows = deadlines.load(include_done=True)
    if any(not row.get('id') for row in rows):
        # Promote legacy entries under the same file lock as College edits.
        with deadlines.edit():
            rows = deadlines.load(include_done=True)
            if any(not row.get('id') for row in rows):
                deadlines._save(rows, include_done=True)
    items = []
    for row in rows:
        estimate = Estimate.model_validate({k: row[k] for k in Estimate.model_fields if k in row})
        actual = _local_date(row['completed_at'], now).timestamp() if row.get('done') and row.get('completed_at') else None
        title = redact(' '.join(row['what'].split()))
        items.append(Work(row['id'], title, _local_date(row['due'], now), estimate.odds_type or _kind(row),
                          estimate.odds_unit if estimate.odds_size is not None else 'task',
                          estimate.odds_size or 1., estimate.odds_remaining,
                          focus_key(estimate.odds_focus) if estimate.odds_focus else None,
                          actual, bool(row.get('done')), estimate.odds_size is None))
    return items


def _terms(value: str) -> tuple[str, ...]:
    return tuple(w for w in re.findall(r'[^\W_]+', value.casefold()) if w not in {'the', 'a', 'an', 'my'})


def resolve(items: list[Work], reference: str, now: datetime) -> list[Work]:
    ref = reference.casefold().strip(' ?.!')
    if ref in ('today', 'tomorrow', *DAYS) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', ref):
        if ref in DAYS:
            day = now.date() + timedelta(days=(DAYS.index(ref) - now.weekday()) % 7)
        elif ref in {'today', 'tomorrow'}:
            day = now.date() + timedelta(days=int(ref == 'tomorrow'))
        else:
            day = datetime.fromisoformat(ref).date()
        return sorted((item for item in items if not item.done and item.due.date() == day), key=lambda i: i.due)
    words = _terms(ref)
    if not words:
        return []
    literal = [item for item in items if ref == item.id.casefold() or _terms(item.title) == words]
    matches = literal or [item for item in items if set(words).issubset(_terms(item.title))]
    active = [item for item in matches if not item.done]
    return active or matches


def measured_target(items: list[Work], window: dict) -> Work | None:
    """Find one explicit match. File bindings take precedence over app bindings."""
    title = window['title'].strip()
    ends = [len(title), *(m.start() for m in re.finditer(r' (?:-|–|—) ', title))]
    files = set()
    for end in ends:
        try:
            kind, name = focus_key(title[:end].strip())
        except ValueError:
            continue
        if kind == 'file':
            files.add(name)
    app = window['app'].casefold().removesuffix('.exe')
    active = [i for i in items if i.target is not None and not i.done]
    matches = [i for i in active if i.target[0] == 'file' and i.target[1] in files]
    if not matches:
        matches = [i for i in active if i.target == ('app', app)]
    return matches[0] if len(matches) == 1 else None


def class_blocks(now: datetime, end: datetime) -> list[tuple[float, float]]:
    from services.schedule_adapter import ScheduleAdapter

    adapter = ScheduleAdapter(now=lambda: now, strict=True)
    day, blocks = now.date(), []
    while day <= end.date():
        for row in adapter.classes_on(day):
            if row.start and row.end:
                blocks.append((row.start.replace(tzinfo=now.tzinfo).timestamp(), row.end.replace(tzinfo=now.tzinfo).timestamp()))
        day += timedelta(days=1)
    return blocks


def activity_rows(start: datetime, end: datetime) -> list[dict]:
    from services.plugin_runtime import current_manager
    from services.plugin_storage import Settings, user_data_dir

    manager = current_manager()
    tracker = manager.get_service('activity') if manager is not None else None
    if manager is not None and (tracker is None or tracker.paused()):
        return []
    root = manager.data_root if manager is not None else user_data_dir()
    directory = root / 'plugins' / 'activity'
    if tracker is None and Settings(directory / 'settings.json').get('activity', {}).get('paused'):
        return []
    path = directory / 'activity.sqlite3'
    if not path.is_file():
        return []
    start_at, end_at = start.timestamp(), end.timestamp()
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        return [dict(start=max(a, start_at), end=min(b, end_at), category=c)
                for a, b, c in db.execute('SELECT start,end,category FROM sessions WHERE end>? AND start<?',
                                          (start_at, end_at))]
