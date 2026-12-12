"""Minimized local inputs for Routine. Gaps in the desktop log remain unknown."""
from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from core.errors import FridayError
from services.activity.routine_model import Span, hours, runs
from services.schedule_facts_readonly import facts, readonly

CATEGORIES = {'coding': 'coding', 'writing': 'study', 'study': 'study', 'game': 'game',
              'media': 'media', 'chat': 'social', 'social': 'social', 'class': 'class'}
logger = logging.getLogger(__name__)


def activity(start: float, end: float, *, zone: tzinfo | None = None) -> list[Span]:
    from services.plugin_runtime import current_manager
    from services.plugin_storage import user_data_dir

    manager = current_manager()
    root = manager.data_root if manager is not None else user_data_dir()
    with readonly(root / 'plugins' / 'activity' / 'activity.sqlite3') as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='timeline_segments'").fetchone():
            return []
        rows = db.execute('SELECT start,end,category,idle,screen FROM timeline_segments '
                          'WHERE end>? AND start<? ORDER BY start', (start, end))
        spans = runs([Span(max(start, left), min(end, right),
                           ('away' if screen in {'off', 'locked'} else 'idle') if idle
                           else CATEGORIES.get(category, 'other'))
                      for left, right, category, idle, screen in rows if category != 'private'])
    if not any(span.state in {'away', 'idle'} for span in spans):
        return spans
    try:
        blocks = _confirmed_classes(spans[0].start, spans[-1].end, zone)
    except (FridayError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        logger.debug('Confirmed class history unavailable (%s)', type(error).__name__)
        return spans
    return _label_classes(spans, blocks) if blocks else spans


def active_desktop() -> bool:
    from services.activity_plugin import current

    tracker = current()
    if tracker is None:
        return False
    with tracker.lock:
        permitted = not tracker.closed and tracker.timeline_enabled()
        return bool(permitted and tracker.timeline.reading and not tracker.timeline.reading.idle)


@dataclass(frozen=True)
class Block:
    start: float
    end: float
    kind: str


def _confirmed_classes(start: float, end: float, zone: tzinfo | None) -> list[Block]:
    from services.proactive import attendance, timetable

    first = datetime.fromtimestamp(start, zone).date()
    last = datetime.fromtimestamp(end, zone).date()
    first_day, last_day = first.isoformat(), last.isoformat()
    data = attendance.load()
    present = defaultdict(set)
    for row in data['records']:
        day = row['date']
        if row.get('attended') is True and first_day <= day <= last_day and day not in data['holidays']:
            present[day].add((row['subject'], row['start']))
    if not present:
        return []
    known = facts()
    blocks = []
    for day, confirmed in present.items():
        for row in timetable.classes_for_date(date.fromisoformat(day), known=known):
            if (row['subject'], row['start']) in confirmed:
                left, right = (datetime.fromisoformat(day + 'T' + row[key]).replace(tzinfo=zone).timestamp()
                               for key in ('start', 'end'))
                if left < right:
                    blocks.append(Block(left, right, 'class'))
    return sorted(blocks, key=lambda block: block.start)


def _label_classes(spans: list[Span], blocks: list[Block]) -> list[Span]:
    """Attendance labels observed away/idle time. Keep active observations and privacy gaps."""
    result = []
    first = 0
    for row in spans:
        if row.state not in {'away', 'idle'}:
            result.append(row)
            continue
        while first < len(blocks) and blocks[first].end <= row.start:
            first += 1
        cursor = row.start
        for i in range(first, len(blocks)):
            block = blocks[i]
            if block.start >= row.end:
                break
            left, right = max(cursor, block.start), min(row.end, block.end)
            if left < right:
                if cursor < left:
                    result.append(Span(cursor, left, row.state))
                result.append(Span(left, right, 'class'))
                cursor = right
        if cursor < row.end:
            result.append(Span(cursor, row.end, row.state))
    return runs(result)


def schedule(now: datetime, exam_minutes: int, *, days: int = 1) -> list[Block]:
    from services.college.work import is_exam
    from services.proactive.deadlines import load
    from services.schedule_adapter import ScheduleAdapter

    def local(at):
        return at.replace(tzinfo=now.tzinfo).timestamp()

    first = now.date()
    # Use the existing effective timetable read, including dated changes and holidays.
    adapter = ScheduleAdapter(now=lambda: now, strict=True)
    classes = adapter.classes_between(first, days)
    blocks = [Block(local(row.start), local(row.end), 'class')
              for row in classes if row.start is not None and row.end is not None]
    last = first + timedelta(days=days)
    today = datetime.combine(first, time.min)
    try:
        deadlines = load(include_done=True)
    except FridayError as error:
        raise ValueError('Saved exams are unavailable.') from error
    for row in deadlines:
        if is_exam(row):
            exam = datetime.fromisoformat(row['due'])
            end = exam + timedelta(minutes=exam_minutes)
            if exam.date() < last and end > today:
                blocks.append(Block(local(max(exam, today)), local(end), 'exam'))
    return sorted(blocks, key=lambda block: block.start)


def schedule_slots(blocks: list[Block], now: datetime, minimum_minutes: int) -> dict[int, str]:
    from services.activity.routine_model import slot

    result = {}
    for block in blocks:
        for when, seconds, _ in hours(block.start, block.end, now.tzinfo):
            key = slot(when)
            if seconds >= minimum_minutes * 60 and result.get(key) != 'exam':
                result[key] = block.kind
    return result
