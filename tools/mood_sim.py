"""Run an offline Inner Weather day and a six-hour restart against a temporary database."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.inner_weather import DayInputs, InnerWeather, load_settings


class SimClock:
    def __init__(self, start):
        self.value = start

    def now(self):
        return self.value


def main():
    start = datetime(2026, 11, 18, 8, tzinfo=UTC)
    clock = SimClock(start)
    data = {'interactions': 0, 'accepted': 0, 'ignored': 0, 'completed': 0, 'overdue': 0,
            'first_activity_delta_minutes': 75, 'weather': .5}
    schedule = {
        (8, 0): (None, 'Later first activity', {}),
        (9, 0): ('praise', 'Morning conversation', {'interactions': 4}),
        (10, 30): ('task_finished', 'A task is finished', {'completed': 1, 'accepted': 1}),
        (12, 0): ('task_finished', 'Tasks finished, suggestions used', {'completed': 4, 'accepted': 3}),
        (14, 30): ('exam_close', 'Deadline passed', {'overdue': 2}),
        (16, 0): (None, 'Quiet afternoon', {'ignored': 2}),
        (18, 0): ('long_absence', 'Conversation resumes', {'interactions': 8}),
        (20, 30): ('praise', 'Evening praise', {'interactions': 10}),
        (22, 0): ('late_night', 'Winding down', {}),
    }
    last_contact = clock.now()
    settings = load_settings()

    def inputs(_db, now):
        quiet = max(0., (now - last_contact).total_seconds() - settings.quiet_after_seconds)
        return DayInputs(**data, quiet_seconds=quiet)

    def show(mood, note=''):
        print(f'{clock.now():%H:%M}  {mood.label:12}  {mood.valence:+.2f}  {mood.arousal:+.2f}'
              f'  {mood.social_energy:+.2f}   {"#" * round(mood.intensity * 20):20}  {note}')

    with TemporaryDirectory(prefix='friday-mood-') as directory:
        store = StateStore(Path(directory) / 'cognition.sqlite3', clock=clock)
        bus = EventBus(clock=clock)
        model = InnerWeather(store, bus, settings, inputs=inputs)
        print('Time   Label         Val    Aro    Soc    Intensity             Event')
        for minutes in range(14 * 60 + 1):
            clock.value = start + timedelta(minutes=minutes)
            key = clock.now().hour, clock.now().minute
            event, note, update = schedule.get(key, (None, '', {}))
            if 'interactions' in update:
                last_contact = clock.now()
            data.update(update)
            mood = model.record(event) if event else model.tick()
            if note or minutes % 60 == 0:
                show(mood, note)
        clock.value += timedelta(hours=6)
        restarted = InnerWeather(store, bus, settings)
        show(restarted.tick(), 'Restart after six hours off')
        bus.close()


if __name__ == '__main__':
    main()
