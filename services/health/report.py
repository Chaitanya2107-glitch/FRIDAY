"""Local status reports and model-free, owner-budgeted recovery notices."""

import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil

from core.config import config
from core.logger import logger
from services import settings_store
from services.automation.command_words import normalize_command
from services.automation.results import ActionResult
from services.health.watchdog import LABELS, watchdog
from services.mind import signature

_TITLE = 'F.R.I.D.A.Y'
_CLOCK = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_BACKUP_SUFFIXES = {'.zip', '.7z', '.bak', '.sqlite', '.db'}
REPORT_COMMANDS = {'status', 'sitrep', 'report', 'status report'}
PRIVATE_MEMORY = 'Read the local status report privately.'


def _path():
    return config.MEMORY_DIR / 'health.json'


def _read():
    path = _path()
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Invalid health settings. The file was preserved.')
    return value


def _scheduled_time(value):
    value = value.get('report_time', os.getenv('FRIDAY_STATUS_REPORT_TIME', ''))
    return value if isinstance(value, str) and _CLOCK.fullmatch(value) else ''


def report_time():
    try:
        return _scheduled_time(_read())
    except (OSError, ValueError):
        return ''


@settings_store.synchronized
def set_report_time(value):
    if not isinstance(value, str) or value and not _CLOCK.fullmatch(value):
        raise ValueError('Choose a 24-hour time such as 19:30, or turn off the daily status report.')
    settings_store.save(_path(), _read() | {'report_time': value})
    return value


def _backup(root):
    directory = root / 'backups'
    if not directory.is_dir() or directory.is_symlink() or not directory.resolve().is_relative_to(root):
        return None
    latest = None
    for file in directory.iterdir():
        if file.suffix.lower() in _BACKUP_SUFFIXES and not file.is_symlink() and file.is_file():
            stamp = file.stat().st_mtime
            latest = stamp if latest is None else max(stamp, latest)
    return datetime.fromtimestamp(latest).strftime('%Y-%m-%d %H:%M') if latest is not None else None


def _folder_bytes(root):
    total = 0
    for folder, dirs, files in os.walk(root):
        base = Path(folder)
        dirs[:] = [name for name in dirs if (base / name).resolve() == base / name]
        for name in files:
            file = base / name
            try:
                if not file.is_symlink() and file.is_file():
                    total += file.stat().st_size
            except FileNotFoundError:
                pass  # A cache entry can disappear while it is read.
    return total


def _systems(rows):
    from providers.failover import model_state

    model = model_state()
    root = config.MEMORY_DIR.resolve()
    try:
        disk = shutil.disk_usage(root if root.is_dir() else config.ROOT_DIR)
        disk_text = f'{disk.used / 2**30:.1f} GiB used of {disk.total / 2**30:.1f} GiB'
    except OSError:
        disk_text = 'unavailable'
    try:
        memory_text = f'{_folder_bytes(root) / 2**20:.1f} MiB'
    except OSError:
        memory_text = 'unavailable'
    try:
        backup = _backup(root)
        backup_text = backup or 'no recorded backup'
    except OSError:
        backup_text = 'unavailable'
    failures = sum(row['failures'] for row in rows.values())
    text = f'Failures this session: {failures}. '
    text += ('Model: on (' + signature.compact(model['status'].replace('_', ' '), 4) + ').' if model['enabled'] else
             'Model: off.')
    text += f' Disk: {disk_text}. Memory folder: {memory_text}. Last backup: {backup_text}.'
    contact = rows['phone']['handset_heartbeat']
    if contact is not None:
        when = datetime.fromtimestamp(contact).strftime('%Y-%m-%d %H:%M')
        text += f' Handset last seen {when}.'
    return text


def _due(now, present):
    from services import briefing_runtime

    candidates = []
    for row in (present.get('due_next'), briefing_runtime.next_due(now)):
        if not row:
            continue
        try:
            due = datetime.fromisoformat(row['due'])
            title = row['title']
            if isinstance(title, str) and title.strip():
                candidates.append((due.timestamp(), due, title, 'T' in row['due']))
        except (KeyError, ValueError, TypeError):
            continue
    if not candidates:
        return None
    _, due, title, has_time = min(candidates, key=lambda item: item[0])
    day = ('today' if due.date() == now.date() else 'tomorrow' if due.date() == now.date() + timedelta(days=1)
           else due.strftime('%d %b'))
    when = f'{day} at {due:%H:%M}' if has_time else day
    return f'{signature.compact(title, 12)} {when}'


