"""Clock-driven world inputs, offline behavior, and shared Moments admission."""
import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from test_moments import allow, foundation  # noqa: F401

from core.alive_events import Sensor
from services.activity.routine_model import Span
from services.friday_island_server.runtime import FridayRuntime
from services.mind import world_inputs as inputs
from services.mind.bond import Profile
from services.mind.bond_settings import SCORES
from services.mind.etiquette import DesktopInputs
from services.mind.inner_weather import load_settings as load_mood
from services.mind.inner_weather_inputs import DaySignals
from services.mind.moments import IslandNotice, MomentCandidate, MomentPolicy
from services.mind.world_sky import moon_phase, solar_times
from services.mind.world_state import TOPIC, World

IST = inputs.timezone_for('Asia/Kolkata')


def at(y, m, d, hour, minute=0):
    return datetime(y, m, d, hour, minute, tzinfo=IST)


@pytest.fixture(autouse=True)
def shipped_world_config(monkeypatch):
    monkeypatch.delenv('FRIDAY_WORLD_CONFIG', raising=False)
    monkeypatch.delenv('FRIDAY_WORLD_CALENDAR', raising=False)


@pytest.fixture
def desk(foundation, monkeypatch):  # noqa: F811
    clock, store, bus, settings = foundation
    clock.value = at(2026, 11, 8, 12)
    cfg = settings(sensors={'world_state': True, 'etiquette': True, 'bond': True, 'push': False, 'mood_weather': True},
                   policy={'quiet_hours': None, 'cooldown_seconds': 0})
    data = SimpleNamespace(clock=clock, store=store, bus=bus, delivered=[], requests=[], offline=False, tier=1,
                           show=True, seconds=None, arrival=None, code=61)

    def present(*args):
        data.delivered.append(args)
        return data.show

    policy = MomentPolicy(store, bus, cfg, guard=allow, etiquette_inputs=lambda _: DesktopInputs(idle_seconds=20),
                          present_local=present, deliver=lambda *_: pytest.fail('World notice bypassed Etiquette'))
    monkeypatch.setattr(policy.bond, 'profile', lambda **_: Profile(True, dict.fromkeys(SCORES, 45.), data.tier, 42))
    data.policy = policy

    def fetch(city, rules):
        data.requests.append(city.name)
        if data.offline:
            raise OSError('no network')
        stamp = int(clock.now().timestamp())
        return inputs.Forecast(celsius=24., code=data.code, hours=[
            inputs.ForecastHour(at=stamp + 3600, code=data.code, probability=85)])

    def build(*, calendar=None, policy=policy, fetch=fetch):
        return World(store, bus, inputs.load_rules(), inputs.load_calendar() if calendar is None else calendar,
                     policy=policy, fetch=fetch, screen=lambda *_: data.seconds, classes=lambda _: data.arrival)

    data.build = build
    return data


def test_sunrise_sunset_and_civil_twilight_against_kolkata_tables():
    # Time and Date's Kolkata table for 2026-06-21, to the nearest minute.
    day = date(2026, 6, 21)
    sun = solar_times(day, IST, 22.57, 88.36)
    expected = [at(2026, 6, 21, 4, 27), at(2026, 6, 21, 4, 52),
                at(2026, 6, 21, 18, 23), at(2026, 6, 21, 18, 49)]
    for calculated, published in zip((sun.dawn, sun.sunrise, sun.sunset, sun.dusk), expected, strict=True):
        assert calculated == pytest.approx(published.timestamp(), abs=120)
    assert sun.phase(at(2026, 6, 21, 4, 40).timestamp(), 30)[0] == 'dawn'
    assert sun.phase(at(2026, 6, 21, 12).timestamp(), 30)[0] == 'day'
    assert sun.phase(at(2026, 6, 21, 18, 5).timestamp(), 30)[0] == 'sunset'
    assert sun.phase(at(2026, 6, 21, 21).timestamp(), 30) == ('night', 0)


def test_polar_sun_without_rise_or_set():
    summer = solar_times(date(2026, 6, 21), UTC, 78.22, 15.65)
    winter = solar_times(date(2026, 12, 21), UTC, 78.22, 15.65)
    assert summer.sunrise is None and summer.phase(0, 30) == ('day', None)
    assert winter.sunset is None and winter.phase(0, 30) == ('night', 0)


def test_moon_phase_against_known_new_and_full_moon():
    # Time and Date's Kolkata phase table for June 2026. The model uses a mean lunar month.
    new, dark = moon_phase(at(2026, 6, 15, 8, 24).timestamp())
    full, bright = moon_phase(at(2026, 6, 30, 5, 26).timestamp())
    assert new == 'new' and dark < .025
    assert full == 'full' and bright > .975


