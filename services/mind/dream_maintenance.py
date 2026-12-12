"""Report only completed, local maintenance operations."""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

from core.alive_config import DreamSettings
from core.logger import logger

if TYPE_CHECKING:
    from services.memory.semantic import SemanticMemory
    from services.mind.consolidation import Consolidation

BACKUP_NAME = re.compile(r'(\d{4}-\d{2}-\d{2})-(?:cognition|memory)\.sqlite3')


@dataclass
class OvernightReport:
    day: str
    copies_expected: int = 0
    backups: int = 0
    duplicates_removed: int = 0
    threads_created: int = 0
    threads_pruned: int = 0
    orphans_removed: int = 0
    databases_vacuumed: int = 0
    bytes_reclaimed: int = 0
    logs_rotated: int = 0
    backups_pruned: int = 0
    due_today: int | None = None
    issues: tuple[str, ...] = ()

    @property
    def cleaned(self) -> int:
        return self.duplicates_removed + self.orphans_removed + self.threads_pruned

    def line(self, *, history=False) -> str:
        when = 'the next day' if history else 'today'
        due = '' if self.due_today is None else f' {self.due_today} due {when}.'
        return f'{self.backups}/{self.copies_expected} backups, {self.cleaned} cleaned.' + due


class Maintenance:
    def __init__(self, state: Path, memory: SemanticMemory, consolidation: Consolidation, settings: DreamSettings,
                 handlers: Callable[[], list] = lambda: logger.handlers):
        self.state = state.resolve()
        self.memory, self.consolidation, self.settings = memory, consolidation, settings
        self.handlers = handlers
        self.directory = self.state.parent / 'dream-backups'

    def _open(self, path: Path, mode: str):
        return closing(sqlite3.connect(path.as_uri() + f'?mode={mode}', uri=True,
                                       timeout=self.settings.sqlite_timeout_seconds))

    def _backup(self, path: Path, destination: Path) -> None:
        if self.directory.resolve() != self.directory:
            raise ValueError('Dream backup directory must be local to the state database.')
        self.directory.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.directory, suffix='.partial', delete=False) as part:
            staging = Path(part.name)
        try:
            def check_busy(status, _remaining, _total):
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise sqlite3.OperationalError('Backup source is busy.')

            with self._open(path, 'ro') as source, self._open(staging, 'rw') as target:
                source.backup(target, progress=check_busy)
                if path == self.state:
                    from services.mind.landmark_store import clear as clear_landmarks

                    with target:
                        clear_landmarks(target)
                if [row[0] for row in target.execute('PRAGMA quick_check')] != ['ok']:
                    raise sqlite3.DatabaseError('Backup did not pass SQLite quick_check.')
            os.replace(staging, destination)
        finally:
            staging.unlink(missing_ok=True)

    def _deduplicate(self) -> int:
        # Equal derived rows can share an ID survivor. Owner-told and original sources are retained.
        with self.memory._lock:
            return self.memory._change("""
                DELETE FROM memories WHERE source IN ('learned','episode') AND id NOT IN (
                    SELECT MIN(id) FROM memories WHERE source IN ('learned','episode')
                    GROUP BY source,text,created_at,happens_on,strength,last_used,followed_up,vector
                )
            """)

    def _vacuum(self, path: Path) -> int:
        with self._open(path, 'rw') as db:
            pages = db.execute('PRAGMA page_count').fetchone()[0]
            size = db.execute('PRAGMA page_size').fetchone()[0]
            db.execute('VACUUM')
            return max(0, pages - db.execute('PRAGMA page_count').fetchone()[0]) * size

    def _rotate(self, handler: RotatingFileHandler) -> int:
        handler.acquire()
        try:
            handler.flush()
            path = Path(handler.baseFilename)
            if handler.backupCount <= 0 or not path.is_file() or not path.stat().st_size:
                return 0
            handler.doRollover()
            return 1
        finally:
            handler.release()

    def _prune_backups(self, day: date, report: OvernightReport, issues: list[str]) -> None:
        if self.directory.resolve() != self.directory:
            raise ValueError('Dream backup directory moved.')
        cutoff = day - timedelta(days=self.settings.backup_keep_days)
        for path in self.directory.iterdir():
            match = BACKUP_NAME.fullmatch(path.name)
            if match is None or path.is_symlink() or not path.is_file():
                continue
            try:
                stamp = date.fromisoformat(match[1])
            except ValueError:
                continue
            if stamp <= cutoff:
                try:
                    path.unlink()
                except OSError:
                    if 'backup retention' not in issues:
                        issues.append('backup retention')
                else:
                    report.backups_pruned += 1

    def run(self, day: date, now: datetime, enabled: Callable[[], bool]) -> OvernightReport:
        report = OvernightReport(day.isoformat())
        issues = []
        backed_up = set()
        memory_path = Path(self.memory.db_path).resolve()
        databases = {'cognition': self.state}
        if memory_path != self.state and memory_path.is_file():
            databases['memory'] = memory_path
        report.copies_expected = len(databases)

        def step(name, work):
            if not enabled():
                if 'disabled' not in issues:
                    issues.append('disabled')
                return False
            try:
                work()
                return True
            except (OSError, ValueError, sqlite3.Error) as error:
                issues.append(name)
                logger.warning('Dream maintenance %s failed (%s)', name, type(error).__name__)
                return False

        for name, path in databases.items():
            destination = self.directory / f'{day.isoformat()}-{name}.sqlite3'
            if step(f'{name} backup', lambda: self._backup(path, destination)):
                backed_up.add(path)
                report.backups += 1
        if memory_path in backed_up:
            step('dedupe', lambda: setattr(report, 'duplicates_removed', self._deduplicate()))
        if self.state in backed_up:
            def compact():
                report.threads_created, report.orphans_removed, report.threads_pruned = self.consolidation.nightly(now, day=day)

            step('consolidation', compact)
        for name, path in databases.items():
            if path in backed_up:
                def vacuum():
                    report.bytes_reclaimed += self._vacuum(path)
                    report.databases_vacuumed += 1

                step(f'{name} vacuum', vacuum)
        for handler in self.handlers():
            if isinstance(handler, RotatingFileHandler):
                def rotate():
                    report.logs_rotated += self._rotate(handler)

                step('log rotation', rotate)
        if report.backups == report.copies_expected:
            step('backup retention', lambda: self._prune_backups(day, report, issues))
        report.issues = tuple(issues)
        return report
