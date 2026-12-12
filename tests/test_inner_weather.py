from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from math import exp
from random import Random

import pytest

from core.alive_config import load_settings as alive_settings
from core.alive_events import (
    AppSwitched,
    EventName,
    OwnerMessage,
    Sensor,
    SuggestionFeedback,
    TaskCompleted,
)
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.inner_weather import DayInputs, InnerWeather, classify, load_settings
from services.mind.inner_weather_inputs import DaySignals
from services.mind.moments import MomentPolicy


class FakeClock:
    value = datetime(2026, 11, 18, 12, tzinfo=UTC)

    def now(self):
        return self.value

    def advance(self, **duration):
        self.value += timedelta(**duration)


@pytest.fixture
def weather(tmp_path):
    clock = FakeClock()
    store = StateStore(tmp_path / 'cognition.db', clock=clock)
    bus = EventBus(clock=clock)
    config = load_settings().model_copy(update={'clock_weights': [0., 0., 0.]})
    yield clock, store, bus, config
    bus.close()


def test_event_delta_and_exact_fast_decay(weather):
    clock, store, bus, config = weather
    model = InnerWeather(store, bus, config)
    normal = model.tick()
    event = config.events['task_finished']
    reacted = model.record('task_finished')
    assert reacted.axes == pytest.approx([base + config.fast_mix * delta for base, delta in zip(normal.axes, event.delta)])
    assert model.record('unknown') is None
    clock.advance(seconds=event.tau)
    faded = model.tick(force=True)
    saved = store.get('inner-weather', 'state')
    assert saved['fast'][str(event.tau)] == pytest.approx([delta / exp(1) for delta in event.delta])
    assert all(base < after < before for base, after, before in zip(normal.axes, faded.axes, reacted.axes))
    assert all(value > 0 for value in saved['slow'])


def test_slow_integrates_day_and_six_hour_restart_uses_same_sqlite(weather):
    clock, store, bus, config = weather
    model = InnerWeather(store, bus, config, inputs=lambda db, now: DayInputs(completed=4, accepted=3))
    baseline = model.tick()
    clock.advance(hours=5)
    end = model.tick()
    assert end.valence > baseline.valence + .3
    assert end.label != baseline.label
    clock.advance(hours=6)
    restarted = InnerWeather(StateStore(store.path, clock=clock), bus, config)
    resumed = restarted.tick()
    assert baseline.valence < resumed.valence < baseline.valence + .1
    assert bus.recent('mood.changed')[-1]['payload']['inner_weather']['label'] == resumed.label
    with store.connection() as db:
        log = db.execute('SELECT samples FROM inner_weather_daily').fetchone()
        assert log['samples'] == 3
    assert 'closest' in restarted.explain()


def test_centroids_bounds_and_personality(weather):
    _, store, bus, config = weather
    for label, point in config.centroids.items():
        mood, scores = classify(tuple(point), config.centroids)
        assert mood.label == label and scores[label] == 0
        assert 0 <= mood.intensity <= 1
    model = InnerWeather(store, bus, config, traits=lambda: {'warmth': 1, 'sass': 0, 'verbosity': 1})
    assert model.tick().axes != tuple(config.baseline)
    rng = Random(720)
    for _ in range(80):
        mood = model.record(rng.choice(list(config.events)))
        assert all(-1 <= axis <= 1 for axis in mood.axes)


def test_debounce_coalesces_and_moment_policy_can_withhold_once_a_day(weather):
    clock, store, bus, config = weather
    config = config.model_copy(update={'mood_lines': True, 'line_distance': .1})
    delivered = []
    policy = MomentPolicy(store, bus, alive_settings(), deliver=lambda *args: delivered.append(args),
                          guard=lambda now: ('coding|focus|day', 'focus is active'))
    model = InnerWeather(store, bus, config, submit=policy.submit)
    assert model.tick().label == 'content'
    model.record('praise')
    model.record('praise')
    clock.advance(seconds=3)
    assert model.tick(force=True).label in {'bright', 'playful'}
    assert len(bus.recent('mood.changed')) == 1
    clock.advance(seconds=3)
    settled = model.tick(force=True)
    assert bus.recent('mood.changed')[-1]['payload']['inner_weather']['label'] == settled.label
    assert len(bus.recent('mood.changed')) == 2
    assert len(bus.recent(EventName.MOMENT_PROPOSED)) == 1
    assert not delivered and 'focus is active' in policy.why_last()

    clock.advance(hours=2)
    model.record('low_battery')
    model.record('low_battery')
    clock.advance(seconds=6)
    model.tick(force=True)
    assert len(bus.recent('mood.changed')) == 3
    assert len(bus.recent(EventName.MOMENT_PROPOSED)) == 1