def test_calendar_supports_dated_holidays_birthdays_and_exam_ranges():
    calendar = inputs.load_calendar()
    assert inputs.todays_event(calendar, date(2026, 11, 8)).name == 'Diwali'
    assert inputs.todays_event(calendar, date(2027, 3, 23)).name == 'Holi'
    assert inputs.todays_event(calendar, date(2030, 8, 15)).name == 'Independence Day'
    birthday = inputs.CalendarEvent(date='12-25', name='My birthday', kind='birthday')
    exam = inputs.CalendarEvent(date='12-28', through='01-05', name='Exam season', kind='exam')
    assert inputs.todays_event(calendar + [birthday, exam], date(2026, 12, 25)) == birthday
    assert inputs.todays_event(calendar + [birthday, exam], date(2027, 1, 3)) == exam
    assert inputs.todays_event(calendar + [birthday, exam], date(2027, 1, 6)) is None
    with pytest.raises(ValueError):
        inputs.CalendarEvent(date='2026-02-29', name='Invalid', kind='event')


def test_off_by_default_city_time_and_local_festival_bus(desk):
    world = desk.build(policy=None)
    dusk = world.view()['sun']['dusk']
    world.tick()
    view = world.view()
    assert not desk.requests and view['temperature_c'] is None and dusk is not None
    assert (view['event_name'], view['accessory'], view['weather_source']) == ('Diwali', 'diya', 'off')
    event = [row for row in desk.bus.recent() if row['topic'] == TOPIC][-1]
    assert event['payload'] == view and 'latitude' not in event['payload'] and 'city' not in event['payload']
    desk.clock.value = at(2026, 11, 9, 0, 1).astimezone(UTC)
    world.tick()
    assert world.view()['sky_phase'] == 'night' and world.view()['event_name'] is None


def test_weather_ttl_restart_stale_fallback_and_one_call_off(desk):
    world = desk.build(policy=None)
    assert world.control('world_weather', 'on')['ok']
    world.tick()
    assert world.view()['precipitation'] == 'rain'
    assert desk.requests == ['Kolkata']
    desk.clock.advance(minutes=29)
    world = desk.build(policy=None)
    world.tick()
    assert world.view()['weather_source'] == 'fresh' and len(desk.requests) == 1
    desk.clock.advance(minutes=1)
    desk.offline = True
    world.tick()
    assert world.view()['weather_source'] == 'cached'
    assert world.view()['temperature_c'] == 24 and world.view()['precipitation'] == 'none'
    assert world.mood_input(desk.clock.now()) == (None, 0.)
    world.tick()
    assert len(desk.requests) == 2
    desk.clock.advance(hours=12)
    world.tick()
    assert world.view()['weather_source'] == 'offline' and world.view()['temperature_c'] is None
    assert world.view()['sun']['sunset'] is not None
    assert world.control('world_weather', 'off')['ok']
    assert desk.store.get('world', 'forecast') is None
    desk.clock.advance(hours=1)
    world.tick()
    assert len(desk.requests) == 3 and world.view()['weather_source'] == 'off'


def test_weather_kill_discards_in_flight_response(desk):
    def fetch(city, rules):
        assert world.control('world_weather', 'off')['ok']
        return inputs.Forecast(celsius=21., code=0, hours=[])

    world = desk.build(policy=None, fetch=fetch)
    world.control('world_weather', 'on')
    world.tick()
    assert world.view()['temperature_c'] is None
    assert desk.store.get('world', 'forecast') is None


def test_city_change_and_private_runtime_settings(desk, monkeypatch):
    world = desk.build()
    runtime = FridayRuntime(moments=desk.policy, world=world)
    lookup = asyncio.run(runtime.action('world_settings'))
    assert lookup['city'] == 'kolkata' and not lookup['weather']
    assert asyncio.run(runtime.action('world_weather', 'on'))['ok']
    world.tick()
    result = asyncio.run(runtime.action('world_city', 'mumbai'))
    assert result['ok'] and result['world']['sun']['sunset'] != lookup['world']['sun']['sunset']
    assert result['world']['temperature_c'] is None
    assert not asyncio.run(runtime.action('world_city', 'https://elsewhere.test'))['ok']
    world.tick()
    assert desk.requests == ['Kolkata', 'Mumbai']
    assert desk.build().control('world_settings')['city'] == 'mumbai'
    monkeypatch.setattr('services.desktop_visibility.suppressed', lambda: False)
    assert asyncio.run(runtime.snapshot())['world_state']['weather_source'] == 'fresh'
    assert asyncio.run(runtime.action('world_notices', 'off'))['ok']
    assert not desk.bus.sensor_enabled(Sensor.WORLD_STATE)


def test_weather_query_sends_only_fixed_city_coordinates(monkeypatch):
    sent = []
    stamp = int(at(2026, 11, 8, 14).timestamp())

    def get(latitude, longitude, **fields):
        sent.append((latitude, longitude, fields))
        return {'current': {'temperature_2m': 25, 'weather_code': 61},
                'hourly': {'time': [stamp], 'precipitation_probability': [80], 'weather_code': [63]}}

    monkeypatch.setattr(inputs, 'request_forecast', get)
    cfg = inputs.load_rules()
    forecast = inputs.fetch_forecast(cfg.cities[cfg.default_city], cfg)
    assert sent == [(22.57, 88.36, {'timeout': 3, 'current': 'temperature_2m,weather_code',
                                    'hourly': 'precipitation_probability,weather_code', 'timeformat': 'unixtime',
                                    'timezone': 'GMT', 'forecast_hours': 6})]
    assert forecast.rain_chance(stamp - 1800, stamp - 300) == 80
    assert forecast.rain_chance(stamp, stamp + 1800) == 0
    monkeypatch.setattr(inputs, 'request_forecast', lambda *_a, **_k: {'current': []})
    with pytest.raises(TypeError, match='weather response'):
        inputs.fetch_forecast(cfg.cities[cfg.default_city], cfg)


