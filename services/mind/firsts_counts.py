"""Read the first verified shared focus session and the accumulated totals."""
from dataclasses import dataclass

from core.state_store import StateStore


@dataclass(frozen=True)
class SharedFocus:
    sessions: int = 0
    focus_seconds: float = 0.
    longest_seconds: float = 0.
    first_completed_at: float | None = None


def shared_focus(store: StateStore) -> SharedFocus:
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='body_double_sessions'").fetchone():
            return SharedFocus()
        return SharedFocus(*db.execute('''
            SELECT COUNT(*), COALESCE(SUM(focus_seconds),0.), COALESCE(MAX(focus_seconds),0.),
                   MIN(CASE WHEN completed=1 THEN ended END)
            FROM body_double_sessions WHERE ended IS NOT NULL AND focus_seconds>0
        ''').fetchone())
