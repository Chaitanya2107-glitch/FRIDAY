"""Local-only commands and calendar grammar for the Windows activity timeline."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from itertools import chain
from typing import NamedTuple

from plugins.activity.timeline import TimelineSettings, interpret

LOCAL_ONLY = 'Activity timeline commands are available in the desktop Island and local FRIDAY CLI.'
FORMAT_HELP = 'Try “yesterday around 9pm”, “this morning”, or “2026-12-09 at 21:00”.'
WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
NUMBERS = ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten')
RELATIVE = re.compile(rf"(\d{{1,3}}|{'|'.join(NUMBERS)}) days? ago(?: |$)")
WEEKDAY = re.compile(rf"(last |this |on )?({'|'.join(WEEKDAYS)})(?: |$)")
CLOCK = re.compile(r'(?:(?:at|around|about) )?(noon|midnight|\d{1,2}(?::\d{2})? *(?:[ap]\.?m\.?)?)')
ASK = re.compile(r'(?:reconstruct|what was i (?:doing|working on))(?=$|\s)(?: (.*))?')
CONTROL = {'pause logging': 'off', 'resume logging': 'on', 'activity logging off': 'off',
           'activity logging on': 'on', 'activity logging status': 'status'}


class Command(NamedTuple):
    name: str
    phrase: str = ''


def match(text: str) -> Command | None:
    text = ' '.join(text.casefold().strip().lstrip('/').split()).rstrip(' ?.!')
    text = re.sub(r'^(?:(?:hey |ok(?:ay)? )?friday[,\s]+|please )+', '', text).lstrip('/')
    if text in CONTROL:
        return Command('logging', CONTROL[text])
    if text in {'why activity timeline', 'why activity logging', 'why did you mark that as focus'}:
        return Command('why')
    if text == 'wipe-range' or text.startswith('wipe-range '):
        return Command('wipe', text.removeprefix('wipe-range').strip())
    if found := ASK.fullmatch(text):
        return Command('reconstruct', found[1] or '')
    return None


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    point: datetime | None = None

    def bounds(self) -> tuple[float, float]:
        return self.start.timestamp(), self.end.timestamp()


def _local_time(day: date, now: datetime, hour: int = 0, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=now.tzinfo)


def _calendar_day(text: str, today: date) -> tuple[date, str]:
    for word, offset in (('day before yesterday', 2), ('yesterday', 1), ('today', 0)):
        if text == word or text.startswith(word + ' '):
            return today - timedelta(days=offset), text[len(word):].strip()
    if found := RELATIVE.match(text):
        offset = int(found[1]) if found[1].isdigit() else NUMBERS.index(found[1])
        return today - timedelta(days=offset), text[found.end():]
    if found := WEEKDAY.match(text):
        offset = (today.weekday() - WEEKDAYS.index(found[2])) % 7
        if offset == 0 and found[1] == 'last ':
            offset = 7
        return today - timedelta(days=offset), text[found.end():]
    if found := re.match(r'(?:on )?(\d{4}-\d{2}-\d{2})(?:[ t]|$)', text):
        return date.fromisoformat(found[1]), text[found.end():]
    return today, text


def parse_window(phrase: str, now: datetime, settings: TimelineSettings, *,
                 exam: Callable[[datetime], datetime | None] | None = None) -> Window:
    phrase = ' '.join(phrase.casefold().replace(',', ' ').split()).rstrip('?!')
    if phrase.startswith('from '):
        start, end = _range(phrase[5:], now, settings, exam)
        return Window(start, end)
    return _reference(phrase, now, settings, exam)


def _reference(phrase: str, now: datetime, settings: TimelineSettings, exam=None) -> Window:
    if phrase in {'before the exam', 'before my exam', 'before exam'}:
        at = (exam or recent_exam)(now)
        if at is None:
            raise ValueError('I could not find a past exam in your saved deadlines. Give a date or time.')
        return Window(at - timedelta(hours=settings.exam_hours), at)
    phrase = {'last night': 'yesterday night', 'tonight': 'today night'}.get(phrase, phrase)
    try:
        day, rest = _calendar_day(phrase, now.date())
        rest = rest.removeprefix('this ').removeprefix('in the ').removeprefix('in ')
        if not rest and phrase:
            return Window(_local_time(day, now), _local_time(day + timedelta(days=1), now))
        if rest in settings.dayparts:
            start, end = settings.dayparts[rest]
            return Window(_local_time(day, now, start), _local_time(day + timedelta(days=end < start), now, end))
        if found := CLOCK.fullmatch(rest):
            value = found[1].replace(' ', '').replace('.', '')
            if value in {'noon', 'midnight'}:
                hour, minute = (12, 0) if value == 'noon' else (0, 0)
            else:
                clock = re.fullmatch(r'(\d{1,2})(?::(\d{2}))?([ap]m)?', value)
                hour, minute, half = int(clock[1]), int(clock[2] or 0), clock[3]
                if half:
                    if not 1 <= hour <= 12:
                        raise ValueError()
                    hour = hour % 12 + (12 if half == 'pm' else 0)
                elif 1 <= hour <= 11 and clock[2] is None:
                    hour += 12  # Match FRIDAY's deadline convention for bare hours.
            at = _local_time(day, now, hour, minute)
            margin = timedelta(minutes=settings.around_minutes)
            return Window(at - margin, at + margin, at)
    except (OverflowError, ValueError):
        pass
    raise ValueError(FORMAT_HELP)


def _range(phrase: str, now: datetime, settings: TimelineSettings, exam=None) -> tuple[datetime, datetime]:
    first, separator, last = phrase.partition(' to ')
    if separator:
        left = _reference(first, now, settings, exam)
        right = _reference(last, now, settings, exam)
        start, end = left.point or left.start, right.point or right.end
    else:
        window = _reference(first, now, settings, exam)
        start, end = window.start, window.end
    if end.timestamp() <= start.timestamp():
        raise ValueError('Give an end time after the start time.')
    return start, end


def recent_exam(now: datetime) -> datetime | None:
    from services.college.work import is_exam
    from services.proactive.deadlines import load

    dates = []
    for item in load(include_done=True):
        try:
            if not is_exam(item):
                continue
            due = datetime.fromisoformat(item['due'])
            if due.tzinfo is None:
                due = due.replace(tzinfo=now.tzinfo)
            elif now.tzinfo is None:
                due = due.astimezone().replace(tzinfo=None)
            else:
                due = due.astimezone(now.tzinfo)
            if due.timestamp() <= now.timestamp():
                dates.append(due)
        except (KeyError, TypeError, ValueError):
            continue
    return max(dates, key=datetime.timestamp, default=None)


def reply(text: str, *, ok: bool = True, kind: str = 'activity_command', **data) -> dict:
    return dict(ok=ok, text=text, kind=kind, private=True, allow_speech=False,
                provider='local', model='activity_timeline', **data)


def execute(command: Command) -> dict:
    from services.activity_plugin import current
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    if remote_request.get() or remote_origin.get() or conversation_only.get():
        return reply(LOCAL_ONLY, ok=False)
    activity = current()
    if activity is None or activity.timeline is None:
        return reply('Local activity timeline is unavailable. Check the Activity plugin and its configuration.', ok=False)
    try:
        with activity.lock:
            if activity.closed or activity.api.stop_event.is_set():
                return reply('The Activity plugin is restarting. Try the command again.', ok=False)
            activity.policy.reload()
            return _execute(activity, command)
    except (OSError, sqlite3.Error) as error:
        activity.api.log.warning('Activity timeline command failed (%s)', type(error).__name__)
        return reply('FRIDAY could not access local activity history.', ok=False)


def _execute(activity, command: Command) -> dict:
    timeline = activity.timeline
    now = activity.clock.now()
    stamp = now.timestamp()
    settings = timeline.settings
    if command.name == 'why':
        return reply(f'{timeline.last_decision} Changes start a new segment. Focus requires '
                     f'{settings.focus_minutes:g} minutes of uninterrupted activity, or '
                     f'{settings.typing_focus_minutes:g} with steady typing if Tells is enabled.')
    if command.name == 'logging':
        if command.phrase != 'status':
            enabled = command.phrase == 'on'
            activity.pause(not enabled, timeline_enabled=enabled)
            timeline.record_decision('logging permission changed', stamp, chosen='enable' if enabled else 'pause',
                                     enabled=activity.timeline_enabled())
        enabled = activity.timeline_enabled()
        return reply('Activity logging is on.' if enabled else 'Activity logging is paused.',
                     kind='activity_logging', logging_enabled=enabled)
    try:
        if command.name == 'wipe':
            start, end = _range(command.phrase.removeprefix('from '), now, settings)
            low, high = start.timestamp(), min(end.timestamp(), stamp)
            if high <= low:
                raise ValueError('Use a time range that includes past activity.')
            count = activity.wipe_range(low, high, stamp)
            timeline.record_decision('range wiped', stamp, chosen='delete', start=low, end=high, affected=count)
            return reply('Activity in that range was wiped.', kind='activity_wiped',
                         activity_wiped={'start': low, 'end': high})
        start, end = parse_window(command.phrase, now, settings).bounds()
        if end - start > timedelta(days=settings.query_days, hours=1).total_seconds():
            raise ValueError(f'Choose a range up to {settings.query_days} days long.')
        query_start, query_end = max(start, timeline.cutoff(now)), min(end, stamp)
        rows = (activity.store.timeline_rows(query_start, query_end, limit=settings.query_segment_limit + 1)
                if query_start < query_end else [])
        if len(rows) > settings.query_segment_limit:
            raise ValueError('That window has too many activity changes to display. Try a shorter time range.')
    except ValueError as error:
        timeline.record_decision('time range rejected', stamp, chosen='request a narrower or valid range')
        return reply(str(error), ok=False)
    typing = []
    if rows:
        try:
            from services.mind.tells import steady_typing

            typing = steady_typing(query_start, query_end, settings.typing_keys_per_minute)
        except (ImportError, OSError, sqlite3.Error) as error:
            activity.api.log.debug('Activity timeline used dwell without typing evidence (%s)', type(error).__name__)
    activities, summary = interpret(rows, settings, typing)
    blocks = iter(block for activity_group in activities for block in activity_group['focus_blocks'])
    block = next(blocks, None)
    for row in rows:
        while block is not None and block[1] <= row['start']:
            block = next(blocks, None)
        if block is not None and block[0] <= row['start'] and row['end'] <= block[1]:
            row['focus'] = True
    timeline.record_decision('activity reconstructed', stamp, chosen='display', start=start, end=end,
                             segments=len(rows), groups=len(activities), typing_windows=len(typing),
                             focus_groups=sum(bool(group['focus_blocks']) for group in activities), **summary)
    return reply('Activity timeline' if rows else 'No activity was recorded in this window.',
                 kind='activity_timeline', wire_page_chars=settings.wire_page_chars,
                 activity_timeline={'start': start, 'end': end, 'segments': rows, 'summary': summary,
                                    'logging_enabled': activity.timeline_enabled()})


def segment_pages(segments: list[dict], limit: int):
    """Keep JSON frames below the Island limit, including escaped Unicode and framing."""
    page = []
    size = 256  # Frame keys, request ID, brackets and separators.
    for row in segments:
        chars = len(json.dumps(row, ensure_ascii=True)) + 2
        if page and size + chars > limit:
            yield page
            page, size = [], 256
        page.append(row)
        size += chars
    if page:
        yield page


async def island_command(text: str, request_id: str, ws, send) -> bool:
    command = match(text)
    if command is None:
        return False
    result = await asyncio.to_thread(execute, command)
    if timeline := result.get('activity_timeline'):
        pages = segment_pages(timeline['segments'], result.pop('wire_page_chars'))
        first, second = next(pages, []), next(pages, None)
        if second is not None:
            for page in chain((first, second), pages):
                await send(ws, 'activity_timeline_chunk', request_id, segments=page)
            timeline['segments'] = []
    await send(ws, 'command_result', request_id, **result)
    return True


def cli(text: str) -> int:
    """Use the same authenticated local bridge as the Island, with no chat or pipe fallback."""
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect

    from services.friday_island_server.config import load_config

    try:
        connection = load_config().connection
        with connect(f'ws://127.0.0.1:{connection.port}', origin='tauri://localhost',
                     proxy=None, open_timeout=3) as ws:
            ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'hello', 'token': connection.token}))
            handshake = json.loads(ws.recv(timeout=5))
            if handshake.get('type') != 'handshake' or handshake.get('ok') is not True:
                print('Could not authenticate the local Island bridge.')
                return 1
            ws.send(json.dumps({'v': 1, 'type': 'command', 'id': 'timeline', 'text': text}))
            segments = []
            while True:
                frame = json.loads(ws.recv(timeout=15))
                if frame.get('id') != 'timeline':
                    continue
                if frame.get('type') == 'activity_timeline_chunk':
                    segments.extend(frame['segments'])
                    continue
                if frame.get('type') in {'command_result', 'error'}:
                    break
    except (OSError, ValueError, WebSocketException):
        print('The local Island bridge is unavailable. Start FRIDAY and try again.')
        return 1
    print(frame.get('text', 'Activity request completed.'))
    if timeline := frame.get('activity_timeline'):
        from plugins.activity.commands import duration

        def when(at):
            return datetime.fromtimestamp(at, tz=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S')

        print(f"{when(timeline['start'])} to {when(timeline['end'])}")
        for row in segments or timeline['segments']:
            parts = [row['app'] or row['screen'], row['title'], row['file'],
                     ' / '.join(filter(None, (row['media_title'], row['media_artist'])))]
            focus = ', focus' if row.get('focus') else ''
            print(f"{when(row['start'])}  {duration(row['end'] - row['start'])}  "
                  f"[{row['category']}{focus}] {' | '.join(dict.fromkeys(filter(None, parts)))}")
        summary = timeline['summary']
        first, last = (when(summary[field]) if summary[field] is not None else '—'
                       for field in ('first_activity', 'last_activity'))
        print(f"Longest focus {duration(summary['longest_focus_seconds'])} · App switches {summary['switches']} "
              f"· First {first} · Last {last}")
        if not timeline['logging_enabled']:
            print('Activity logging is paused. Use friday activity logging on to enable it.')
    return 0 if frame.get('ok') is True else 1
