"""Local JSON state and transaction helpers shared by offline features."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from random import Random
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now()  # Local wall time matches the existing speaking budget.


class StateStore:
    def __init__(self, path: str | Path, *, clock: Clock | None = None, seed: int | None = None):
        self.path = Path(path).expanduser().resolve()
        self.clock = clock if clock is not None else SystemClock()
        self.random = Random(seed)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.migrate("""
            CREATE TABLE IF NOT EXISTS foundation_state (
                namespace TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, at REAL NOT NULL,
                PRIMARY KEY(namespace, key)
            );
        """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def migrate(self, schema: str) -> None:
        with self.connection() as db:
            db.executescript(schema)

    @staticmethod
    def _check(namespace: str, key: str) -> None:
        if not all(isinstance(part, str) and re.fullmatch(r'[a-z][a-z0-9_.-]{0,63}', part)
                   for part in (namespace, key)):
            raise ValueError('Use lowercase identifiers for state namespaces and keys.')

    def get(self, namespace: str, key: str, default=None, *, db=None):
        self._check(namespace, key)
        with self.connection() if db is None else nullcontext(db) as conn:
            row = conn.execute('SELECT value FROM foundation_state WHERE namespace=? AND key=?',
                               (namespace, key)).fetchone()
        return json.loads(row[0]) if row is not None else default

    def set(self, namespace: str, key: str, value, *, db=None) -> None:
        self._check(namespace, key)
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self.connection() if db is None else nullcontext(db) as conn:
            conn.execute('INSERT INTO foundation_state(namespace,key,value,at) VALUES(?,?,?,?) '
                         'ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value,at=excluded.at',
                         (namespace, key, encoded, self.clock.now().timestamp()))
