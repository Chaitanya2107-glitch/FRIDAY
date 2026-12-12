"""SQLite membership, daily scores, recall receipts, and exact forgetting."""
from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import blake2b
from secrets import token_bytes

from core.alive_config import LandmarkSettings
from core.alive_events import EventName, Sensor
from services.mind.landmark_inputs import OWNER, PROJECT, SCHEDULE, allowed, safe, table, tags, weighted

FEATURE = Sensor.LANDMARKS.value
PREFIX = 'landmark.'


def schema(store) -> bytes:
    store.migrate("""
        CREATE TABLE IF NOT EXISTS landmark_secret (slot INTEGER PRIMARY KEY, key BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS landmark_scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, started REAL NOT NULL, ended REAL NOT NULL,
            at REAL NOT NULL, score REAL NOT NULL, inputs TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS landmark_score_day ON landmark_scores(day);
        CREATE TABLE IF NOT EXISTS landmarks (
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, tags TEXT NOT NULL, emotion_curve TEXT,
            outcome TEXT, entities TEXT NOT NULL, snapshots TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS landmark_sources (
            kind INTEGER NOT NULL, source INTEGER NOT NULL, episode INTEGER NOT NULL,
            PRIMARY KEY(kind,source)
        );
        CREATE INDEX IF NOT EXISTS landmark_sources_episode ON landmark_sources(episode);
        CREATE TABLE IF NOT EXISTS landmark_days (
            day TEXT PRIMARY KEY, score REAL NOT NULL, inputs TEXT NOT NULL, episodes INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS landmark_recalls (
            occurrence INTEGER NOT NULL, landmark INTEGER NOT NULL, at REAL NOT NULL, score REAL NOT NULL,
            inputs TEXT NOT NULL, action TEXT NOT NULL, PRIMARY KEY(occurrence,landmark)
        );
    """)
    with store.connection() as db:
        db.execute('INSERT OR IGNORE INTO landmark_secret VALUES(1,?)', (token_bytes(16),))
        return db.execute('SELECT key FROM landmark_secret WHERE slot=1').fetchone()[0]


def token(secret: bytes, value: str) -> int:
    return max(1, int.from_bytes(blake2b(value.encode(), key=secret, digest_size=8).digest(), 'big') >> 1)


def ident(key: str) -> int:
    value = key.removeprefix(PREFIX)
    if key.startswith(PREFIX) and value.isascii() and value.isdecimal() and len(value) <= 19:
        number = int(value)
        if 0 < number < 2**63:
            return number
    return 0


@dataclass(frozen=True)
class Landmark:
    id: int
    date: str
    title: str
    tags: tuple[str, ...]
    emotion_curve: tuple[float, float, float] | None
    outcome: str | None
    entities: tuple[str, ...]
    snapshots: tuple[str, ...]
    salience: float
    ended: float


def _decode(row) -> Landmark:
    return Landmark(row['id'], row['day'], row['title'], tuple(json.loads(row['tags'])),
                    tuple(json.loads(row['emotion_curve'])) if row['emotion_curve'] else None, row['outcome'],
                    tuple(json.loads(row['entities'])), tuple(json.loads(row['snapshots'])), row['score'], row['ended'])


def list_rows(db, *, limit=-1, before=float('inf')) -> list[Landmark]:
    if not table(db, 'landmarks'):
        return []
    return [_decode(row) for row in db.execute("""
        SELECT l.*,s.day,s.score,s.ended FROM landmarks l JOIN landmark_scores s USING(id)
        WHERE s.ended<=? ORDER BY s.ended DESC,id DESC LIMIT ?
    """, (before, limit))]


def allowed_now(db, item: Landmark, cfg: LandmarkSettings, on) -> bool:
    current_tags = set(item.tags)
    for fragment in (item.title, *item.snapshots, *item.entities, item.outcome):
        if fragment is not None:
            if not safe(fragment, cfg):
                return False
            current_tags.update(tags(fragment, cfg))
    if not allowed(current_tags, cfg):
        return False
    if not on(Sensor.TASK) and db.execute('SELECT 1 FROM landmark_sources WHERE episode=? AND kind IN (?,?)',
                                          (item.id, SCHEDULE, PROJECT)).fetchone():
        return False
    if table(db, 'owner_episodes'):
        withheld = db.execute("""
            SELECT 1 FROM landmark_sources m JOIN owner_episodes e ON m.source=e.id
            WHERE m.episode=? AND m.kind=? AND e.recall_withheld=1
        """, (item.id, OWNER)).fetchone()
        if withheld:
            return False
        from services.mind.dialogue import Dialogue

        hidden = Dialogue.hidden_sources(db)
        if any(r[0] in hidden for r in db.execute('SELECT source FROM landmark_sources WHERE episode=? AND kind=?',
                                                (item.id, OWNER))):
            return False
    return True


def get(db, id_: int) -> Landmark | None:
    if id_ < 1 or not table(db, 'landmarks'):
        return None
    row = db.execute('SELECT l.*,s.day,s.score,s.ended FROM landmarks l JOIN landmark_scores s USING(id) WHERE l.id=?',
                     (id_,)).fetchone()
    return _decode(row) if row else None


def record(db, episode, sources, day: str, at: float, threshold: float) -> int | None:
    id_ = db.execute('INSERT INTO landmark_scores(day,started,ended,at,score,inputs) VALUES(?,?,?,?,?,?)',
                     (day, sources[0].at, sources[-1].at, at, episode.salience, json.dumps(episode.inputs))).lastrowid
    db.executemany('INSERT INTO landmark_sources VALUES(?,?,?)', ((i.kind, i.key, id_) for i in sources))
    if episode.salience < threshold:
        return None
    db.execute('INSERT INTO landmarks VALUES(?,?,?,?,?,?,?)',
               (id_, episode.title, json.dumps(episode.tags), json.dumps(episode.curve) if episode.curve else None,
                episode.outcome, json.dumps(episode.entities), json.dumps(episode.snapshots)))
    return id_


