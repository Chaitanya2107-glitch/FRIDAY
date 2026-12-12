"""Local world snapshot, opt-in forecast cache, and candidates for Moments."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, time
from string import Template
from threading import RLock
from typing import TYPE_CHECKING

import httpx

from core.alive_events import Sensor
from core.errors import FridayError
from services.mind import world_inputs as inputs
from services.mind.world_sky import SunTimes, moon_phase, solar_times

if TYPE_CHECKING:
    from core.state_store import StateStore
    from services.event_bus import EventBus
    from services.mind.moments import MomentPolicy

logger = logging.getLogger(__name__)
NAMESPACE = 'world'
TOPIC = 'world.snapshot'
NOTICE_KINDS = ('rain', 'festival', 'sunset', 'late')
INPUT_ERRORS = (FridayError, OSError, TypeError, ValueError, KeyError, sqlite3.Error)


@dataclass(frozen=True)
class WorldState:
    at: float
    day: str
    sky_phase: str
    daylight_left_seconds: int | None
    sun: SunTimes
    moon_phase: str
    moon_illumination: float
    temperature_c: float | None
    weather_label: str | None
    weather_source: str
    weather_at: float | None
    weather_code: int | None
    precipitation: str
    event_name: str | None
    event_kind: inputs.KIND | None
    accessory: inputs.ACCESSORY | None


def daily_delivery(db, key: str) -> bool:
    return db.execute("SELECT 1 FROM moment_decisions m JOIN etiquette_deliveries e USING(proposal_id) "
                      "WHERE m.cooldown_key=? AND e.outcome IS NOT 'failed' LIMIT 1", (key,)).fetchone() is not None


class World:
    def __init__(self, store: StateStore, bus: EventBus, rules: inputs.WorldRules, calendar: list[inputs.CalendarEvent], *,
                 policy: MomentPolicy | None = None, fetch=inputs.fetch_forecast, screen=inputs.screen_time, classes=inputs.next_class):
        self.store, self.bus, self.policy = store, bus, policy
        self.rules, self.calendar = rules, calendar
        self.fetch, self.screen, self.classes = fetch, screen, classes
        self.lock = RLock()
        self.generation = 0
        self.state: WorldState | None = None
        self.next_weather = self.next_check = float('-inf')
        store.migrate("""
            CREATE TABLE IF NOT EXISTS world_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, inputs TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS world_decision_at ON world_decisions(at);
        """)
        with store.connection() as db:
            selected = store.get(NAMESPACE, 'city', db=db)
            self.city_id = selected if isinstance(selected, str) and selected in rules.cities else rules.default_city
            self.weather_enabled = store.get(NAMESPACE, 'weather_enabled', False, db=db) is True
            saved = store.get(NAMESPACE, 'forecast', db=db) if self.weather_enabled else None
        self.cache = self._load_cache(saved)
        if self.cache and self.cache.fetched_at <= store.clock.now().timestamp():
            self.next_weather = self.cache.fetched_at + rules.weather_cache_minutes * 60
        self._refresh(store.clock.now().timestamp())

    @property
    def city(self) -> inputs.City:
        return self.rules.cities[self.city_id]

    def _load_cache(self, data) -> inputs.CachedForecast | None:
        if data is None:
            return None
        try:
            cache = inputs.CachedForecast.model_validate(data)
            if (cache.city, cache.latitude, cache.longitude) == (self.city_id, self.city.latitude, self.city.longitude):
                return cache
        except ValueError:
            logger.debug('World forecast cache is invalid')
        return None

    def _record(self, stamp: float, action: str, **evidence) -> None:
        with self.store.connection() as db:
            db.execute('INSERT INTO world_decisions(at,action,inputs) VALUES(?,?,?)',
                       (stamp, action, json.dumps(evidence, allow_nan=False)))
            db.execute('DELETE FROM world_decisions WHERE at<?', (stamp - self.rules.decision_retention_days * 86400,))

    def _refresh(self, stamp: float) -> None:
        from services.proactive.briefing import WEATHER_WORDS

        city = self.city
        zone = inputs.timezone_for(city.timezone)
        now = datetime.fromtimestamp(stamp, zone)
        sun = solar_times(now.date(), zone, city.latitude, city.longitude)
        phase, daylight = sun.phase(stamp, self.rules.twilight_minutes)
        moon, light = moon_phase(stamp)
        event = inputs.todays_event(self.calendar, now.date())
        cache = self.cache if self.weather_enabled else None
        age = stamp - cache.fetched_at if cache else -1.
        weather = cache.forecast if cache and 0 <= age <= self.rules.weather_stale_hours * 3600 else None
        fresh = weather is not None and age < self.rules.weather_cache_minutes * 60
        source = ('fresh' if fresh else 'cached' if weather else 'offline') if self.weather_enabled else 'off'
        accessory = event.accessory if event else None
        if accessory is None:
            if event and event.kind in ('festival', 'birthday'):
                accessory = 'party_hat'
            elif now.month in self.rules.winter_months and (not fresh or weather.celsius <= self.rules.scarf_max_celsius):
                accessory = 'scarf'
            elif fresh and weather.code == 0 and phase == 'day':
                accessory = 'sunglasses'
        current = WorldState(stamp, now.date().isoformat(), phase, daylight, sun, moon, round(light, 3),
                             weather.celsius if weather else None,
                             WEATHER_WORDS.get(weather.code, 'unknown conditions') if weather else None,
                             source, cache.fetched_at if weather else None, weather.code if weather else None,
                             weather.precipitation if fresh else 'none', event.name if event else None,
                             event.kind if event else None, accessory)
        previous = self.state
        self.state = current
        visual = ('sky_phase', 'moon_phase', 'event_kind', 'accessory', 'weather_source', 'weather_code', 'precipitation')
        if previous is None or any(getattr(current, key) != getattr(previous, key) for key in visual):
            self._record(stamp, 'world_snapshot', **{key: getattr(current, key) for key in visual},
                         daylight_seconds=daylight, temperature_c=current.temperature_c)
        if current != previous:
            self.bus.publish(TOPIC, asdict(current), plugin_id=NAMESPACE)

    def mood_input(self, now: datetime) -> tuple[int | None, float]:
        # Inner Weather can call this while holding a SQLite write transaction.
        state = self.state
        if state is None:
            return None, 0.
        stamp = now.timestamp()
        live = (self.weather_enabled and state.weather_source == 'fresh' and state.weather_at is not None
                and 0 <= stamp - state.weather_at < self.rules.weather_cache_minutes * 60)
        dark = self.rules.dark_mood_delta if state.sky_phase == 'night' else 0.
        return state.weather_code if live else None, dark

    def view(self) -> dict | None:
        state = self.state
        return asdict(state) if state is not None else None

    def control(self, action: str, value: str = '') -> dict:
        with self.lock:
            stamp = self.store.clock.now().timestamp()
            if action == 'world_city' and value in self.rules.cities:
                if value != self.city_id:
                    self._configure(stamp, value, self.weather_enabled, 'city_changed')
            elif action == 'world_weather' and value in ('on', 'off'):
                if (value == 'on') != self.weather_enabled:
                    self._configure(stamp, self.city_id, value == 'on', f'weather_{value}')
            elif action == 'world_notices' and value in ('on', 'off'):
                if value == 'on' and not (self.policy and self.policy.settings.sensors.world_state):
                    return {'ok': False, 'text': 'Enable sensors.world_state in your local alive config first.'}
                self.store.set('sensors', Sensor.WORLD_STATE, value == 'on')
                self.next_check = stamp
                self._record(stamp, f'notices_{value}')
            elif action != 'world_settings' or value:
                return {'ok': False, 'text': 'Choose a configured city or a valid World setting.'}
            with self.store.connection() as db:
                row = db.execute('SELECT action,inputs FROM world_decisions ORDER BY id DESC LIMIT 1').fetchone()
            return {'ok': True, 'world': self.view(), 'city': self.city_id, 'timezone': self.city.timezone,
                    'cities': [(key, city.name) for key, city in self.rules.cities.items()],
                    'weather': self.weather_enabled, 'notices': self.bus.sensor_enabled(Sensor.WORLD_STATE),
                    'notices_allowed': bool(self.policy and self.policy.settings.sensors.world_state),
                    'decision': {'action': row['action'], 'inputs': json.loads(row['inputs'])} if row else None}

    def _configure(self, stamp: float, city_id: str, weather: bool, action: str) -> None:
        with self.store.connection() as db:
            self.store.set(NAMESPACE, 'city', city_id, db=db)
            self.store.set(NAMESPACE, 'weather_enabled', weather, db=db)
            self.store.set(NAMESPACE, 'forecast', None, db=db)
        self.city_id, self.weather_enabled, self.cache = city_id, weather, None
        self.state = None
        self.generation += 1
        self.next_weather = self.next_check = stamp
        self._record(stamp, action)
        self._refresh(stamp)

    def tick(self) -> None:
        with self.lock:
            stamp = self.store.clock.now().timestamp()
            if self.state is not None and stamp < self.state.at:
                self.next_weather = self.next_check = stamp
            generation, city = self.generation, self.city
            due = self.weather_enabled and stamp >= self.next_weather
            if due:
                self.next_weather = stamp + self.rules.weather_retry_minutes * 60
            self._refresh(stamp)
        if due:
            self._forecast(generation, city)
        with self.lock:
            stamp = self.store.clock.now().timestamp()
            if stamp >= self.next_check and self.bus.sensor_enabled(Sensor.WORLD_STATE):
                self.next_check = stamp + self.rules.moments.check_minutes * 60
                self._moments(datetime.fromtimestamp(stamp, inputs.timezone_for(self.city.timezone)))

    def _forecast(self, generation: int, city: inputs.City) -> None:
        with self.lock:
            if generation != self.generation or not self.weather_enabled:
                return
        try:
            forecast = self.fetch(city, self.rules)
        except (*INPUT_ERRORS, httpx.HTTPError) as error:
            with self.lock:
                if self.generation == generation:
                    self._record(self.store.clock.now().timestamp(), 'weather_unavailable', reason=type(error).__name__)
            return
        with self.lock:
            if generation != self.generation or not self.weather_enabled:
                return
            stamp = self.store.clock.now().timestamp()
            self.cache = inputs.CachedForecast(city=self.city_id, latitude=city.latitude, longitude=city.longitude,
                                               fetched_at=stamp, forecast=forecast)
            self.store.set(NAMESPACE, 'forecast', self.cache.model_dump())
            self.next_weather = stamp + self.rules.weather_cache_minutes * 60
            self._record(stamp, 'weather_cached', code=forecast.code, temperature_c=forecast.celsius, hours=len(forecast.hours))
            self._refresh(stamp)

    def _moments(self, now: datetime) -> None:
        from services.mind.moments import IslandNotice, MomentCandidate

        stamp = now.timestamp()
        policy, state, rules = self.policy, self.state, self.rules.moments
        if (policy is None or state is None or not policy.ready() or policy.etiquette is None
                or not self.bus.sensor_enabled(Sensor.ETIQUETTE)
                or policy.bond is None or not policy.bond.allows('moment', rules.bond_level)):
            self._record(stamp, 'world_silent', reason='Island, Etiquette or Bond permission unavailable')
            return
        keys = {kind: f'world.{kind}.{now.date().isoformat()}' for kind in NOTICE_KINDS}
        with self.store.connection() as db:
            available = {kind for kind, key in keys.items() if not daily_delivery(db, key)}
        eligible: dict[str, dict] = {}
        receipt = {'already_delivered': sorted(set(keys) - available), 'sky': state.sky_phase,
                   'weather_source': state.weather_source, 'event_kind': state.event_kind}
        if 'festival' in available and state.event_kind in ('festival', 'holiday', 'birthday'):
            eligible['festival'] = {'event': state.event_name}
        sunset = state.sun.sunset
        near_sunset = sunset is not None and 0 < sunset - stamp <= rules.sunset_lead_minutes * 60
        late = (sunset is not None and stamp >= sunset and state.sky_phase == 'night'
                and now.time() >= time.fromisoformat(rules.late_after))
        if (near_sunset and 'sunset' in available) or (late and 'late' in available):
            seconds = self.screen(now, rules)
            receipt['screen_seconds'] = seconds
            receipt['screen_threshold_hours'] = rules.screen_hours
            if seconds is not None and seconds >= rules.screen_hours * 3600:
                eligible['sunset' if near_sunset else 'late'] = {'hours': f'{seconds / 3600:.1f}'}
        if 'rain' in available and self.cache is not None and 0 <= stamp - self.cache.fetched_at < self.rules.weather_cache_minutes * 60:
            arrival = self.classes(now)
            if arrival is not None:
                departure = arrival - rules.travel_minutes * 60
                if 0 <= departure - stamp <= rules.rain_lead_minutes * 60:
                    probability = self.cache.forecast.rain_chance(departure, arrival)
                    receipt.update(departure_in_seconds=round(departure - stamp), rain_probability=probability,
                                   rain_threshold=rules.rain_probability, forecast_age_seconds=round(stamp - self.cache.fetched_at))
                    if probability > 0 and probability >= rules.rain_probability:
                        eligible['rain'] = {}
        receipt['eligible'] = [kind for kind in NOTICE_KINDS if kind in eligible]
        candidates = []
        for kind in NOTICE_KINDS:
            if kind in eligible:
                wording = Template(rules.templates[kind]).substitute(eligible[kind])
                candidates.append(MomentCandidate(Sensor.WORLD_STATE, IslandNotice(wording), rules.urgency, rules.bond_level,
                                                  (), keys[kind], f'World {kind} based on {receipt}.'))
        picked = policy.submit(*candidates) if candidates else None
        chosen = next((kind for kind, key in keys.items() if picked and picked.cooldown_key == key), None)
        self._record(stamp, 'world_moments', **receipt, chosen=chosen)

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (*INPUT_ERRORS, RuntimeError) as error:
                logger.debug('World update unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.rules.tick_seconds)


def prepare(policy: MomentPolicy | None) -> World | None:
    from core.state_store import StateStore
    from services.event_bus import event_bus
    from services.mind.cognition import cognition

    try:
        rules = inputs.load_rules()
        try:
            calendar = inputs.load_calendar()
        except INPUT_ERRORS as error:
            logger.warning('World calendar unavailable (%s)', type(error).__name__)
            calendar = []
        return World(policy.store if policy else StateStore(cognition.path), policy.bus if policy else event_bus,
                     rules, calendar, policy=policy)
    except INPUT_ERRORS as error:
        logger.warning('World state unavailable (%s)', type(error).__name__)
        return None
