"""Named protocols through real local routing, per-step approval and undo."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from scenes_support import make_scenes, put_scene
from services import plugin_runtime, scene_runtime
from services.automation import autonomy, intent
from services.presence import phone
from services.presence.rules import parse
from services.remote.context import origin_scope


@pytest.fixture
def host(tmp_path, monkeypatch):
    host = make_scenes(tmp_path)
    monkeypatch.setattr(plugin_runtime, '_manager', host.manager)
    yield host
    host.engine.close()
    host.api.stop()
    host.manager.bus.close()


def level(action, target):
    autonomy.update(lambda data: data['actions'].update({action: dict(level=target, streak=0)}))


def save(host, command):
    preview = host.engine.handle_command(command)
    assert preview['ok'] and preview['data']['awaiting_confirmation'], preview
    saved = host.engine.answer('yes')
    assert saved['ok'], saved
    return preview


def test_voice_to_chat_preview_fresh_p0_approval_and_undo(host, monkeypatch):
    from interfaces.api.routes import chat, voice
    from services.voice import speaker

    monkeypatch.setattr(speaker, 'needs_confirmation', lambda score: False)
    level('open_app', autonomy.SILENT)
    level('set_volume', autonomy.TELL)
    commands = 'make a protocol called Desk Start with alias desk time to set volume to twenty percent then open Notepad'

    async def run():
        draft = await voice._reply(commands, voice.VoiceRequest(speak=False))
        assert draft.model == 'protocols' and draft.awaiting_reply and draft.private
        assert '1. Set volume to 20%.' in draft.response and '2. Open Notepad.' in draft.response
        assert not host.engine.protocols.path.exists() and not host.desktop.calls
        saved = await chat.chat(chat.ChatRequest(message='yes'))
        assert saved.action_success and not saved.awaiting_reply
        detail = await chat.chat(chat.ChatRequest(message='what does desk time do'))
        assert 'Desk Start' in detail.response
        first = await chat.chat(chat.ChatRequest(message='run desk time'))
        assert first.awaiting_reply and 'Open Notepad.' in first.response
        assert host.desktop.calls == ['volume']
        approval = host.engine.pending['nonce']
        with origin_scope(True):
            assert not host.engine.answer('yes', approval)['ok']
            assert (await scene_runtime.try_protocol('delete protocol Desk Start')).success is False
        assert host.engine.pending['nonce'] == approval
        assert not host.engine.answer_action({'choice': 'yes', 'nonce': '0' * 32})['ok']
        done = await voice._reply('yes', voice.VoiceRequest(speak=False))
        assert done.action_success and not done.awaiting_reply
        assert 'Desk Start protocol complete.' in done.response and 'Volume set to 20%.' in done.response
        assert host.desktop.calls == ['volume', 'open:Notepad']
        assert not host.engine.answer_action({'choice': 'yes', 'nonce': approval})['ok']
        undo = await intent.try_system_action('undo that', 'ollama')
        assert undo.success and 'could not be safely reversed' in undo.message
        assert host.desktop.calls[-1] == 'undo-audio' and host.desktop.audio['scalar'] == .734

    asyncio.run(run())
    cards = [event['payload'] for event in host.manager.bus.recent('ui.card') if event['payload'].get('protocol_complete')]
    assert len(cards) == 1 and cards[0]['body'] == 'Desk Start protocol complete.' and cards[0]['ttl_s'] == 5
    assert host.manager.bus.recent('mood.set')[-1]['payload']['mood'] == 'happy'


def test_edit_delete_and_invalid_steps_are_inert_until_confirmed(host):
    invalid = host.engine.handle_command('make a protocol called bad: volume 110, shutdown')
    assert not invalid['ok'] and not host.engine.pending
    multiline = asyncio.run(scene_runtime.try_protocol('make a protocol called bad:\nopen Notepad\nshutdown'))
    assert multiline is not None and not multiline.success and not host.engine.pending
    save(host, 'make a protocol called Desk Start with alias desk time: volume 20%, mute')
    listing = host.engine.handle_command('list protocols')
    assert listing['text'] == 'Desk Start'
    assert host.engine.handle_command('edit protocol desk time: volume 30%')['ok']
    host.engine.answer('no')
    assert '20%' in host.engine.handle_command('what does desk time do')['text']
    save(host, 'edit protocol Desk Start with alias desk check: volume 40%')
    assert '40%' in host.engine.handle_command('what does desk check do')['text']
    assert not host.engine.handle_command('run protocol desk time')['ok']
    assert host.engine.handle_command('delete protocol desk check')['ok']
    host.engine.answer('no')
    assert host.engine.handle_command('list protocols')['text'] == 'Desk Start'
    assert host.engine.handle_command('delete protocol Desk Start')['ok']
    assert host.engine.answer('yes')['ok']
    assert host.engine.handle_command('list protocols')['text'] == 'No protocols saved.'
    assert not host.desktop.calls


def test_changed_scene_requires_a_new_run_even_with_an_approved_scene(host, monkeypatch):
    open_app = host.desktop.open_app
    def recorded_open(name):
        with autonomy.record('open_app'):
            open_app(name)
    monkeypatch.setattr(host.desktop, 'open_app', recorded_open)
    put_scene(host, 'writing', [dict(type='open_app', name='Notepad')], close_without_asking=True)
    level('run_scene', autonomy.SILENT)
    save(host, 'make a protocol called Draft Desk: writing scene')
    assert host.engine.handle_command('run protocol Draft Desk')['data']['awaiting_confirmation']
    put_scene(host, 'writing', [dict(type='open_app', name='Calculator')], close_without_asking=True)
    invalid = host.engine.answer('yes')
    assert not invalid['ok'] and 'changed' in invalid['text'] and not host.desktop.calls
    assert host.engine.handle_command('run protocol Draft Desk')['data']['awaiting_confirmation']
    assert host.engine.answer('yes')['ok'] and host.desktop.calls == ['open:Calculator']
    assert autonomy.last_run()['action'] == 'run_protocol'
    assert autonomy.undo_latest()[0] and host.engine.active is None
    assert host.engine.handle_command('run protocol Draft Desk')['data']['awaiting_confirmation']


def test_night_owl_briefing_phone_step_and_exact_reverse_order(host, monkeypatch):
    read = []
    host.manager.speak = read.append
    host.manager.services['briefings'] = SimpleNamespace(tomorrow_summary=lambda: 'Tomorrow’s summary.',
                                                        tomorrow_first_class=lambda: 'First class tomorrow is Physics.')
    calls = []
    monkeypatch.setattr(phone, 'mode_target', lambda: 'fake-phone')
    monkeypatch.setattr(phone, 'send', lambda kind, payload, *, expected_device: calls.append(('send', kind, payload, expected_device)) or 19)
    monkeypatch.setattr(phone, 'cancel', lambda identity, *, expected_device: calls.append(('cancel', identity, expected_device)) or True)
    draft = save(host, "make a protocol called Night Owl: sleep scene, read tomorrow's first class, phone silent")
    assert draft['text'].index('Start') < draft['text'].index('Read') < draft['text'].index('ringer')
    assert host.engine.handle_command('Night Owl')['data']['awaiting_confirmation']
    assert host.engine.answer('yes')['data']['awaiting_confirmation']
    assert read == ['Tomorrow’s summary.'] and not calls
    assert host.engine.answer('yes')['data']['awaiting_confirmation']
    assert read[-1] == 'First class tomorrow is Physics.' and not calls
    assert host.engine.answer('yes')['ok']
    assert calls[0][2]['ringer'] == 'silent' and calls[0][3] == 'fake-phone'
    ok, undo = autonomy.undo_latest()
    assert ok and 'cannot be recalled' in undo and host.engine.active is None
    assert calls[-1] == ('cancel', 19, 'fake-phone') and host.desktop.audio['scalar'] == .734


def test_unrelated_turn_and_timeout_stop_a_partial_run_and_preserve_undo(host):
    level('set_volume', autonomy.SILENT)
    save(host, 'make a protocol called Quiet Work: volume 18%, open Notepad')
    for expiry in (False, True):
        assert host.engine.handle_command('run protocol Quiet Work')['data']['awaiting_confirmation']
        if expiry:
            host.clock.value += 121
            assert not asyncio.run(scene_runtime.try_protocol('yes')).success
        else:
            assert asyncio.run(scene_runtime.try_protocol('status')) is None
        assert not host.engine.protocol_pending()
        assert autonomy.last_run()['status'] == 'failed' and autonomy.undo_latest()[0]
        assert 'open:Notepad' not in host.desktop.calls


def test_reminder_step_journals_the_created_reminder(host):
    from services.reminders.service import reminders

    save(host, 'make a protocol called Stretch Break: remind me in twenty minutes to stretch')
    assert host.engine.handle_command('Stretch Break')['data']['awaiting_confirmation']
    assert not reminders.pending()
    assert host.engine.answer('yes')['ok']
    assert [entry.text for entry in reminders.pending()] == ['stretch']
    assert autonomy.last_run()['tokens'][0]['type'] == 'reminder'
    assert autonomy.undo_latest()[0] and not reminders.pending()


def test_presence_dispatch_still_needs_each_step_yes_and_rechecks_the_trigger(host):
    level('set_volume', autonomy.SILENT)
    level('open_app', autonomy.SILENT)
    save(host, 'make a protocol called Class Prep: volume 25%, open Notepad')
    presence = host.engine.presence
    draft = presence.draft(parse('when I reach college run protocol Class Prep'))
    assert draft['data']['awaiting_confirmation']
    assert host.engine.answer('yes')['ok']

    async def submit(text, **kwargs):
        return kwargs['on_send']()

    before = dict(state='at_home', place='home', data_available=True, confidence=.9)
    after = dict(state='at_college_free', place='college', data_available=True, confidence=.9,
                 transition=dict(event='arrive', id='arrival-1', place='college', at=host.clock.value))
    presence.tick(presence=before)
    presence.tick(presence=after)
    assert asyncio.run(presence.drain(datetime.fromtimestamp(host.clock.value), submit=submit))
    assert host.engine.pending['kind'] == 'presence_run' and not host.desktop.calls
    assert host.engine.answer('yes')['data']['awaiting_confirmation']
    assert host.engine.pending['kind'] == 'protocol_step' and host.desktop.calls == ['volume']
    presence.latest = before
    assert not host.engine.answer('yes')['ok'] and host.desktop.calls == ['volume']
    assert autonomy.undo_latest()[0] and host.desktop.audio['scalar'] == .734
    assert parse('at 8 am run protocol Class Prep')['actions'] == [{'type': 'run_protocol', 'name': 'Class Prep'}]