def test_existing_sensors_project_numeric_inputs_and_kill_switch_takes_effect(weather, monkeypatch):
    clock, store, bus, config = weather
    from services.proactive import deadlines

    monkeypatch.setattr(deadlines, 'load', lambda **kwargs: [
        {'due': '2026-11-18T10:00', 'what': 'private title', 'done': True},
        {'due': '2026-11-18T11:00', 'what': 'private title', 'done': False},
    ])
    signals = DaySignals(bus, config)
    base = alive_settings().sensors
    bus.configure_foundation(store, base)
    assert bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(40)) is None
    with store.connection() as db:
        assert signals.read(db, clock.now()) == DayInputs()
    bus.configure_foundation(store, base.model_copy(update={
        'owner_message': True, 'activity': True, 'task': True, 'mood_feedback': True, 'mood_weather': True, 'affect': True,
    }))
    now = clock.now()
    for days in range(1, 5):
        clock.value = (now - timedelta(days=days)).replace(hour=8)
        bus.publish(EventName.APP_SWITCHED, AppSwitched('study'))
    clock.value = now.replace(hour=6)
    bus.publish(EventName.APP_SWITCHED, AppSwitched(None))
    clock.value = now.replace(hour=10)
    bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(40))
    clock.value = now
    bus.publish(EventName.TASK_COMPLETED, TaskCompleted(2))
    bus.publish(EventName.SUGGESTION_FEEDBACK, SuggestionFeedback(True))
    bus.publish(EventName.SUGGESTION_FEEDBACK, SuggestionFeedback(False))
    signals.note_weather(0, clock.now())
    with store.connection() as db:
        db.execute('CREATE TABLE life_reactions(reaction TEXT, at REAL)')
        db.executemany('INSERT INTO life_reactions VALUES(?,?)',
                       [(reaction, now.timestamp()) for reaction in ('acted_on', 'ignored', 'ignored', 'answered')])
        assert signals.read(db, clock.now()) == DayInputs(
            interactions=1, accepted=2, ignored=3, completed=3, overdue=1,
            first_activity_delta_minutes=120, quiet_seconds=3600, weather=1,
        )
    model = InnerWeather(store, bus, config, inputs=signals.read)
    model.tick()
    for sensor in (Sensor.OWNER_MESSAGE, Sensor.ACTIVITY, Sensor.TASK, Sensor.MOOD_FEEDBACK,
                   Sensor.MOOD_WEATHER, Sensor.AFFECT):
        bus.kill_sensor(sensor)
    assert model.record('praise', sensor=Sensor.AFFECT) is None
    with store.connection() as db:
        assert signals.read(db, clock.now()) == DayInputs()
        assert 'private title' not in db.execute('SELECT receipt FROM inner_weather_decisions').fetchone()[0]


def test_local_praise_reaches_inner_weather_after_opt_in(weather, monkeypatch):
    from services.mind import cognition_commands, emotion

    clock, store, bus, config = weather
    sensors = alive_settings().sensors.model_copy(update={'affect': False})
    bus.configure_foundation(store, sensors)
    model = InnerWeather(store, bus, config)
    monkeypatch.setattr(emotion, 'inner_weather', (model, None))
    monkeypatch.setattr(emotion, 'event_bus', bus)
    monkeypatch.setattr(emotion, 'storage_path', lambda: store.path.with_name('persona.json'))
    monkeypatch.setattr(emotion, 'publish_face', lambda *_: None)
    assert model.tick().label == 'content'
    assert emotion.note_owner('Thanks Friday!', clock.now()) == 'praise'
    assert store.get('inner-weather', 'state')['fast'] == {}

    bus.configure_foundation(store, sensors.model_copy(update={'affect': True}))
    for _ in range(2):
        assert emotion.note_owner('Thanks Friday!', clock.now()) == 'praise'
    clock.advance(seconds=max(config.debounce_seconds, config.publish_interval))
    assert model.tick(force=True).label == 'bright'
    command = cognition_commands.match_command('Why is your mood different?')
    assert command == 'inner_weather'
    answer = copy_context().run(cognition_commands.run, command)
    assert answer.success and 'praise' in answer.message and 'bright' in answer.message
