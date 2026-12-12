import asyncio
import json
import sqlite3
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.alive_config import load_settings
from core.alive_events import (
    AppSwitched,
    EventName,
    MoodChanged,
    OwnerMessage,
    OwnerSignal,
    Sensor,
    TypingBurst,
)
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.moments import IslandNotice, MomentCandidate, MomentPolicy, why_last
from services.mind.owner_state import OwnerContext
from services.remote.context import origin_scope


class FakeClock:
    def __init__(self):
        self.value = datetime(2026, 11, 25, 10, tzinfo=UTC)

    def now(self):
        return self.value

    def advance(self, **interval):
        self.value += timedelta(**interval)


@pytest.fixture
def foundation(tmp_path, monkeypatch):
    monkeypatch.delenv('FRIDAY_ALIVE_CONFIG', raising=False)
    clock = FakeClock()
    store = StateStore(tmp_path / 'cognition.db', clock=clock, seed=42)
    bus = EventBus(clock=clock)
    settings_path = tmp_path / 'alive.json'

    def settings(**overrides):
        settings_path.write_text(json.dumps(overrides), encoding='utf-8')
        return load_settings(settings_path)

    yield clock, store, bus, settings
    bus.close()


def candidate(feature='test', *, key='a', urgency=.5, text='An offline test moment.'):
    return MomentCandidate(feature, text, urgency, 0, (), key, 'A local test supplied this candidate.')


def allow(now):
    return 'coding|normal|morning', ''


def test_config_merges_defaults_and_validates(foundation):
    _, _, _, settings = foundation
    defaults = settings()
    assert not defaults.demo.enabled
    assert not any(defaults.sensors.model_dump().values())
    override = settings(policy={'daily_limit': 0, 'quiet_hours': {'start': '23:30'}})
    assert override.policy.daily_limit == 0
    hours = override.policy.quiet_hours
    assert hours.end == defaults.policy.quiet_hours.end
    clock = FakeClock()
    clock.advance(hours=13, minutes=30)
    assert hours.contains(clock.now())
    clock.advance(minutes=31)
    assert hours.contains(clock.now())
    clock.advance(hours=7)
    assert not hours.contains(clock.now())
    for invalid in ({'sensors': {'typing': 'true'}},
                    {'demo': {'interval_minutes': 0}},
                    {'policy': {'quiet_hours': {'start': '25:00'}}}):
        with pytest.raises(ValidationError):
            settings(**invalid)


def test_state_and_event_replay_are_durable_and_opt_in(foundation):
    clock, store, bus, settings = foundation
    store.set('affect', 'level', {'score': .4})
    store.set('bond', 'level', 2)
    reopened = StateStore(store.path, clock=clock, seed=42)
    assert reopened.get('affect', 'level') == {'score': .4}
    assert reopened.get('bond', 'level') == 2
    assert reopened.random.random() == store.random.random()

    bus.configure_foundation(store, settings().sensors)
    assert bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(12)) is None
    assert bus.publish(EventName.APP_SWITCHED, AppSwitched('coding')) is None
    assert bus.replay() == []
    with pytest.raises(ValueError):
        bus.publish('owner.message', {'text': 'raw input'})
    with pytest.raises(ValidationError):
        TypingBurst(key_count=12, duration_seconds='raw keys')

    config = settings(sensors={'owner_message': True, 'typing': True, 'task': True})
    bus.configure_foundation(store, config.sensors)
    got_event = threading.Event()
    bus.subscribe('owner.*', lambda event: got_event.set())
    first = bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(12))
    assert got_event.wait(1)
    clock.advance(seconds=1)
    with origin_scope(True):
        assert bus.publish(EventName.OWNER_TYPING_BURST, TypingBurst(24, 9)) is None
        bus.publish('workspace.task_completed', {})
    bus.publish('workspace.task_completed', {'task': 'private task label'})
    bus.publish('mood.changed', {'mood': 'happy', 'message': 'legacy payload stays in memory'})
    later = EventBus()
    later.configure_foundation(reopened, config.sensors)
    replay = later.replay()
    assert [(row['topic'], row['payload']) for row in replay] == [
        ('owner.message', {'characters': 12}), ('task.completed', {'count': 1}),
    ]
    assert replay[0]['id'] == first['log_id']
    assert later.replay(first['log_id'], limit=1) == replay[1:]
    assert replay[1]['at'] - replay[0]['at'] == 1


