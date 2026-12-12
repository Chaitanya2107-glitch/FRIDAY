"""Read-only projections of local Moments receipts for the CLI and Island."""

import json
from datetime import datetime

from core.state_store import StateStore
from services.mind.cognition import cognition

MAX_DECISIONS = 100
DEFAULT_DECISIONS = 10


def parse_limit(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > len(str(MAX_DECISIONS)):
        raise ValueError(f'Enter a decision count from 1 to {MAX_DECISIONS}.')
    limit = int(value)
    if not 1 <= limit <= MAX_DECISIONS:
        raise ValueError(f'Enter a decision count from 1 to {MAX_DECISIONS}.')
    return limit


def recent(limit: int, store: StateStore | None = None) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= MAX_DECISIONS:
        raise ValueError(f'Enter a decision count from 1 to {MAX_DECISIONS}.')
    if store is None:
        if not cognition.path.is_file():
            return []
        store = StateStore(cognition.path)
    with store.connection() as db:
        tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND "
                            "name IN ('moment_decisions','foundation_event_log','speech_decisions')").fetchone()[0]
        if tables != 3:
            return []
        rows = db.execute("""
            SELECT d.proposal_id, d.batch_id, d.at, d.score, d.result, d.receipt,
                   e.payload, s.decision AS delivery
            FROM moment_decisions d JOIN foundation_event_log e ON e.id=d.proposal_id
            LEFT JOIN speech_decisions s ON s.id=d.speech_id
            ORDER BY d.proposal_id DESC LIMIT ?
        """, (limit,)).fetchall()
    decisions = []
    for row in rows:
        proposal, receipt = json.loads(row['payload']), json.loads(row['receipt'])
        inputs = {key: proposal[key] for key in ('feature', 'urgency', 'intimacy_level', 'mood_tags', 'output_kind')}
        inputs.update({key: receipt[key] for key in ('context', 'preferences', 'budget', 'bond', 'etiquette') if key in receipt})
        decisions.append(dict(id=row['proposal_id'], batch=row['batch_id'], at=row['at'], score=row['score'],
                              inputs=inputs, filters=receipt['filters'], action=row['result'],
                              delivery=row['delivery'], explanation=receipt['explanation']))
    return decisions


def render(decisions: list[dict]) -> str:
    if not decisions:
        return 'No moment decisions recorded.'
    blocks = []
    for row in decisions:
        at = datetime.fromtimestamp(row['at']).isoformat(sep=' ', timespec='seconds')
        action = row['action']
        if row['delivery']:
            action += f" / {row['delivery']}"
        filters = json.dumps(row['filters'], ensure_ascii=False)
        inputs = json.dumps(row['inputs'], ensure_ascii=False)
        blocks.append(f"#{row['id']}  {at}  {row['inputs']['feature']}  {action}  (score {row['score']:.2f})\n"
                      f"{row['explanation']}\nInputs {inputs}\nFilters {filters}")
    return '\n\n'.join(blocks)
