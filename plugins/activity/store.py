"""Local activity sessions and the separately opted-in detail timeline."""
from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
import sqlite3
import threading

from services import settings_store

from .policy import CATEGORIES

TIMELINE_FIELDS = ('process', 'app', 'title', 'file', 'media_title', 'media_artist', 'idle', 'screen', 'category')
TIMELINE_COLUMNS = ','.join(TIMELINE_FIELDS)


def bounds(period: str, now: datetime) -> tuple[float, float]:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'today':
        start, end = today, now
    elif period == 'yesterday':
        start, end = today - timedelta(days=1), today
    elif period == 'this week':
        start, end = today - timedelta(days=today.weekday()), now
    elif period == 'last 7 days':
        start, end = now - timedelta(days=7), now
    else:
        raise ValueError('Use today, yesterday, this week or last 7 days.')
    return start.timestamp(), end.timestamp()


class Store:
    def __init__(self, path: Path):
        if path.resolve().is_relative_to(Path(settings_store.__file__).resolve().parents[1]):
            raise ValueError('Activity data must be stored outside the repository.')
        self.path, self.lock = path, threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.execute('PRAGMA journal_mode=DELETE')
        self.db.execute('CREATE TABLE IF NOT EXISTS sessions (start REAL NOT NULL, end REAL NOT NULL, '
                        'process TEXT, app_name TEXT, category TEXT NOT NULL, '
                        'CHECK(end >= start), CHECK(category != \'private\' OR (process IS NULL AND app_name IS NULL)))')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(sessions)')}
        if columns != {'start', 'end', 'process', 'app_name', 'category'}:
            self.db.close()
            raise ValueError('Unexpected activity database schema; original data was preserved.')
        self.db.execute('CREATE INDEX IF NOT EXISTS sessions_end ON sessions(end)')
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS timeline_segments (
                start REAL NOT NULL, end REAL NOT NULL CHECK(end > start),
                process TEXT NOT NULL, app TEXT NOT NULL, title TEXT NOT NULL, file TEXT NOT NULL,
                media_title TEXT NOT NULL, media_artist TEXT NOT NULL, idle INTEGER NOT NULL CHECK(idle IN (0,1)),
                screen TEXT NOT NULL, category TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS timeline_end ON timeline_segments(end);
        """)
        self.db.commit()

    def save(self, session: dict, rowid: int | None = None) -> int | None:
        if session['end'] - session['start'] < 3:
            return rowid
        if session['category'] not in CATEGORIES | {'private'}:
            raise ValueError('Unknown activity category')
        fields = ('start', 'end', 'process', 'app_name', 'category')
        values = tuple(session[name] for name in fields)
        with self.lock, self.db:
            if rowid is None:
                return self.db.execute('INSERT INTO sessions(start,end,process,app_name,category) VALUES (?,?,?,?,?)', values).lastrowid
            self.db.execute('UPDATE sessions SET start=?,end=?,process=?,app_name=?,category=? WHERE rowid=?', (*values, rowid))
            return rowid

    def trim_since(self, cutoff: float):
        with self.lock, self.db:
            self.db.execute('DELETE FROM sessions WHERE start >= ?', (cutoff,))
            self.db.execute('UPDATE sessions SET end=? WHERE end > ?', (cutoff, cutoff))
            self.db.execute('DELETE FROM sessions WHERE end-start < 3')

    def purge(self, cutoff: float):
        with self.lock, self.db:
            self.db.execute('DELETE FROM sessions WHERE end <= ?', (cutoff,))
            self.db.execute('UPDATE sessions SET start=? WHERE start < ?', (cutoff, cutoff))
            self.db.execute('DELETE FROM sessions WHERE end-start < 3')

    def rows(self, start: float, end: float) -> list[dict]:
        with self.lock:
            return [dict(row, start=max(row['start'], start), end=min(row['end'], end))
                    for row in self.db.execute('SELECT start,end,process,app_name,category FROM sessions '
                                              'WHERE end > ? AND start < ? ORDER BY start', (start, end))]

    def save_timeline(self, start: float, end: float, values: tuple, rowid: int | None) -> int:
        with self.lock, self.db:
            if rowid is None:
                return self.db.execute(
                    f'INSERT INTO timeline_segments(start,end,{TIMELINE_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (start, end, *values)).lastrowid
            self.db.execute('UPDATE timeline_segments SET end=? WHERE rowid=?', (end, rowid))
            return rowid

    def timeline_rows(self, start: float, end: float, *, limit: int = -1) -> list[dict]:
        with self.lock:
            return [dict(row, start=max(row['start'], start), end=min(row['end'], end), idle=bool(row['idle']))
                    for row in self.db.execute('SELECT * FROM timeline_segments '
                                               'WHERE end > ? AND start < ? ORDER BY start LIMIT ?', (start, end, limit))]

    def compact_timeline(self, cutoff: float, active_id: int | None = None) -> tuple[int, int, int]:
        """Expire data and consolidate identical neighbors without moving the live row."""
        with self.lock, self.db:
            expired = self.db.execute('DELETE FROM timeline_segments WHERE end <= ?', (cutoff,)).rowcount
            clipped = self.db.execute('UPDATE timeline_segments SET start=? WHERE start < ?', (cutoff, cutoff)).rowcount
            rows = self.db.execute(f'SELECT rowid,start,end,{TIMELINE_COLUMNS} FROM timeline_segments ORDER BY start').fetchall()
            previous_id, previous_end, previous_values = None, None, None
            merged = 0
            for rowid, start, end, *values in rows:
                if (previous_id is not None and rowid != active_id and previous_id != active_id
                        and start == previous_end and values == previous_values):
                    self.db.execute('UPDATE timeline_segments SET end=? WHERE rowid=?', (end, previous_id))
                    self.db.execute('DELETE FROM timeline_segments WHERE rowid=?', (rowid,))
                    merged += 1
                else:
                    previous_id, previous_values = rowid, values
                previous_end = end
            return expired, clipped, merged

    def trim_timeline_since(self, cutoff: float):
        with self.lock, self.db:
            self.db.execute('DELETE FROM timeline_segments WHERE start >= ?', (cutoff,))
            self.db.execute('UPDATE timeline_segments SET end=? WHERE end > ?', (cutoff, cutoff))

    def wipe_range(self, start: float, end: float) -> int:
        """Remove only [start, end), preserving the parts of intervals outside it."""
        if not isfinite(start) or not isfinite(end) or start >= end:
            raise ValueError('Give a finite activity range with an end after the start.')
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            count = 0
            for table, fields in (('timeline_segments', TIMELINE_COLUMNS), ('sessions', 'process,app_name,category')):
                # Duplicate a straddling row's right side before shortening its original.
                self.db.execute(f'INSERT INTO {table}(start,end,{fields}) SELECT ?,end,{fields} FROM {table} '
                                'WHERE start < ? AND end > ?', (end, start, end))
                count += self.db.execute(f'DELETE FROM {table} WHERE start >= ? AND end <= ?', (start, end)).rowcount
                count += self.db.execute(f'UPDATE {table} SET start=? WHERE start >= ? AND start < ?',
                                         (end, start, end)).rowcount
                count += self.db.execute(f'UPDATE {table} SET end=? WHERE start < ? AND end > ?',
                                         (start, start, start)).rowcount
            return count

    def delete_all(self):
        with self.lock:
            with self.db:
                self.db.execute('DELETE FROM sessions')
                deleted = self.db.execute('DELETE FROM timeline_segments').rowcount
            self.db.execute('VACUUM')
            return deleted

    def close(self):
        with self.lock:
            self.db.close()
