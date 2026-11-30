"""One immutable owner snapshot projected from fresh, opted-in signals."""
from dataclasses import dataclass
from datetime import datetime
from typing import get_args

from core.alive_config import OwnerSettings
from core.alive_events import Activity, EventName, Metric, OwnerMood
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.life_state import day_period


@dataclass(frozen=True)
class OwnerState:
    time_of_day: str
    mood_guess: OwnerMood | None = None
    stress: float | None = None
    load: float | None = None
    flow: float | None = None
    stuck: float | None = None
    bored: float | None = None
    receptive: float | None = None
    current_activity: Activity | None = None


class OwnerContext:
    def __init__(self, store: StateStore, bus: EventBus, config: OwnerSettings):
        self.store, self.bus, self.config = store, bus, config

    def snapshot(self, now: datetime | None = None, *, db=None) -> OwnerState:
        now = now if now is not None else self.store.clock.now()
        if db is None:
            with self.store.connection() as conn:
                conn.execute('BEGIN')
                return self.snapshot(now, db=conn)
        stamp = now.timestamp()

        def signal(topic: EventName, field: str, metric: Metric | None = None):
            data = self.bus.latest_signal(topic, db, since=stamp - self.config.signal_ttl_seconds,
                                          until=stamp, metric=metric)
            return data[field] if data is not None else None

        return OwnerState(day_period(now),
                          mood_guess=signal(EventName.OWNER_MOOD_CHANGED, 'mood'),
                          current_activity=signal(EventName.APP_SWITCHED, 'category'),
                          **{metric: signal(EventName.OWNER_SIGNAL, 'value', metric) for metric in get_args(Metric)})