def test_owner_context_merges_fresh_signals_and_honors_kill_and_forget(foundation):
    clock, store, bus, settings = foundation
    config = settings(sensors={'activity': True, 'affect': True}, owner={'signal_ttl_seconds': 60})
    bus.configure_foundation(store, config.sensors)
    view = OwnerContext(store, bus, config.owner)
    bus.publish('activity.app_changed',
                {'category': 'coding', 'app_name': 'Example', 'title': 'Never replay this'}, plugin_id='activity')
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('flow', .8))
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('load', .3))
    bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('neutral'))
    first = view.snapshot()
    assert (first.current_activity, first.flow, first.load, first.mood_guess, first.time_of_day) == (
        'coding', .8, .3, 'neutral', 'morning')
    assert first.bored is None
    assert bus.replay(limit=1)[0]['payload'] == {'category': 'coding'}
    with pytest.raises(FrozenInstanceError):
        first.flow = 0
    bus.publish('activity.app_changed',
                {'category': 'private', 'title': 'Incognito window'}, plugin_id='activity')
    assert view.snapshot().current_activity is None
    bus.forget('activity')
    assert all(row['topic'] != 'app.switched' for row in bus.replay())
    bus.kill_sensor(Sensor.AFFECT)
    bus.configure_foundation(StateStore(store.path, clock=clock), config.sensors)
    assert bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stress', .9)) is None
    assert view.snapshot().flow is None and view.snapshot().mood_guess is None
    bus.publish(EventName.APP_SWITCHED, AppSwitched('study'))
    assert view.snapshot().current_activity == 'study'
    clock.advance(seconds=61)
    assert view.snapshot().current_activity is None
    EventBus().kill_sensor(Sensor.ACTIVITY, store=store)
    assert bus.publish(EventName.APP_SWITCHED, AppSwitched('coding')) is None


def test_existing_local_message_and_stress_signal_copy_only_metadata(foundation, monkeypatch):
    from services.mind import emotion

    clock, store, bus, settings = foundation
    monkeypatch.setattr(emotion, 'event_bus', bus)
    monkeypatch.setattr(emotion, 'record', lambda *_: True)
    text = "I'm stressed about my exam."
    bus.configure_foundation(store, settings().sensors)
    assert emotion.note_owner(text, clock.now()) == 'owner_stressed'
    assert bus.replay() == []

    config = settings(sensors={'owner_message': True, 'affect': True})
    bus.configure_foundation(store, config.sensors)
    emotion.note_owner(text, clock.now())
    with origin_scope(True):
        emotion.note_owner(text, clock.now())
    assert [row['payload'] for row in bus.replay()] == [
        {'characters': len(text)}, {'metric': 'stress', 'value': 1},
    ]
    assert OwnerContext(store, bus, config.owner).snapshot().stress == 1


def test_policy_ranks_a_batch_and_logs_quiet_and_attention_checks(foundation):
    clock, store, bus, settings = foundation
    delivered = []

    def deliver(text, stamp):
        delivered.append((text, stamp))
        return True

    policy = MomentPolicy(store, bus, settings(), deliver=deliver, guard=allow)
    early = candidate('first', urgency=.1, text='Local-only wording.')
    chosen = candidate('second', urgency=.6, text=IslandNotice('Show a notice.'))
    tied = candidate('third', urgency=.6)
    assert policy.submit(early, chosen, tied) == chosen
    assert delivered == [('Show a notice.', clock.now().timestamp())]
    explanation = policy.why_last()
    assert 'second notice (urgency 0.60) was sent to Island' in explanation
    assert 'first text (urgency 0.10) was lower priority' in explanation
    assert 'third text (urgency 0.60) was lower priority' in explanation
    replay = bus.replay()
    assert len(replay) == 4
    assert replay[-1]['topic'] == 'moment.spoken'
    assert replay[-1]['payload']['proposal_id'] == replay[1]['id']
    assert 'Local-only wording' not in json.dumps(replay)
    assert 'Show a notice' not in json.dumps(replay)

    clock.advance(hours=12)
    policy.guard = lambda now: ('coding|study|evening', 'focus mode is active')
    assert policy.submit(candidate(key='b')) is None
    assert 'configured quiet hours' in policy.why_last()
    assert 'focus mode is active' in policy.why_last()
    assert bus.replay()[-1]['topic'] == 'moment.proposed'


def test_cooldown_and_daily_budget_over_three_days(foundation):
    clock, store, bus, settings = foundation
    policy = MomentPolicy(store, bus, settings(policy={'daily_limit': 2, 'cooldown_seconds': 60}),
                          deliver=lambda text, stamp: True, guard=allow)
    item = candidate()
    for _ in range(3):
        assert policy.submit(item) == item
        assert policy.submit(item) is None
        assert 'cooldown (60 seconds remaining)' in policy.why_last()
        clock.advance(seconds=60)
        assert policy.submit(item) == item
        assert policy.submit(candidate(key='different')) is None
        assert 'configured daily limit' in policy.why_last()
        assert '2/2' in policy.why_last()
        clock.advance(days=1, seconds=-60)
    assert sum(row['topic'] == 'moment.spoken' for row in bus.replay()) == 6
    assert why_last(StateStore(store.path)) == policy.why_last()


