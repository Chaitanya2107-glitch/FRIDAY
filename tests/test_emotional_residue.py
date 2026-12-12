import asyncio
import json
from collections import deque
from datetime import UTC, datetime, timedelta
from random import Random
from types import SimpleNamespace

import pytest

from core.alive_config import load_settings as alive_settings
from core.alive_events import EventName, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind import emotion, humour
from services.mind.emotional_residue import SOURCE, Classifier, EmotionalResidue, load_settings
from services.mind.inner_weather import InnerWeather, load_settings as weather_settings
from services.mind.moments import MomentCandidate, MomentPolicy
from services.remote.context import origin_scope


class Clock:
    def __init__(self):
        self.value = datetime(2026, 11, 18, 12, tzinfo=UTC)

    def now(self):
        return self.value

    def advance(self, **duration):
        self.value += timedelta(**duration)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.delenv('FRIDAY_ALIVE_CONFIG', raising=False)
    monkeypatch.delenv('FRIDAY_RESIDUE_CONFIG', raising=False)
    clock = Clock()
    bus = EventBus(clock=clock)
    delivered = []

    def start(*, enabled=True, path='cognition.db', **overrides):
        store = StateStore(tmp_path / path, clock=clock, seed=42)
        defaults = alive_settings()
        settings = defaults.model_copy(update={'sensors': defaults.sensors.model_copy(update={'residue': enabled})})

        def deliver(text, at):
            delivered.append((text, at))
            return True

        policy = MomentPolicy(store, bus, settings, deliver=deliver, guard=lambda now: ('coding|normal|day', ''))
        rules = load_settings().model_copy(update=overrides)
        policy.residue = EmotionalResidue(policy, rules)
        return policy.residue

    yield clock, bus, start, delivered
    bus.close()


def weather(residue):
    settings = weather_settings().model_copy(update={'clock_weights': [0., 0., 0.]})
    return InnerWeather(residue.store, residue.bus, settings, submit=residue.policy.submit, residue=residue)


def reading(residue):
    with residue.store.connection() as db:
        return residue.reading(db, residue.store.clock.now().timestamp(), weather_settings().slow_tau)


def receipts(residue):
    with residue.store.connection() as db:
        return [json.loads(row['receipt']) for row in db.execute('SELECT receipt FROM residue_decisions ORDER BY id')]


@pytest.mark.parametrize(('text', 'expected'), [
    ('ugh just shut up', ['dismissal']),
    ('FRIDAY, CHUP HO JA!!!', ['dismissal']),
    ("You're useless.", ['rudeness']),
    ('maaf karna, thanks yaar, well done', ['apology', 'thanks', 'praise']),
    ('tu best hai', ['affection']),
    ('stfu lol', ['neutral']),
    ('he said, shut up', ['neutral']),
    ('what does "shut up" mean?', ['neutral']),
    ('Stop Spotify!!!', ['neutral']),
    ('stop', ['neutral']),
    ('stop talking?', ['neutral']),
    ('WHAT TIME IS IT!!', ['neutral']),
    ('thanks, open Chrome', ['thanks']),
])
def test_conservative_english_and_hinglish(text, expected):
    charges, _ = Classifier(load_settings()).classify(text)
    assert [charge.kind for charge in charges] == expected


def test_intensity_sensitivity_and_banter_hook():
    settings = load_settings()
    normal = Classifier(settings)
    low = Classifier(settings.model_copy(update={'sensitivity': 'low'}))
    high = Classifier(settings.model_copy(update={'sensitivity': 'high'}))
    hit = normal.classify('shut up')[0][0].magnitude
    assert high.classify('shut up')[0][0].magnitude < hit < low.classify('shut up')[0][0].magnitude
    shouted = normal.classify('SHUT UP!!!')[0][0]
    assert shouted.emphatic and shouted.magnitude < hit
    assert normal.classify('stop', interrupted=True)[0][0].trigger == 'playback_stop'
    assert normal.classify('shut up lol', banter_allowed=True)[0][0].trigger == 'banter_shut_up'
    assert not normal.classify('sorry, what time is it?')[1]


