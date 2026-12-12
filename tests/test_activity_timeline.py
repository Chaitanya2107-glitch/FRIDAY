"""Activity history with a fixed clock, simulated Win32 metadata and a local socket."""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from activity_support import FakeClock, advance, make_activity
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from plugins.activity.provider import WindowsForegroundProvider
from plugins.activity.store import Store
from plugins.activity.timeline import Reading, interpret, load_settings
from services import activity_plugin
from services.activity import reconstruct
from services.friday_island_server import config as island_config
from services.friday_island_server.server import ORIGINS, Bridge, Request, check_host

TZ = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 10, 12, tzinfo=TZ)
CODE = Reading('code.exe', 'Visual Studio Code', 'main.py', r'C:\work\friday\main.py', '', '', False, 'on', 'coding')


@pytest.mark.parametrize(('phrase', 'begin', 'end'), [
    ('last Tuesday around 3', '2026-12-08 14:00', '2026-12-08 16:00'),
    ('yesterday night', '2026-12-09 20:00', '2026-12-10 06:00'),
    ('this morning', '2026-12-10 06:00', '2026-12-10 12:00'),
    ('two days ago afternoon', '2026-12-08 12:00', '2026-12-08 17:00'),
    ('yesterday around 9pm', '2026-12-09 20:00', '2026-12-09 22:00'),
    ('2026-12-09T21:30', '2026-12-09 20:30', '2026-12-09 22:30'),
    ('from yesterday at 10pm to today at 1am', '2026-12-09 22:00', '2026-12-10 01:00'),
    ('last friday', '2026-12-04 00:00', '2026-12-05 00:00'),
])
def test_time_phrase_windows(phrase, begin, end):
    window = reconstruct.parse_window(phrase, FakeClock(NOW).now(), load_settings())
    assert (window.start, window.end) == tuple(datetime.fromisoformat(value).replace(tzinfo=TZ) for value in (begin, end))


@pytest.mark.parametrize('phrase', ['', 'time travel', 'yesterday at 13pm', '2026-02-30', 'from from today',
                                    'from today at 7pm to today at 8am', 'yesterday with the examiner'])
def test_invalid_time_phrases_are_rejected(phrase):
    with pytest.raises(ValueError):
        reconstruct.parse_window(phrase, NOW, load_settings())


def test_before_the_exam_uses_most_recent_past_saved_exam(monkeypatch):
    from services.proactive import deadlines

    def load(*, include_done):
        assert include_done
        return [
            {'what': 'Discrete maths exam', 'due': '2026-12-09T10:00', 'done': True},
            {'what': 'Applications homework', 'due': '2026-12-10T10:00'},
            {'what': 'Physics exam', 'due': '2026-12-11T10:00'},
        ]

    monkeypatch.setattr(deadlines, 'load', load)
    window = reconstruct.parse_window('before the exam', NOW, load_settings())
    assert window.start == datetime(2026, 12, 9, 8, tzinfo=TZ)
    assert window.end == datetime(2026, 12, 9, 10, tzinfo=TZ)
    with pytest.raises(ValueError, match='past exam'):
        reconstruct.parse_window('before the exam', NOW, load_settings(), exam=lambda _: None)


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    from services.automation import media_control

    value = make_activity(tmp_path, NOW)
    timeline = value.tracker.timeline
    window = SimpleNamespace(title='', process='code.exe', screen='on', reads=0, media=('', ''))
    provider = WindowsForegroundProvider(value.policy)
    def get_title(_hwnd, buffer, _size):
        window.reads += 1
        buffer.value = window.title

    monkeypatch.setattr(provider, '_bind', lambda: True)
    provider.user = SimpleNamespace(GetLastInputInfo=lambda _: True, GetForegroundWindow=lambda: 42, GetWindowTextW=get_title)
    provider.kernel = SimpleNamespace(GetTickCount=lambda: 0)
    monkeypatch.setattr(provider, '_process', lambda _: (65500, window.process))
    monkeypatch.setattr(provider, '_fullscreen', lambda _: False)
    monkeypatch.setattr(timeline, 'screen', lambda: window.screen)
    monkeypatch.setattr(media_control, 'playing_metadata', lambda process, **_kwargs: (process, *window.media))
    monkeypatch.setattr(activity_plugin, 'current', lambda: value.tracker)
    value.window = window
    value.tracker.provider = provider
    yield value
    value.tracker.close()
    value.api.stop()
    value.manager.bus.close()