def test_world_mood_input_gated_with_existing_fallback(desk):
    world = desk.build(policy=None)
    world.control('world_weather', 'on')
    world.tick()
    signals = DaySignals(desk.bus, load_mood(), world=world.mood_input)
    with desk.store.connection() as db:
        assert signals.read(db, desk.clock.now()).weather == signals.settings.weather_scores[61]
    world.control('world_weather', 'off')
    desk.clock.value = at(2026, 11, 8, 22)
    world.tick()
    with desk.store.connection() as db:
        assert signals.read(db, desk.clock.now()).weather == world.rules.dark_mood_delta
    desk.bus.kill_sensor(Sensor.MOOD_WEATHER)
    with desk.store.connection() as db:
        assert signals.read(db, desk.clock.now()).weather == 0.


def test_festival_daily_cap_survives_restart_and_policy_direct_duplicate(desk):
    one = inputs.CalendarEvent(date='11-08', through='11-09', name='Festival', kind='festival')
    world = desk.build(calendar=[one])
    world.tick()
    assert len(desk.delivered) == 1 and desk.delivered[0][0] == Sensor.WORLD_STATE
    assert 'Festival' in desk.delivered[0][3]
    desk.clock.advance(hours=2)
    world = desk.build(calendar=[one])
    world.tick()
    assert len(desk.delivered) == 1
    duplicate = MomentCandidate(Sensor.WORLD_STATE, IslandNotice('Festival again'), .5, 1, (),
                                'world.festival.2026-11-08', 'A duplicate suggestion from the same day.')
    assert desk.policy.submit(duplicate) is None
    assert 'already offered today' in desk.policy.why_last()
    desk.clock.advance(days=1)
    world.tick()
    assert len(desk.delivered) == 2


def test_bond_and_etiquette_then_retry_failed_delivery(desk):
    world = desk.build()
    desk.tier = 0
    world.tick()
    assert not desk.delivered
    desk.tier = 1
    desk.bus.kill_sensor(Sensor.ETIQUETTE)
    desk.clock.advance(minutes=5)
    world.tick()
    assert not desk.delivered
    desk.store.set('sensors', Sensor.ETIQUETTE, True)
    desk.show = False
    desk.clock.advance(minutes=5)
    world.tick()
    assert len(desk.delivered) == 1
    desk.show = True
    desk.clock.advance(minutes=5)
    world.tick()
    assert len(desk.delivered) == 2


def test_sunset_and_late_notices_need_observed_screen_time(desk):
    desk.clock.value = at(2026, 6, 21, 18)
    world = desk.build(calendar=[])
    world.tick()
    assert not desk.delivered
    desk.seconds = 3 * 3600
    desk.clock.advance(minutes=5)
    world.tick()
    assert 'Sunset is coming up after 3.0 hours' in desk.delivered[-1][3]
    desk.clock.value = at(2026, 6, 21, 21, 10)
    world.tick()
    assert 'Long day' in desk.delivered[-1][3]
    desk.clock.advance(minutes=30)
    world.tick()
    assert len(desk.delivered) == 2


def test_rain_notice_requires_fresh_forecast_and_departure_window(desk):
    desk.clock.value = at(2026, 6, 21, 12)
    world = desk.build(calendar=[])
    world.control('world_weather', 'on')
    desk.arrival = desk.clock.now().timestamp() + 80 * 60
    world.tick()
    assert not desk.delivered
    desk.clock.advance(minutes=25)
    world.tick()
    assert 'umbrella' in desk.delivered[-1][3]
    desk.clock.advance(days=1)
    desk.arrival = desk.clock.now().timestamp() + 40 * 60
    desk.offline = True
    world.tick()
    assert len(desk.delivered) == 1


def test_screen_evidence_counts_union_without_idle_or_privacy_gaps(monkeypatch):
    now = at(2026, 6, 21, 18)
    stamp = now.timestamp()
    rules = inputs.load_rules().moments
    monkeypatch.setattr('services.activity.routine_inputs.active_desktop', lambda: True)
    monkeypatch.setattr('services.activity.routine_inputs.activity', lambda *_a, **_k: [
        Span(stamp - 420, stamp - 300, 'coding'), Span(stamp - 330, stamp - 200, 'coding'),
        Span(stamp - 200, stamp - 80, 'idle'), Span(stamp - 50, stamp - 10, 'other')])
    assert inputs.screen_time(now, rules) == 260.
    monkeypatch.setattr('services.activity.routine_inputs.active_desktop', lambda: False)
    assert inputs.screen_time(now, rules) is None