def test_half_lives_and_pending_state_survive_restart(make):
    clock, _, start, _ = make
    residue = start()
    residue.note("you're useless, shut up, thank you")
    initial = reading(residue)
    assert initial.hurt == 1 and initial.slow == 0
    clock.advance(minutes=150)
    residue = start()
    faded = reading(residue)
    assert faded.hurt == pytest.approx(.72 / 2 + .72 * 2 ** (-150 / 240))
    assert faded.fast == pytest.approx(-faded.hurt + .18 * 2 ** (-150 / 70))
    assert faded.slow < 0
    with residue.store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM residue_items').fetchone()[0] == 3
        assert residue.store.get(SOURCE, 'state', db=db)['pending'][0] == 'reengage'


def test_shown_repair_is_stronger_and_spam_is_persistent(make):
    clock, _, start, _ = make
    residue = start()
    residue.note('ugh just shut up')
    clock.advance(hours=1)
    residue.mark_shown(reading(residue).episode)
    result = residue.note('sorry for being rude')
    repair = receipts(residue)[-1]['repair']
    assert result.quiet and repair['shown']
    settings = residue.settings
    assert repair['fraction'] == pytest.approx(settings.repairs['apology'].fraction * settings.shown_repair_multiplier)
    residue = start()
    pending = residue.store.get(SOURCE, 'state')['pending']
    for expected in (settings.repeat_repair_scale, settings.repeat_repair_scale ** 2):
        residue.note('sorry')
        entry = receipts(residue)[-1]['repair']
        assert entry['scale'] == pytest.approx(expected)
        assert entry['cancelled'] < repair['cancelled'] / 10
    assert residue.store.get(SOURCE, 'state')['pending'] == pending
    assert 'sorry_for_being_rude' in json.dumps(receipts(residue))
    assert 'repeat scale' in residue.policy.why_last()


def test_suggestions_require_delivery_and_record_explicit_outcomes(make):
    clock, _, start, _ = make
    residue = start(ignored_after_minutes=2)
    sent, declined, failed = (char * 32 for char in 'abc')
    residue.suggestion('d' * 32, 'accepted')
    assert not receipts(residue)
    residue.suggestion(sent, 'sent')
    residue.suggestion(declined, 'sent')
    residue.suggestion(declined, 'declined')
    residue.suggestion(failed, 'sent')
    residue.suggestion(failed, 'failed')
    clock.advance(minutes=1)
    residue.tick()
    assert 'suggestion_timeout' not in json.dumps(receipts(residue))
    clock.advance(minutes=2)
    residue.tick()
    residue.tick()
    logs = [row for row in receipts(residue) if 'charges' in row]
    assert [row['charges'][0]['trigger'] for row in logs] == ['suggestion_declined', 'suggestion_failed', 'suggestion_timeout']
    assert logs[-1]['created_at'] == clock.now().timestamp() - 60
    before = reading(residue)
    residue.suggestion(sent, 'accepted')
    residue.suggestion(sent, 'accepted')
    assert reading(residue).hurt < before.hurt
    assert receipts(residue)[-1]['repair']['trigger'] == 'suggestion_accepted'
    assert 'suggestion_accepted' in residue.policy.why_last()


def test_sensor_opt_in_kill_remote_fence_and_metadata_only(make):
    clock, bus, start, delivered = make
    residue = start(enabled=False)
    assert residue.note('shut up') is None
    assert not receipts(residue)
    residue = start()
    with origin_scope(True):
        assert residue.note('shut up') is None
        residue.suggestion('a' * 32, 'sent')
    assert not receipts(residue)
    residue.note('unique-private-text-57331')
    residue.note('ugh just shut up')
    residue.note('sorry')
    bus.kill_sensor(Sensor.RESIDUE)
    assert residue.note('shut up') is None
    assert reading(residue).hurt == 0
    with residue.store.connection() as db:
        assert not residue.holding(db, clock.now().timestamp())
        dump = '\n'.join(db.iterdump())
    assert 'unique-private-text-57331' not in dump and 'ugh just shut up' not in dump
    assert {row['topic'] for row in bus.replay()} == {EventName.RESIDUE_CHANGED}
    clock.advance(seconds=residue.settings.forgiveness_delay_seconds)
    residue.tick()
    assert not delivered
    assert start().note('shut up') is None