def run(text):
    command = reconstruct.match(text)
    assert command is not None
    return reconstruct.execute(command)


def recorded(desktop):
    return desktop.tracker.store.timeline_rows(0, 10**10)


def test_default_off_then_segment_compression_and_media_changes(desktop):
    window = desktop.window
    window.title = r'C:\work\friday\main.py - Visual Studio Code'
    desktop.tracker.poll()
    advance(desktop, 10)
    assert recorded(desktop) == []
    assert run('activity logging on')['logging_enabled']
    start = desktop.clock.now().timestamp()
    desktop.tracker.poll()
    advance(desktop, 8)
    assert [(row['start'], row['end'], row['file']) for row in recorded(desktop)] == [(start, start + 8, CODE.file)]
    window.title = r'C:\work\friday\tests.py - Visual Studio Code'
    advance(desktop, 2)
    advance(desktop, 8)
    window.process, window.title, window.media = 'spotify.exe', 'Spotify', ('Track title', 'Artist')
    advance(desktop, 10)
    rows = recorded(desktop)
    assert len(rows) == 3
    assert rows[0]['end'] == rows[1]['start'] == start + 10
    assert rows[1]['end'] == rows[2]['start']
    assert [row['category'] for row in rows] == ['coding', 'coding', 'media']
    assert (rows[2]['media_title'], rows[2]['media_artist']) == window.media
    timeline = run('/reconstruct this morning')['activity_timeline']
    assert timeline['segments'] == []  # Opt-in took place at noon.
    timeline = run('what was I doing today?')['activity_timeline']
    assert timeline['segments'] == rows
    assert timeline['summary']['switches'] == 1
    assert timeline['summary']['first_activity'] == start


def test_pause_stops_all_activity_reads_and_resuming_leaves_a_gap(desktop):
    desktop.window.title = 'Ordinary window'
    run('activity logging on')
    desktop.tracker.poll()
    advance(desktop, 10)
    paused = desktop.clock.now().timestamp()
    assert run('pause logging')['logging_enabled'] is False
    reads = desktop.window.reads
    before = recorded(desktop)
    coarse = desktop.tracker.store.rows(0, 10**10)
    advance(desktop, 60)
    assert desktop.window.reads == reads
    assert recorded(desktop) == before
    assert desktop.tracker.store.rows(0, 10**10) == coarse
    assert run('resume logging')['logging_enabled']
    desktop.tracker.poll()
    advance(desktop, 8)
    assert [(row['start'], row['end']) for row in recorded(desktop)] == [
        (paused - 10, paused), (paused + 60, paused + 68)]


@pytest.mark.parametrize(('process', 'title'), [
    ('chrome.exe', 'PRIVATE-UNIQUE - Incognito'),
    ('chrome.exe', 'PRIVATE-UNIQUE - Bank account'),
    ('chrome.exe', 'PRIVATE-UNIQUE - custom excluded'),
    ('code.exe', 'PRIVATE-UNIQUE - .env'),
    ('1password.exe', 'PRIVATE-UNIQUE - Vault'),
])
def test_exclusions_leave_no_content_or_identifiers(desktop, process, title, caplog):
    desktop.policy.update('excluded_title_fragments', ['custom excluded'])
    desktop.policy.update('excluded_processes', [])
    run('activity logging on')
    desktop.window.process, desktop.window.title = process, title
    desktop.tracker.poll()
    advance(desktop, 10)
    assert recorded(desktop) == []
    assert b'PRIVATE-UNIQUE' not in desktop.tracker.store.path.read_bytes()
    logs = json.dumps(desktop.manager.bus.recent()) + caplog.text
    assert 'PRIVATE-UNIQUE' not in logs


def test_redaction_screen_state_and_private_scene(desktop):
    timeline = desktop.tracker.timeline
    timeline.redact = lambda title: title.replace('sentinel-name', '[redacted]')
    desktop.window.title = 'sentinel-name jane@example.test https://example.test/token'
    run('activity logging on')
    desktop.tracker.poll()
    advance(desktop, 8)
    assert recorded(desktop)[0]['title'] == '[redacted] [redacted] [redacted]'
    desktop.window.screen = 'locked'
    desktop.window.title = 'Invisible while locked'
    advance(desktop, 10)
    locked = recorded(desktop)[1]
    assert locked['idle'] and locked['screen'] == 'locked'
    assert not any(locked[field] for field in ('app', 'process', 'title', 'file', 'media_title'))
    desktop.tracker.scene({'topic': 'scene.started', 'payload': {'name': 'private', 'scene_id': 'scenes:private'}})
    reads = desktop.window.reads
    desktop.window.screen, desktop.window.title = 'on', 'Sensitive scene'
    advance(desktop, 10)
    assert desktop.window.reads == reads
    assert not any(row['title'] == 'Sensitive scene' for row in recorded(desktop))