def update_day(db, day: str, cfg: LandmarkSettings) -> None:
    rows = [json.loads(r[0]) for r in db.execute('SELECT inputs FROM landmark_scores WHERE day=?', (day,))]
    if not rows:
        db.execute('DELETE FROM landmark_days WHERE day=?', (day,))
        return
    signals = {name: max(r[name] for r in rows) for name in cfg.salience_weights}
    signals['time'] = min(1., sum(row['time'] for row in rows))
    signals['known_outcome'] = max(r['known_outcome'] for r in rows)
    score = max(weighted(signals, cfg.salience_weights), cfg.importance_floor if signals['important'] else 0.,
                cfg.outcome_floor if signals['known_outcome'] else 0.)
    db.execute('INSERT OR REPLACE INTO landmark_days VALUES(?,?,?,?)', (day, score, json.dumps(signals), len(rows)))


def _purge_delivery(db, id_: int | None) -> None:
    key = f'{PREFIX}{id_}' if id_ is not None else f'{PREFIX}%'
    op = '=' if id_ is not None else 'LIKE'
    proposals = set()
    if table(db, 'foundation_event_log'):
        proposals.update(row[0] for row in db.execute(f"""
            SELECT id FROM foundation_event_log WHERE topic=? AND json_extract(payload,'$.cooldown_key') {op} ?
        """, (EventName.MOMENT_PROPOSED, key)))
        if id_ is None:
            db.execute('DELETE FROM foundation_event_log WHERE topic=?', (EventName.LANDMARK_SAVED,))
        else:
            db.execute("DELETE FROM foundation_event_log WHERE topic=? AND json_extract(payload,'$.id')=?",
                       (EventName.LANDMARK_SAVED, id_))
    if table(db, 'moment_decisions'):
        proposals.update(r[0] for r in db.execute(f'SELECT proposal_id FROM moment_decisions WHERE cooldown_key {op} ?', (key,)))
        db.execute(f'DELETE FROM moment_decisions WHERE cooldown_key {op} ?', (key,))
    for proposal in proposals:
        if table(db, 'speech_decisions'):
            # Preserve the shared daily charge while removing the original digest and explanation.
            db.execute("UPDATE speech_decisions SET source=NULL,digest='',cause=NULL,context='' WHERE source=?",
                       (f'moment:{proposal}',))
        if table(db, 'etiquette_acceptance'):
            result = db.execute('SELECT slot,level,outcome FROM etiquette_deliveries WHERE proposal_id=?',
                                (proposal,)).fetchone()
            if result and result[2] in {'accepted', 'dismissed', 'ignored'}:
                slot, level, outcome = result
                db.execute('UPDATE etiquette_acceptance SET accepted=MAX(0,accepted-?),rejected=MAX(0,rejected-?) '
                           'WHERE slot=? AND level=?', (int(outcome == 'accepted'), int(outcome != 'accepted'), slot, level))
                db.execute('DELETE FROM etiquette_acceptance WHERE slot=? AND level=? AND accepted=0 AND rejected=0', (slot, level))
        for scope in ('etiquette_deliveries', 'etiquette_queue'):
            if table(db, scope):
                db.execute(f'DELETE FROM {scope} WHERE proposal_id=?', (proposal,))
        if table(db, 'foundation_event_log'):
            db.execute("""
                DELETE FROM foundation_event_log WHERE (topic=? AND id=?) OR
                (topic IN (?,?,?) AND json_extract(payload,'$.proposal_id')=?)
            """, (EventName.MOMENT_PROPOSED, proposal, EventName.MOMENT_SPOKEN,
                  EventName.MOMENT_PRESENTED, EventName.MOMENT_FEEDBACK, proposal))


def forget(db, id_: int, cfg: LandmarkSettings) -> bool:
    if not table(db, 'landmarks'):
        return False
    row = db.execute('SELECT s.day FROM landmarks l JOIN landmark_scores s USING(id) WHERE l.id=?', (id_,)).fetchone()
    if row is None:
        return False
    _purge_delivery(db, id_)
    if table(db, 'owner_episodes'):
        db.execute("DELETE FROM owner_episodes WHERE channel='landmark' AND id IN "
                   '(SELECT source FROM landmark_sources WHERE kind=? AND episode=?)', (OWNER, id_))
    db.execute('UPDATE landmark_sources SET episode=0 WHERE episode=?', (id_,))
    db.execute('DELETE FROM landmark_recalls WHERE landmark=?', (id_,))
    db.execute('DELETE FROM landmarks WHERE id=?', (id_,))
    db.execute('DELETE FROM landmark_scores WHERE id=?', (id_,))
    update_day(db, row[0], cfg)
    return True


def clear(db) -> None:
    """Erase landmark material while keeping opaque source fences."""
    if table(db, 'landmarks'):
        db.execute('PRAGMA secure_delete=ON')
        _purge_delivery(db, None)
        if table(db, 'owner_episodes'):
            db.execute("DELETE FROM owner_episodes WHERE channel='landmark'")
        db.execute('UPDATE landmark_sources SET episode=0')
        for name in ('landmark_recalls', 'landmarks', 'landmark_scores', 'landmark_days'):
            db.execute(f'DELETE FROM {name}')
