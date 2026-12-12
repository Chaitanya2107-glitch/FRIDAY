"""Project existing opted-in local sources into numeric day inputs."""
from datetime import datetime, timedelta
from statistics import median

from core.alive_events import EventName, Sensor
from core.logger import logger
from services.automation.system_control import AutomationError
from services.mind.inner_weather import DayInputs, bounded


class DaySignals:
    def __init__(self, bus, settings, world=None):
        self.bus, self.settings = bus, settings
        self.world = world
        self.weather = None

    def note_weather(self, code: int, now: datetime):
        if type(code) is int and self.bus.sensor_enabled(Sensor.MOOD_WEATHER):
            self.weather = (now.timestamp(), self.settings.weather_scores.get(code, 0.))

    def read(self, db, now: datetime) -> DayInputs:
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        stamp, start = now.timestamp(), day.timestamp()
        values = {}
        messages = self.bus.sensor_enabled(Sensor.OWNER_MESSAGE, db=db)
        activity = self.bus.sensor_enabled(Sensor.ACTIVITY, db=db)
        if messages:
            values['interactions'], last = db.execute(
                "SELECT COUNT(*), MAX(at) FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ?",
                (EventName.OWNER_MESSAGE, start, stamp),
            ).fetchone()
            if last is not None:
                values['quiet_seconds'] = max(0., stamp - last - self.settings.quiet_after_seconds)
        if activity or messages:
            topics = [topic for enabled, topic in ((messages, EventName.OWNER_MESSAGE),
                                                   (activity, EventName.APP_SWITCHED)) if enabled]
            previous = []
            # Calendar boundaries come from the same clock as the model, including across DST.
            for offset in range(self.settings.activity_history_days + 1):
                lower, upper = day - timedelta(days=offset), day + timedelta(days=1 - offset)
                first = db.execute(
                    f"SELECT MIN(at) FROM foundation_event_log WHERE topic IN ({','.join('?' for _ in topics)}) "
                    "AND at>=? AND at<? AND at<=? AND (topic!=? OR json_extract(payload,'$.category') IS NOT NULL)",
                    (*topics, lower.timestamp(), upper.timestamp(), stamp, EventName.APP_SWITCHED),
                ).fetchone()[0]
                if first is not None:
                    observed = datetime.fromtimestamp(first, now.tzinfo)
                    minutes = observed.hour * 60 + observed.minute
                    if offset:
                        previous.append(minutes)
                    else:
                        today = minutes
                elif offset == 0:
                    today = None
            if today is not None and len(previous) >= self.settings.minimum_activity_days:
                values['first_activity_delta_minutes'] = max(0., today - median(previous))
        if self.bus.sensor_enabled(Sensor.TASK, db=db):
            values['completed'] = db.execute(
                "SELECT COALESCE(SUM(json_extract(payload,'$.count')),0) FROM foundation_event_log "
                "WHERE topic=? AND at BETWEEN ? AND ?", (EventName.TASK_COMPLETED, start, stamp),
            ).fetchone()[0]
            met, overdue = deadline_counts(day, now)
            values['completed'] += met
            values['overdue'] = overdue
        if self.bus.sensor_enabled(Sensor.MOOD_FEEDBACK, db=db):
            responses = dict(db.execute(
                "SELECT json_extract(payload,'$.accepted'),COUNT(*) FROM foundation_event_log "
                "WHERE topic=? AND at BETWEEN ? AND ? GROUP BY json_extract(payload,'$.accepted')",
                (EventName.SUGGESTION_FEEDBACK, start, stamp),
            ))
            counts = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='life_reactions' AND type='table'").fetchone():
                counts = dict(db.execute(
                    "SELECT reaction,COUNT(*) FROM life_reactions WHERE at BETWEEN ? AND ? GROUP BY reaction",
                    (start, stamp),
                ))
            values.update(accepted=responses.get(1, 0) + counts.get('acted_on', 0),
                          ignored=responses.get(0, 0) + counts.get('ignored', 0))
        if self.bus.sensor_enabled(Sensor.MOOD_WEATHER, db=db):
            code, dark = self.world(now) if self.world is not None else (None, 0.)
            weather = self.weather
            if code is not None:
                values['weather'] = bounded(self.settings.weather_scores.get(code, 0.) + dark)
            elif weather and 0 <= stamp - weather[0] <= self.settings.weather_ttl_seconds:
                values['weather'] = bounded(weather[1] + dark)
            elif dark:
                values['weather'] = dark
        return DayInputs(**values)


def deadline_counts(day: datetime, now: datetime) -> tuple[int, int]:
    from services.proactive import deadlines

    completed = overdue = 0
    # College and assistant deadline commands share this store.
    try:
        for item in deadlines.load(include_done=True):
            due = datetime.fromisoformat(item['due']).replace(tzinfo=now.tzinfo)
            if day <= due <= now:
                if item.get('done') is True:
                    completed += 1
                else:
                    overdue += 1
    except (AutomationError, OSError, KeyError, ValueError, TypeError) as error:
        logger.debug('Inner Weather deadline totals unavailable (%s)', type(error).__name__)
    return completed, overdue