def test_groups_related_projects_and_marks_focus_without_counting_gaps():
    from plugins.activity.store import TIMELINE_FIELDS

    settings = load_settings()
    def row(start, end, reading):
        return dict(zip(TIMELINE_FIELDS, reading), start=start, end=end)

    rows = [
        row(0, 600, CODE),
        row(600, 900, CODE._replace(title='test.py', file=r'C:\work\friday\test.py')),
        row(920, 1500, CODE),
        row(1500, 3000, CODE._replace(file=r'C:\work\other\main.py')),
        row(3000, 3200, CODE._replace(process='chrome.exe', app='Chrome', file='', category='browsing')),
    ]
    activities, summary = interpret(rows, settings, [(0, 450)])
    assert len(activities) == 3
    assert activities[0]['active_seconds'] == 1480
    assert activities[0]['focus_seconds'] == 900 and activities[0]['typing_assisted']
    assert interpret(rows, settings, [])[0][0]['focus_seconds'] == 0
    assert summary == {'first_activity': 0, 'last_activity': 3200, 'switches': 1, 'longest_focus_seconds': 1500}


def test_timeline_still_marks_dwell_when_optional_typing_store_is_unavailable(desktop, monkeypatch):
    from services.mind import tells

    end = NOW.timestamp()
    desktop.tracker.store.save_timeline(end - 1500, end, CODE, None)
    def unavailable(*_args):
        raise sqlite3.OperationalError('simulated typing database unavailable')

    monkeypatch.setattr(tells, 'steady_typing', unavailable)
    timeline = run('reconstruct today')['activity_timeline']
    assert timeline['summary']['longest_focus_seconds'] == 1500
    assert timeline['segments'][0]['focus'] is True


def test_nightly_retention_clips_and_compacts_idempotently(desktop):
    store, timeline = desktop.tracker.store, desktop.tracker.timeline
    timeline.settings = timeline.settings.model_copy(update={'retention_days': 1})
    timeline.maintain(desktop.clock.now())
    when = timeline.next_compact
    cutoff = when.timestamp() - 86400
    for start, end in [(cutoff - 60, cutoff - 10), (cutoff - 10, cutoff + 10), (cutoff + 10, cutoff + 20)]:
        store.save_timeline(start, end, CODE, None)
    desktop.clock.advance((when - desktop.clock.now()).total_seconds() - 1)
    timeline.maintain(desktop.clock.now())
    assert len(recorded(desktop)) == 3
    desktop.clock.advance(1)
    timeline.maintain(desktop.clock.now())
    rows = recorded(desktop)
    assert [(row['start'], row['end']) for row in rows] == [(cutoff, cutoff + 20)]
    reopened = Store(store.path)
    try:
        assert reopened.compact_timeline(cutoff) == (0, 0, 0)
        assert reopened.timeline_rows(0, 10**10) == rows
    finally:
        reopened.close()


def test_wipe_splits_and_removes_timeline_and_coarse_history(desktop):
    stamp = desktop.clock.now().timestamp()
    start, end = stamp - 180, stamp - 60
    store = desktop.tracker.store
    fields = {'start': stamp - 240, 'end': stamp, 'category': 'coding', 'process': 'code.exe', 'app_name': 'Code'}
    store.save(fields)
    store.save_timeline(fields['start'], fields['end'], CODE, None)
    store.save_timeline(start + 10, end - 10, CODE._replace(title='WIPE-ME-unique'), None)
    desktop.tracker.timeline.record_decision('old detail event', start + 10, chosen='test')
    result = run('wipe-range from today at 11:57am to today at 11:59am')
    assert result['kind'] == 'activity_wiped' and result['activity_wiped'] == {'start': start, 'end': end}
    assert store.timeline_rows(start, end) == store.rows(start, end) == []
    assert [(row['start'], row['end']) for row in recorded(desktop)] == [(stamp - 240, start), (end, stamp)]
    assert b'WIPE-ME-unique' not in store.path.read_bytes()
    assert not any(event['payload'].get('reason') == 'old detail event' for event in desktop.manager.bus.recent())
    run('activity logging on')
    desktop.tracker.poll()
    advance(desktop, 10)
    assert store.timeline_rows(start, end) == []