def build(now=None):
    from services.mind import state

    now = now or datetime.now()
    rows = watchdog.snapshot()
    ready = [LABELS[name] for name, row in rows.items() if row['state'] == 'ready']
    attention_needed = [LABELS[name] for name, row in rows.items() if row['state'] in {'failed', 'recovering'}]
    try:
        present = state.snapshot(now, fresh=True)
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        logger.debug('Status context unavailable (%s)', type(error).__name__)
        present = {}
    due = _due(now, present)
    attention = {'laptop': 'at the laptop', 'phone': 'on the phone', 'both': 'across laptop and phone',
                 'away': 'away from the laptop'}
    place = attention.get(present.get('attention', {}).get('attention'), 'unknown')
    where = f'Attention appears to be {place}.' if place != 'unknown' else 'Attention is unclear.'
    due_line = f'Due next: {due}.' if due else 'No upcoming item is recorded.'
    running = ', '.join(ready) or 'waiting for subsystem heartbeats'
    if scene := present.get('scene'):
        running += f'. Scene: {signature.compact(scene, 6)}'
    elif (mode := present.get('live', {}).get('mode_name')) and mode != 'normal':
        running += f'. Mode: {signature.compact(mode, 6)}'
    if present.get('focus'):
        running += '. Focus is active'
    if attention_needed:
        headline = f'{attention_needed[0]} needs attention, {signature.ADDRESS}.'
        next_step = 'Say show recent events to inspect the failure.'
    else:
        headline = f'Systems steady, {signature.ADDRESS}.' if ready else f'Systems coming online, {signature.ADDRESS}.'
        next_step = 'Start with the next due item.' if due else 'Say morning brief to see the schedule.'
    return signature.report(headline, [f'{due_line} {where}', f'Running: {running}. {_systems(rows)}'], next_step)


async def handle(message, *, remote=False):
    text = normalize_command(message).casefold()
    match = re.fullmatch(r'(?:set )?daily status report (?:for|at) (.+)', text)
    disable = text == 'turn off daily status report'
    if text not in REPORT_COMMANDS and match is None and not disable:
        return None
    if remote:
        return ActionResult(False, 'Status reports are available at the laptop.', repeatable=False)
    if text in REPORT_COMMANDS:
        return ActionResult(True, await asyncio.to_thread(build), memory_message=PRIVATE_MEMORY, repeatable=False)
    try:
        value = await asyncio.to_thread(set_report_time, match[1] if match else '')
    except (OSError, ValueError) as error:
        text = str(error) if isinstance(error, ValueError) else 'I could not save the status report time.'
        return ActionResult(False, text, repeatable=False)
    return ActionResult(True, f"I'll give you a status report daily at {value}." if value else 'Daily status reports are off.',
                        repeatable=False)


def _send(text, now):
    from services.mind import talk, training
    from services.proactive.watcher import is_busy, nudges_active

    if not nudges_active(now.timestamp()) or is_busy() or talk.mic_in_use():
        return False
    if not training.allows_nudge(_TITLE, text, now=now.timestamp()):
        return False
    return training.show_toast(_TITLE, text, mirror_telegram=False, cognition_public=False,
                               cognition_text='Local FRIDAY health notice.') is True


@settings_store.synchronized
def _finish_daily(day):
    settings_store.save(_path(), _read() | {'last_report_day': day})


async def tick(now=None):
    now = now or datetime.now()
    if pending := watchdog.pending():
        name, serial, text = pending
        if await asyncio.to_thread(_send, text, now):
            watchdog.delivered(name, serial)
            return
    settings = await asyncio.to_thread(_read)
    scheduled = _scheduled_time(settings)
    day = now.date().isoformat()
    if scheduled and now.strftime('%H:%M') >= scheduled and settings.get('last_report_day') != day:
        text = await asyncio.to_thread(build, now)
        if await asyncio.to_thread(_send, text, now):
            await asyncio.to_thread(_finish_daily, day)


async def run():
    while True:
        try:
            await tick()
        except (OSError, TypeError, ValueError) as error:
            logger.debug('Health report deferred (%s)', type(error).__name__)
        await asyncio.sleep(30)