def test_new_and_legacy_paths_share_budget_across_concurrent_admission(foundation, monkeypatch):
    clock, store, bus, settings = foundation
    config = settings(policy={'daily_limit': 2, 'cooldown_seconds': 0})
    policy = MomentPolicy(store, bus, config, deliver=lambda text, stamp: True, guard=allow)
    entered, release = threading.Event(), threading.Event()

    def delayed(now):
        entered.set()
        assert release.wait(3)
        return allow(now)

    second = MomentPolicy(store, EventBus(), config, deliver=lambda text, stamp: True, guard=delayed)
    monkeypatch.setattr('services.mind.speech_budget.current', lambda *a, **k: ('normal|normal|morning', 'idle', ''))
    legacy = policy.speech.decide(clock.now(), 'legacy', 'Existing notice.', reason='Existing workflow.')
    assert legacy is not None
    policy.speech.finish(legacy, True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(second.submit, candidate('slow'))
        try:
            assert entered.wait(3)
            assert policy.submit(candidate('fast')) is not None
        finally:
            release.set()
        assert slow.result() is None
    assert sum(row['topic'] == 'moment.spoken' for row in bus.replay()) == 1
    assert 'slow text' in policy.why_last()
    assert 'configured daily limit' in policy.why_last()


def test_disconnected_and_failed_delivery_have_explanations(foundation):
    _, store, bus, settings = foundation
    policy = MomentPolicy(store, bus, settings(), ready=lambda: False, deliver=lambda *_: False, guard=allow)
    assert policy.submit(candidate()) is None
    assert 'no authenticated Island connection' in policy.why_last()
    policy.ready = lambda: True
    assert policy.submit(candidate()) is None
    assert 'Island delivery failed' in policy.why_last()
    assert all(row['topic'] != 'moment.spoken' for row in bus.replay())


def test_spoken_event_and_delivery_receipt_commit_together(foundation, monkeypatch):
    _, store, bus, settings = foundation
    policy = MomentPolicy(store, bus, settings(), deliver=lambda *_: True, guard=allow)
    finish = policy.speech.finish_in

    def interrupted_write(db, ident, accepted):
        finish(db, ident, accepted)
        raise sqlite3.OperationalError('completion failed')

    monkeypatch.setattr(policy.speech, 'finish_in', interrupted_write)
    with pytest.raises(sqlite3.OperationalError, match='completion failed'):
        policy.submit(candidate())
    assert [row['topic'] for row in bus.replay()] == ['moment.proposed']
    assert 'delivery unconfirmed' in policy.why_last()


@pytest.mark.parametrize('etiquette', [False, True])
@pytest.mark.parametrize('callback', [False, True])
def test_moment_reaches_authenticated_island_frame_offline(foundation, monkeypatch, etiquette, callback):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    from core.config import config
    from interfaces.api.routes import body, chat, system
    from services.friday_island_server import events, runtime
    from services.friday_island_server.config import load_config
    from services.friday_island_server.plugins import Registry
    from services.friday_island_server.server import ORIGINS, Bridge
    from services.mind.etiquette import DesktopInputs
    from services.mind import bond, jokes
    from services.mind.moments import island_policy

    clock, store, bus, settings = foundation
    monkeypatch.setattr(config, 'FRIDAY_LLM', 'off')
    monkeypatch.setattr('services.mind.speech_budget.current', lambda now, **kwargs: ('coding|normal|morning', 'idle', ''))
    monkeypatch.setattr('services.mind.cognition_context.live_state', lambda **kwargs: {})
    monkeypatch.setattr('services.mind.life_state.current', lambda *a, **k: {'can_initiate': True})
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    monkeypatch.setattr('services.quiet_mode.suppresses', lambda: False)
    monkeypatch.setattr(runtime, 'presence_summary', dict)
    monkeypatch.setattr(events, '_events', deque(maxlen=80))
    monkeypatch.setattr(events, '_sequence', 0)
    monkeypatch.setattr(events, '_listeners', set())
    monkeypatch.setattr(events, '_live_listeners', set())
    monkeypatch.setattr(events, '_private', {})
    opening = object()
    events.listen(opening, True)
    assert not events.live_connected()
    assert not events.publish('notification', 'No live cursor', require_listener=True)
    events.listen(opening, False)

    async def stub(**kwargs):
        return {}

    monkeypatch.setattr(chat, 'automation_status', stub)
    monkeypatch.setattr(body, 'body', stub)
    monkeypatch.setattr(system, 'get_runtime_status', lambda: SimpleNamespace(model_dump=dict))
    policy = island_policy(store=store, bus=bus, settings=settings(
        sensors={'etiquette': etiquette, 'jokes': callback, 'bond': callback},
        demo={'enabled': not callback, 'interval_minutes': .25}, jokes={'min_gap_hours': 0},
    ))
    if callback:
        monkeypatch.setattr(jokes.personality, 'is_on', lambda: True)
        ledger = policy.bond
        ledger.settings = ledger.settings.model_copy(update={'opt_in': {'inside_jokes': True}})
        with store.connection() as db:
            profile = ledger._state(db)
            profile.update(active_days=24, scores=ledger.settings.tiers[3].minimum | {'care_license': 0.})
            store.set(bond.SOURCE, 'state', profile, db=db)
        policy.jokes.context = lambda _: jokes.Context(project='test')
        policy.jokes.observe('the cursed one')
        policy.jokes.observe('haha')
    if etiquette:
        policy.etiquette.sampler = lambda now: DesktopInputs(idle_seconds=20)
    from services.mind import emotion
    from services.mind.inner_weather import InnerWeather, load_settings

    weather = InnerWeather(store, bus, load_settings())
    initial_mood = weather.tick()
    monkeypatch.setattr(emotion, 'inner_weather', (weather, None))
    monkeypatch.setattr('services.plugin_runtime.current_manager', lambda: None)
    monkeypatch.setattr('services.quiet_mode.enabled', lambda: False)
    path = store.path.with_name('island.json')
    token = load_config(path).connection.token
    bridge = Bridge(path=path, registry=Registry([]), runtime=runtime.FridayRuntime(moments=policy))

    async def check():
        async with serve(bridge.handle, '127.0.0.1', 0, origins=ORIGINS) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}', origin=ORIGINS[0]) as ws:
                await ws.send(json.dumps({'v': 1, 'type': 'handshake', 'id': 'test', 'token': token}))

                async def frame(kind):
                    while True:
                        message = json.loads(await ws.recv())
                        if message['type'] == kind:
                            return message

                assert (await frame('handshake'))['ok']
                first = await frame('runtime_state')
                assert first['events'] == []
                assert first['inner_weather']['label'] == initial_mood.label
                assert (await frame('runtime_state'))['events'] == []  # First tick schedules the demo.
                weather.record('praise')
                weather.record('praise')
                clock.advance(seconds=15)
                changed_mood = weather.tick()
                if callback:
                    assert await asyncio.to_thread(policy.jokes.tick)
                live = await frame('runtime_state')
                assert live['inner_weather']['label'] == changed_mood.label != initial_mood.label
                assert live['inner_weather']['behaviour']['idle_set'] != first['inner_weather']['behaviour']['idle_set']
                notices = live['events']
                assert len(notices) == 1
                if callback:
                    assert 'the cursed one' in notices[0]['text']
                else:
                    assert notices[0]['text'] == 'The offline moments demo reached Island.'
                assert notices[0]['kind'] == ('moment' if etiquette else 'notification') and notices[0]['transient'] is True
                assert notices[0]['at'] == clock.now().timestamp()
                if etiquette:
                    notice = notices[0]
                    assert notice['level'] == 2 and notice['expires_at'] > notice['at']
                    for outcome in ('shown', 'dismissed'):
                        await ws.send(json.dumps({'v': 1, 'type': 'runtime_action', 'id': outcome, 'action': 'moment_feedback',
                                                  'value': f"{notice['proposal_id']}:{outcome}"}))
                        assert (await frame('runtime_action'))['ok']
                    clock.advance(seconds=policy.etiquette.settings.display_seconds[1])
                    assert all(row['kind'] != 'moment' for row in events.snapshot(since=0, now=clock.now().timestamp())['events'])

    asyncio.run(asyncio.wait_for(check(), timeout=10))
    expected = ['moment.presented', 'moment.feedback'] if etiquette else ['moment.spoken']
    assert [row['topic'] for row in bus.replay() if row['topic'].startswith('moment.')] == ['moment.proposed', *expected]
    if callback:
        clock.advance(minutes=1)
        policy.jokes.tick()
        [learned] = jokes.list_jokes(store)
        assert learned.uses == 1
        assert learned.failures == int(etiquette)
        assert 'project, hour matched' in policy.why_last()
    else:
        assert 'configured demo interval elapsed' in policy.why_last()