def test_private_bridge_bypasses_general_chat_and_rejects_remote_context(desktop, monkeypatch):
    from services.remote.context import origin_scope

    when = datetime(2026, 12, 9, 21, tzinfo=TZ).timestamp()
    desktop.tracker.store.save_timeline(when - 60, when, CODE, None)
    frames = []
    bridge = Bridge(runtime=object())
    async def send(_ws, frame_type, _id, **data):
        frames.append((frame_type, data))
    monkeypatch.setattr(bridge, 'send', send)
    async def forbidden(*_args):
        pytest.fail('A private timeline command reached desktop prediction')
    monkeypatch.setattr(bridge.tools, 'outcome', forbidden)
    request = Request(v=1, type='command', id='test', text='what was I doing yesterday around 9pm?')
    asyncio.run(bridge.command(object(), request, None))
    kind, value = frames[0]
    assert kind == 'command_result' and value['private'] and value['allow_speech'] is False
    assert value['activity_timeline']['segments'][0]['file'] == CODE.file
    with origin_scope(True):
        assert run('wipe-range today')['text'] == reconstruct.LOCAL_ONLY
        assert run('reconstruct today').get('activity_timeline') is None
    assert len(recorded(desktop)) == 1


def test_pause_logging_bypasses_another_command_on_the_same_socket(desktop, tmp_path, monkeypatch):
    config_path = tmp_path / 'island.json'
    config = island_config.IslandConfig(connection={'token': 'a' * 64})
    island_config.atomic_write(config_path, config)
    bridge = Bridge(config_path)
    assert run('activity logging on')['logging_enabled']

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        async def long_command(*_args):
            started.set()
            await release.wait()
            return {'ok': True, 'text': 'Done.'}
        monkeypatch.setattr(bridge.engine, 'execute', long_command)

        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS, process_request=check_host) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}', origin='tauri://localhost', proxy=None) as ws:
                try:
                    await ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'hello', 'token': config.connection.token}))
                    assert json.loads(await ws.recv())['ok']
                    await ws.send(json.dumps({'v': 1, 'type': 'command', 'id': 'long', 'text': 'some long command'}))
                    await asyncio.wait_for(started.wait(), 2)
                    await ws.send(json.dumps({'v': 1, 'type': 'command', 'id': 'kill', 'text': 'pause logging'}))
                    async with asyncio.timeout(2):
                        while (frame := json.loads(await ws.recv())).get('id') != 'kill':
                            pass
                    assert frame['type'] == 'command_result' and not frame['logging_enabled']
                    assert not release.is_set()
                finally:
                    release.set()

    asyncio.run(scenario())
    assert desktop.tracker.paused()


def test_cli_uses_authenticated_loopback_and_reassembles_large_timeline(desktop, tmp_path, monkeypatch, capsys):
    from interfaces.cli import friday

    end = datetime(2026, 12, 9, 22, tzinfo=TZ).timestamp()
    for i in range(160):
        start = end - (160 - i) * 20
        desktop.tracker.store.save_timeline(start, start + 10, CODE._replace(title=f'Window {i} ' + 'x' * 400), None)
    monkeypatch.setattr(friday, 'ask', lambda _: pytest.fail('A timeline command reached chat'))
    monkeypatch.setattr(island_config, 'config_path', lambda: tmp_path / 'island.json')
    bridge = Bridge()

    async def scenario():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS, process_request=check_host) as server:
            config = island_config.IslandConfig(connection={'port': server.sockets[0].getsockname()[1], 'token': 'a' * 64})
            island_config.atomic_write(island_config.config_path(), config)
            status = await asyncio.to_thread(friday.main, ['reconstruct', 'yesterday', 'around', '9pm'], None)
            assert status == 0
            assert await asyncio.to_thread(friday.main, ['wipe-range', 'yesterday'], None) == 0

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert 'Window 0 ' in output and 'Window 159 ' in output
    assert 'Activity in that range was wiped.' in output
    assert recorded(desktop) == []