@pytest.mark.parametrize('blocked', ['', 'focus mode is active'])
def test_reengagement_waits_and_attempts_only_once(make, blocked):
    clock, bus, start, delivered = make
    residue = start(quiet_base_minutes=2., quiet_extra_minutes=0.)
    residue.policy.guard = lambda now: ('coding|normal|day', blocked)
    residue.note('ugh just shut up')
    other = MomentCandidate('test', 'Other prompt', .5, 0, (), 'other', 'A test prompt.')
    assert residue.policy.submit(other) is None
    assert 'waiting after a recent interaction' in residue.policy.why_last()
    clock.advance(seconds=119)
    residue.tick()
    assert not delivered
    clock.advance(seconds=1)
    residue.tick()
    residue.tick()
    clock.advance(seconds=20)
    residue.tick()
    assert len([row for row in bus.replay() if row['topic'] == EventName.MOMENT_PROPOSED]) == 2
    if blocked:
        assert not delivered and blocked in residue.policy.why_last()
    else:
        assert [text for text, _ in delivered] == [residue.settings.reengage_line]


def test_new_dismissal_supersedes_an_offer_and_an_old_island_frame(make):
    clock, _, start, delivered = make
    residue = start(quiet_base_minutes=2., quiet_extra_minutes=0.)
    residue.note('ugh just shut up')
    old_episode = reading(residue).episode
    clock.advance(minutes=2)

    def guard(now):
        residue.note('stop talking')
        return 'coding|normal|day', ''

    residue.policy.guard = guard
    residue.tick()
    assert not delivered
    assert 'superseded' in residue.policy.why_last()
    residue.mark_shown(old_episode)
    assert residue.store.get(SOURCE, 'state')['shown'] is False


def test_habit_click_prevents_timeout_while_action_is_running(make, monkeypatch):
    from services.activity import habits
    from services.proactive import buttons
    from urllib.parse import parse_qs, urlsplit

    clock, _, start, _ = make
    residue = start(ignored_after_minutes=1.)
    model = weather(residue)
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    ident = 'e' * 32
    residue.suggestion(ident, 'sent')
    clock.advance(seconds=59)

    def open_app(key, details):
        clock.advance(seconds=2)
        residue.tick()
        return 'Opened.', True

    monkeypatch.setattr(habits, '_do', open_app)
    assert habits.answer({'habit': 'app:code', 'id': ident}, 'do') == 'Opened.'
    decisions = json.dumps(receipts(residue))
    assert 'suggestion_accepted' in decisions and 'suggestion_timeout' not in decisions

    ident = 'f' * 32
    residue.suggestion(ident, 'sent')
    links = buttons.offer('habit', id=ident, habit='app:code')
    token = parse_qs(urlsplit(links[0][1]).query)['token'][0]
    assert buttons.respond(token, 'do', local=False) == 'Opened.'
    assert [row['action'] for row in receipts(residue)][-1] == 'suggestion delivered'


def test_urgent_speech_still_passes_the_existing_budget(make, monkeypatch):
    clock, _, start, _ = make
    residue = start()
    model = weather(residue)
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    monkeypatch.setattr('services.mind.speech_budget.current', lambda now, **kwargs: ('coding|normal|day', 'idle', ''))
    residue.note('ugh just shut up')
    budget = residue.policy.speech
    assert budget.decide(clock.now(), 'nudge', 'An optional line', reason='Test.') is None
    assert budget.decide(clock.now(), 'class_warning', 'Class starts soon', reason='Test.', respect_residue=False) is not None


def test_fast_tone_and_humour_drop_when_withdrawn(make, monkeypatch):
    clock, _, start, _ = make
    residue = start()
    model = weather(residue)
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    model.tick()
    baseline = emotion.snapshot(clock.now(), daily_rhythm={'tiredness': 0})
    assert humour.should_joke('chill', weight=10., rng=Random(4))
    residue.note('ugh just shut up')
    model.refresh_residue()
    mood = emotion.snapshot(clock.now(), daily_rhythm={'tiredness': 0})
    assert mood['valence'] < baseline['valence']
    assert mood['residue_withdrawn'] and mood['chatty'] <= residue.settings.chatty_cap
    assert not humour.should_joke('chill', weight=10., rng=Random(4))


