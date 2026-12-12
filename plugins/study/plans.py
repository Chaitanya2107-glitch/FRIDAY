"""Local study-plan workflow, confirmed calendar events and focus completion."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cache
import hashlib
import re
import sqlite3
from uuid import uuid4

from services.study import planner, practice

_NOTE = 'FRIDAY study exam '


def _exam_tag(identity):
    return hashlib.sha256(identity.encode()).hexdigest()


def exams_for(now, beliefs):
    from services.mind.graph import graph
    from services.mind.graph_sources import work_node
    from services.proactive import timetable
    from services.schedule_adapter import ScheduleAdapter

    rows = ScheduleAdapter(now=lambda: now, strict=True).upcoming_exams(366)
    try:
        view = graph.view() if rows and graph.path.is_file() else None
    except (OSError, sqlite3.Error):
        view = None
    exams = []
    for row in rows:
        topic_keys = practice.exam_topics(row, timetable.aliases(row.subject))
        if view and not practice.topics_for(row.title, named_only=True):
            node = work_node(view, row.id, row.title)
            related = ([node] if node else []) + view.resolve(row.subject, ('course',), fuzzy=False)
            hints = tuple(dict.fromkeys(key for current in related for direction in (False, True)
                         for topic, _ in view.neighbors(current['id'], ('part_of', 'related_to'), reverse=direction, kinds=('topic',))
                         for key in practice.topics_for(topic['name'], named_only=True)))
            if hints:
                topic_keys = hints
        estimate = lambda topic: practice.weakness(beliefs.get(topic), now.timestamp())
        topic_keys = tuple(sorted(topic_keys, key=estimate, reverse=True))
        weakness = sum(map(estimate, topic_keys)) / len(topic_keys) if topic_keys else .5
        exams.append(planner.Exam(row.id, row.subject or row.title, row.due_at, topic_keys, weakness))
    return exams


@dataclass
class Availability:
    classes: object
    busy: list
    sleep: tuple
    events: dict
    scene: str | None


def availability(now):
    from services.college import catalogs, models, store
    from services.mind import care, goals
    from services.mind.cognition import cognition
    from services.proactive import timetable
    from services.schedule_adapter import ScheduleAdapter
    from services.schedule_facts_readonly import facts

    if not timetable.path.is_file():
        raise ValueError('Save your weekly timetable in College Schedules before planning study time.')
    for row in store.read(timetable.path, []):
        if not isinstance(row, dict):
            raise ValueError('A timetable row is invalid. Check College Schedules.')
        models.Slot.model_validate({key: value for key, value in row.items() if key in models.Slot.model_fields})
    classes = cache(ScheduleAdapter(now=lambda: now, facts_reader=cache(facts), strict=True).classes_on)
    events = catalogs.events()
    busy = [(datetime.fromisoformat(r['date'] + 'T' + r['start']), datetime.fromisoformat(r['date'] + 'T' + r['end']))
            for r in events['items'] if r['end']]
    for row in events['items']:
        if not row['end']:
            start = datetime.fromisoformat(row['date'] + 'T' + row['start'])
            busy.append((start, start + timedelta(minutes=1)))
    if cognition.path.is_file():
        busy.extend((datetime.fromisoformat(row['definition']['start']), datetime.fromisoformat(row['definition']['end']))
                    for row in goals._memory().private_commitments('study_block'))
    sleep = care.store().settings('sleep')
    return Availability(classes, busy, ((sleep['definition']['limit'], sleep['definition']['wake']) if sleep else planner.DEFAULT_SLEEP),
                        events, goals._scene(now))


def _fits(block, now, source, exams):
    if source.scene in {'exam', 'sleep'} and block.start.date() == now.date():
        return False
    if any(exam.due.date() == block.start.date() and exam.due < block.end for exam in exams):
        return False
    first = max(now, block.start)
    return first < block.end and any(a <= first and block.end <= b for a, b in planner.intervals(
        block.start.date(), first, source.classes(block.start.date()), source.busy, source.sleep))


def _saved(source, exams, outcomes, now):
    tags = {_exam_tag(exam.id): exam for exam in exams}
    for row in source.events['items']:
        marker, _, topic = row['notes'].partition('\n')
        if not marker.startswith(_NOTE) or not row['end'] or (exam := tags.get(marker[len(_NOTE):])) is None:
            continue
        start, end = (datetime.fromisoformat(row['date'] + 'T' + row[key]) for key in ('start', 'end'))
        block = planner.Block(exam, start, end, topic, saved=True)
        other = list(source.busy)
        other.remove((start, end))
        if end > now and end <= exam.due and block.id not in outcomes and _fits(block, now, replace(source, busy=other), exams):
            yield block


def action(kind, label, **payload):
    return {'id': kind, 'label': label, 'payload': payload}


def _binding(block):
    return dict(id=block.id, exam=block.exam.id, start=block.start.isoformat(), end=block.end.isoformat(), minutes=block.minutes)


class Plans:
    def __init__(self, api, beliefs, *, clock=datetime.now):
        self.api, self.beliefs, self.clock = api, beliefs, clock
        self.blocks, self.page, self.pending = [], 0, None
        self.unplaced = {}
        self.settings = (45, 10, 90)
        self.sleep = planner.DEFAULT_SLEEP

    def _outcomes(self):
        return self.api.settings.get('block_outcomes', {})

    def refresh(self, settings=None):
        self.pending = None
        if settings is not None:
            self.settings = settings
        now = self.clock()
        exams = exams_for(now, self.beliefs())
        if not exams:
            self.blocks, self.unplaced = [], {}
            return
        source = availability(now)
        maximum, rest, daily = self.settings
        self.sleep = source.sleep
        outcomes = self._outcomes()
        fixed = list(_saved(source, exams, outcomes, now))
        # Keep an in-progress proposal addressable while it can still be finished.
        current = {exam.id: exam for exam in exams}
        fixed += [planner.Block(current[b.exam.id], b.start, b.end, b.topic) for b in self.blocks
                  if not b.saved and b.id not in outcomes and b.exam.id in current and b.start < now < b.end and _fits(b, now, source, exams)]
        completed, spent_today = defaultdict(int), 0
        pause = timedelta(minutes=rest)
        for row in outcomes.values():
            start, end = (datetime.fromisoformat(row[key]) for key in ('start', 'end'))
            if end + pause > now:
                source.busy.append((start - pause, end + pause))
            if row['status'] == 'finished':
                completed[row['exam']] += row['minutes']
                if start.date() == now.date():
                    spent_today += row['minutes']
        if source.scene in {'exam', 'sleep'}:
            source.busy.append((now, planner.clock(now.date() + timedelta(days=1), '00:00')))
        proposed, unplaced = planner.allocate(exams, now, source.classes, busy=source.busy, sleep=source.sleep,
            maximum=maximum, rest=rest, daily=daily, completed=completed, fixed=fixed, spent_today=spent_today)
        self.blocks = sorted([*fixed, *proposed], key=lambda block: block.start)
        self.unplaced = {exam.subject: unplaced[exam.id] for exam in exams if exam.id in unplaced}

    def _day(self):
        days = sorted({block.start.date() for block in self.blocks})
        if not days:
            return [], days
        self.page = min(max(0, self.page), len(days) - 1)
        return [block for block in self.blocks if block.start.date() == days[self.page]], days

    def show(self, notice=''):
        blocks, days = self._day()
        maximum, rest, daily = self.settings
        actions = []
        if not blocks:
            text = 'No study blocks fit the remaining exam dates.' if self.unplaced else 'No upcoming exam preparation is waiting. Add exams in College Schedules to plan.'
        else:
            text = f'{days[self.page]:%A, %d %b} ({self.page+1}/{len(days)})\n'
            text += '\n'.join(f'{i}. {b.start:%H:%M}–{b.end:%H:%M} {b.exam.subject}' + (' (on calendar)' if b.saved else '')
                              + f'\n   {b.focus}. Exam {b.exam.due:%d %b, %H:%M}. Estimated weakness {b.exam.weakness:.0%}.'
                              for i, b in enumerate(blocks, 1))
            text += (f'\nNew blocks use up to {maximum} min, with {rest} min breaks and {daily} min/day. Sleep {self.sleep[0]}–{self.sleep[1]}.\n'
                     'Say “review study block 1”, “start study block 1”, “finished study block 1” or “missed study block 1”.')
            if self.page:
                actions.append(action('page', 'Previous day', page=self.page - 1))
            if self.page < len(days) - 1:
                actions.append(action('page', 'Next day', page=self.page + 1))
            actions.extend(action('review', f'Review block {i}', block=b.id) for i, b in enumerate(blocks[:3], 1) if not b.saved)
        if self.unplaced:
            text += '\nTime still to fit: ' + ', '.join(f'{name} {minutes} min' for name, minutes in self.unplaced.items()) + '.'
        text = (notice + '\n' + text if notice else text)[:3900]
        self.api.show_card('Study plan', text, actions, ttl_s=180)
        return text

    def block(self, number=1, *, identity=None):
        if identity is not None:
            match = next((block for block in self.blocks if block.id == identity), None)
        else:
            rows, _ = self._day()
            match = rows[number-1] if 1 <= number <= len(rows) else None
        if match is None:
            raise ValueError('Choose a block from the current study plan.')
        return match

    def review(self, block):
        now = self.clock()
        if block.saved or block.start < now:
            raise ValueError('Choose a future block that is still a proposal.')
        source = availability(now)
        exams = exams_for(now, self.beliefs())
        if not any(exam.id == block.exam.id and exam.due >= block.end for exam in exams) or not _fits(block, now, source, exams):
            raise ValueError('The block no longer fits. Ask for a new study plan.')
        token = uuid4().hex
        self.pending = (token, block, now + timedelta(minutes=2), source.events['revision'])
        message = (f'Add {block.exam.subject} on {block.start:%A, %d %b at %H:%M}–{block.end:%H:%M} '
                   f'to College Schedules? {block.focus}. Say “confirm study block” or “cancel study block”.')
        self.api.show_card('Add study block?', message, [action('confirm', 'Add to calendar', token=token),
                           action('cancel', 'Cancel', token=token)], ttl_s=120)
        return message

    def confirm(self, token=None):
        from services.college import catalogs
        from services.proactive import class_sessions, timetable

        if self.pending is None or token is not None and token != self.pending[0]:
            raise ValueError('Review a proposed study block first.')
        _, block, expiry, revision = self.pending
        self.pending = None
        now = self.clock()
        if now >= expiry or now > block.start:
            raise ValueError('That proposal expired. Review a future block.')
        with timetable.edit(), class_sessions.edit():  # Class changes and deadlines share the second lock.
            exams = exams_for(now, self.beliefs())
            source = availability(now)
            current = next((exam for exam in exams if exam.id == block.exam.id and exam.due >= block.end), None)
            if current is None or not _fits(block, now, source, exams) or source.events['revision'] != revision:
                raise ValueError('The timetable, exam or calendar changed. Review a fresh study plan.')
            self.api._active()
            catalogs.change_event(None, dict(title=f'Study: {current.subject}'[:120], date=block.start.date().isoformat(),
                start=f'{block.start:%H:%M}', end=f'{block.end:%H:%M}', notes=_NOTE + _exam_tag(current.id) + '\n' + block.topic), revision)
        self.blocks = [planner.Block(b.exam, b.start, b.end, b.topic, saved=True) if b.id == block.id else b for b in self.blocks]
        return self.show('Added to College Schedules.')

    def cancel(self, token=None):
        if token is not None and (self.pending is None or token != self.pending[0]):
            raise ValueError('That proposal expired.')
        self.pending = None
        return self.show('Calendar proposal cancelled.')

    def start(self, block):
        now = self.clock()
        if not block.start <= now < block.end or block.id in self._outcomes():
            raise ValueError('Start the block during its planned time.')
        source = availability(now)
        if block.saved:
            source.busy.remove((block.start, block.end))
        exams = exams_for(now, self.beliefs())
        if not any(exam.id == block.exam.id and exam.due >= block.end for exam in exams) or not _fits(block, now, source, exams):
            raise ValueError('The block no longer fits your timetable. Ask for a new study plan.')
        focus = self.api.get_service('focus')
        if focus is None:
            raise ValueError('The focus timer is unavailable. Say “finished study block” after studying.')
        previous = self.api.settings.get('running_block')
        if previous and self._reconcile_focus(previous, focus, now):
            previous = None
        binding = _binding(block)
        self.api.settings.set('running_block', binding)
        try:
            value = focus.start((block.end - now).total_seconds() / 60, f'Study {block.exam.subject}'[:120], owner='study:' + block.id)
            if not value['ok']:
                raise ValueError(value['text'])
        except (RuntimeError, OSError, ValueError):
            self.api.settings.set('running_block', previous)
            raise
        self.api.settings.set('running_block', {**binding, 'session': value.get('data', {}).get('session_id')})
        return value['text']

    def record(self, block, status, *, minutes=None):
        return self._record(_binding(block), status, minutes=minutes)

    def _record(self, binding, status, *, minutes=None):
        now = self.clock()
        if status == 'finished' and now < datetime.fromisoformat(binding['start']):
            raise ValueError('That block has not started.')
        old = self._outcomes()
        if binding['id'] in old:
            raise ValueError('That block has already been recorded.')
        cutoff = now - timedelta(days=366)
        outcomes = {key: row for key, row in old.items() if datetime.fromisoformat(row['end']) > cutoff}
        outcomes[binding['id']] = {key: binding[key] for key in ('exam', 'start', 'end', 'minutes')}
        outcomes[binding['id']].update(status=status, minutes=binding['minutes'] if minutes is None else min(binding['minutes'], minutes))
        self.api.settings.set('block_outcomes', outcomes)
        self.refresh()
        return self.show('Finished block recorded. Plan updated.' if status == 'finished' else 'Missed block recorded. Plan updated.')

    def _finish_focus(self, binding, completed, minutes):
        if binding['id'] not in self._outcomes():
            self._record(binding, 'finished' if completed else 'missed', minutes=max(0, round(minutes)))
        self.api.settings.set('running_block', None)

    def focus_done(self, event):
        binding = self.api.settings.get('running_block')
        data = event['payload']
        if not binding or event['plugin_id'] != 'focus' or data.get('owner') != 'study:' + binding['id'] or data.get('phase') != 'focus':
            return
        if binding.get('session') and data.get('session_id') != binding['session']:
            return
        self._finish_focus(binding, data.get('completed') is True, data['elapsed_s'] / 60)

    def _reconcile_focus(self, binding, focus, now):
        owner = 'study:' + binding['id']
        if now >= datetime.fromisoformat(binding['end']) and focus.snapshot()['owner'] == owner:
            self.api._active()
            focus.stop(owner=owner)  # Focus records completion first if the countdown already ended.
        if binding.get('session'):
            with focus.lock:
                recorded = next((row for row in reversed(focus.data['history']) if row['session_id'] == binding['session']), None)
            if recorded:
                self._finish_focus(binding, recorded['completed'], recorded['minutes'])
                return True
        return False

    def tick(self):
        now = self.clock()
        if self.pending and self.pending[2] <= now:
            self.pending = None
        if (binding := self.api.settings.get('running_block')) and (focus := self.api.get_service('focus')):
            self._reconcile_focus(binding, focus, now)
        if any(b.end <= now for b in self.blocks):
            self.refresh()
            if self.blocks and availability(now).scene not in {'sleep', 'exam'}:
                self.show('A study block elapsed. Plan updated.')

    def coaching_hint(self, goal, now):
        source = goal.get('source', {})
        if source.get('kind') != 'focus':
            return ''
        words = practice.words(source.get('label') or goal['title'])
        topics = practice.topics_for(words)
        blocks = [b for b in self.blocks if b.start >= now and (b.topic in topics or practice.words(b.exam.subject) in words)]
        if not blocks and source.get('category') == 'study' and not topics:
            blocks = [b for b in self.blocks if b.start >= now]
        if not blocks:
            return ''
        block = blocks[0]
        return f'Next exam study block: {block.exam.subject}, {block.start:%d %b at %H:%M}, {block.minutes} min' + (
            ' (on calendar).' if block.saved else ' (proposed).')
