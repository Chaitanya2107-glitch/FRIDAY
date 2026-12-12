"""Deterministic allocation inside the timetable's effective free intervals."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
import hashlib
import math

from .practice import TOPICS

DEFAULT_SLEEP = ('23:00', '07:00')
_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Exam:
    id: str
    subject: str
    due: datetime
    topics: tuple[str, ...]
    weakness: float


@dataclass(frozen=True)
class Block:
    exam: Exam
    start: datetime
    end: datetime
    topic: str = ''
    saved: bool = False

    @property
    def id(self):
        return hashlib.sha256(f'{self.exam.id}|{self.start.isoformat()}|{self.end.isoformat()}'.encode()).hexdigest()[:24]

    @property
    def minutes(self):
        return int((self.end - self.start) / _MINUTE)

    @property
    def focus(self):
        return TOPICS[self.topic].name if self.topic in TOPICS else 'Review course notes'


def clock(day, value):
    return datetime.combine(day, time.fromisoformat(value))


def options(maximum=45, rest=10, daily=90):
    if any(type(n) is not int for n in (maximum, rest, daily)) or not 10 <= maximum <= 120 or not 5 <= rest <= 60 or not maximum <= daily <= 240:
        raise ValueError('Choose blocks of 10–120 minutes, breaks of 5–60 minutes, and a daily limit from one block to 240 minutes.')
    return maximum, rest, daily


def intervals(day, now, classes, busy, sleep):
    start, end = clock(day, '07:00'), clock(day, '22:00')
    left, right = (clock(day, t) for t in sleep)
    if left == right:
        raise ValueError('Sleep and wake times must differ.')
    asleep = [(left, right)] if left < right else [(clock(day, '00:00'), right), (left, clock(day + timedelta(days=1), '00:00'))]
    occupied = [*busy, *asleep]
    for row in classes:
        a, b = ((clock(day, row['start']), clock(day, row['end'])) if isinstance(row, dict) else (row.start, row.end))
        if a is None or b is None or b <= a:
            raise ValueError('A class has incomplete or invalid times. Check College Schedules.')
        occupied.append((a, b))
    cursor = max(start, now)
    for left, right in sorted(occupied):
        if cursor < min(left, end):
            yield cursor, min(left, end)
        cursor = max(cursor, right)
        if cursor >= end:
            return
    if cursor < end:
        yield cursor, end


def _slot(gaps, due, wanted, minimum):
    best = None
    for start, end in gaps:
        start = start.replace(second=0, microsecond=0) + timedelta(minutes=(5 - start.minute % 5) % 5 or (5 if start.second or start.microsecond else 0))
        length = min(wanted, int((min(end, due) - start) / _MINUTE))
        if length >= minimum and (best is None or length > best[1]):
            best = start, length
        if length == wanted:
            break
    return best


def allocate(exams, now, classes_on, *, busy=(), sleep=DEFAULT_SLEEP, maximum=45, rest=10, daily=90,
             completed=None, fixed=(), spent_today=0):
    """Greedily prioritize weak, near exams and fit each block before its exam."""
    maximum, rest, daily = options(maximum, rest, daily)
    exams = [exam for exam in exams if now < exam.due <= now + timedelta(days=366)]
    if not exams:
        return [], {}
    initial = {exam.id: maximum * (1 + math.ceil(3 * exam.weakness)) for exam in exams}
    remaining = {key: max(0, value - (completed or {}).get(key, 0)) for key, value in initial.items()}
    scheduled = {exam.id: 0 for exam in exams}
    pause = timedelta(minutes=rest)
    busy = list(busy)
    for block in fixed:
        if block.exam.id in remaining:
            remaining[block.exam.id] = max(0, remaining[block.exam.id] - block.minutes)
            scheduled[block.exam.id] += 1
        busy.append((block.start - pause, block.end + pause))
    for exam in exams:
        # shortcut: College stores exam start only; reserve the rest of that day until exam duration is available.
        busy.append((exam.due, clock(exam.due.date() + timedelta(days=1), '00:00')))
    proposed = []
    day = now.date()
    last_day = max(exam.due.date() for exam in exams)
    while day <= last_day and any(remaining.values()):
        rows = list(classes_on(day))
        budget = daily - sum(block.minutes for block in fixed if block.start.date() == day)
        if day == now.date():
            budget -= spent_today
        while budget >= 10:
            gaps = list(intervals(day, now, rows, busy, sleep))
            candidates = [exam for exam in exams if exam.due.date() >= day and remaining[exam.id] > 0]
            candidates.sort(key=lambda exam: (exam.due, -exam.weakness, exam.id))
            for exam in candidates:
                wanted = min(budget, maximum, remaining[exam.id])
                slot = _slot(gaps, exam.due, wanted, min(wanted, 15))
                if slot is None:
                    continue
                start, minutes = slot
                end = start + timedelta(minutes=minutes)
                topic = exam.topics[scheduled[exam.id] % len(exam.topics)] if exam.topics else ''
                proposed.append(Block(exam, start, end, topic))
                busy.append((start - pause, end + pause))
                remaining[exam.id] -= minutes
                scheduled[exam.id] += 1
                budget -= minutes
                break
            else:
                break
        day += timedelta(days=1)
    return sorted(proposed, key=lambda block: block.start), {key: minutes for key, minutes in remaining.items() if minutes}