def test_verified_voice_turn_classifies_once_without_speech(make, monkeypatch):
    from interfaces.api.routes import voice

    _, bus, start, _ = make
    residue = start()
    model = weather(residue)
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    monkeypatch.setattr(voice.options, 'can_speak', lambda: True)
    monkeypatch.setattr(voice.speaker, 'needs_confirmation', lambda score: score is None)

    async def do_not_speak(*args, **kwargs):
        pytest.fail('A residue turn cannot speak directly.')

    monkeypatch.setattr(voice, '_speak_in_background', do_not_speak)
    request = voice.VoiceRequest(speak=True)
    answer = asyncio.run(voice._reply('ugh just shut up', request, score=.99))
    assert answer.private and not answer.allow_speech and not answer.response
    asyncio.run(voice._observe_interrupt('stop', None))
    assert len(bus.replay()) == 1
    asyncio.run(voice._observe_interrupt('stop', .99))
    assert len(bus.replay()) == 2 and 'playback_stop' in residue.policy.why_last()


def test_dismissal_then_apology_reaches_island_after_an_hour(make, monkeypatch):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import events, runtime
    from services.friday_island_server.config import load_config
    from services.friday_island_server.plugins import Registry
    from services.friday_island_server.server import ORIGINS, Bridge
    from services.mind.moments import island_policy

    clock, bus, start, _ = make
    residue = start()
    policy = island_policy(store=residue.store, bus=bus, settings=residue.policy.settings)
    residue = policy.residue = EmotionalResidue(policy, residue.settings)
    model = weather(residue)
    model.tick()
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    monkeypatch.setattr(policy, 'guard', lambda now: ('coding|normal|day', ''))
    monkeypatch.setattr(runtime, 'presence_summary', dict)
    monkeypatch.setattr(events, '_events', deque(maxlen=80))
    monkeypatch.setattr(events, '_sequence', 0)
    monkeypatch.setattr(events, '_listeners', set())
    monkeypatch.setattr(events, '_live_listeners', set())
    monkeypatch.setattr(events, '_private', {})
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.quiet_mode.suppresses', lambda: False)
    monkeypatch.setattr('services.quiet_mode.enabled', lambda: False)
    monkeypatch.setattr('services.plugin_runtime.current_manager', lambda: None)

    async def stub(**kwargs):
        return {}

    monkeypatch.setattr(chat, 'automation_status', stub)
    monkeypatch.setattr(body, 'body', stub)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    path = residue.store.path.with_name('island.json')
    token = load_config(path).connection.token
    bridge = Bridge(path=path, registry=Registry([]), runtime=runtime.FridayRuntime(moments=policy))

    async def check():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS) as server:
            address = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}'
            async with connect(address, origin=ORIGINS[0]) as ws:
                async def send(kind, ident, **details):
                    await ws.send(json.dumps({'v': 1, 'type': kind, 'id': ident, 'token': token, **details}))

                async def frame(kind, *, withdrawn=None):
                    while True:
                        result = json.loads(await ws.recv())
                        assert result['type'] != 'error', result
                        if result['type'] == kind and (withdrawn is None or result['inner_weather']['withdrawn'] == withdrawn):
                            return result

                await send('handshake', 'connect')
                assert (await frame('handshake'))['ok']
                baseline = (await frame('runtime_state', withdrawn=False))['inner_weather']
                await send('command', 'dismiss', text='ugh just shut up')
                response = await frame('command_result')
                assert response['private'] and not response['text'] and not response['allow_speech']
                withdrawn = (await frame('runtime_state', withdrawn=True))['inner_weather']
                assert withdrawn['valence'] < baseline['valence'] and withdrawn['behaviour']['glow_color'] == '#FFB347'
                clock.advance(hours=1)
                await send('command', 'repair', text='sorry for being rude')
                response = await frame('command_result')
                assert response['private'] and not response['text']
                restored = await frame('runtime_state', withdrawn=False)
                assert restored['inner_weather']['valence'] > withdrawn['valence']
                assert not restored['events']
                clock.advance(seconds=residue.settings.forgiveness_delay_seconds)
                model.tick(force=True)
                forgiveness = await frame('runtime_state', withdrawn=False)
                assert len(forgiveness['events']) == 1
                assert forgiveness['events'][0]['text'] == residue.settings.forgiveness_line
                assert forgiveness['events'][0]['transient']
                await send('command', 'why', text='why did you do that?')
                explanation = await frame('command_result')
                assert explanation['private'] and 'sorry_for_being_rude' in explanation['text']

    asyncio.run(asyncio.wait_for(check(), timeout=12))
    assert 'showing a quieter expression' in policy.why_last()
    assert [row['topic'] for row in bus.replay()] == ['residue.changed', 'residue.changed', 'moment.proposed', 'moment.spoken']
