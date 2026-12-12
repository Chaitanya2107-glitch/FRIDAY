"""Numeric receipts and a decaying Thompson sampler for optional task nudges."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from json import loads
from math import exp2
from secrets import token_bytes
from typing import get_args

from core.alive_config import PushArm, PushSettings
from core.alive_events import Activity, EventName, OwnerMood, PushRewarded, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus

ARMS: tuple[PushArm, ...] = get_args(PushArm)
SILENCE = ARMS.index('silence')
DAY_SECONDS = 86400
CONTEXT_VALUES = (
    ('night', 'morning', 'afternoon', 'evening'),
    ('unknown', *get_args(Activity)),
    ('unknown', 'content', 'bright', 'smug', 'restless', 'lonely', 'low_battery', 'grumpy', 'playful', *get_args(OwnerMood)),
    ('unknown', 'stuck', 'tired', 'bored'),
    ('unknown', 'none', 'soon', 'close', 'overdue'),
    (0, 1, 2, 3, 4),
)


@dataclass(frozen=True)
class PushContext:
    time: str
    activity: str = 'unknown'
    mood: str = 'unknown'
    owner: str = 'unknown'
    pressure: str = 'unknown'
    bond: int = 0

    def key(self) -> int:
        value = 0
        for item, choices in zip((self.time, self.activity, self.mood, self.owner, self.pressure, self.bond),
                                 CONTEXT_VALUES, strict=True):
            value = value * len(choices) + choices.index(item)
        return value

    @staticmethod
    def explain(key: int) -> str:
        parts = []
        for choices in reversed(CONTEXT_VALUES):
            key, index = divmod(key, len(choices))
            parts.append(choices[index])
        bond, pressure, owner, mood, activity, time = parts
        return f'{time}, {activity}, mood {mood}, owner {owner}, deadline pressure {pressure}, bond tier {bond}'


class Stage(IntEnum):
    PLANNED = 1
    VISIBLE = 2
    SILENT = 3
    SCORED = 4
    WITHHELD = 5
    CANCELLED = 6
    BUSY = 7
    UNOBSERVABLE = 8


WAITING = (Stage.PLANNED, Stage.VISIBLE, Stage.SILENT)
TASK, APP, FILE = 1, 2, 3
SHOWN, STARTED, ACKNOWLEDGED, DISMISSED = 0, 1, 2, 3


@dataclass(frozen=True)
class Selection:
    id: int
    arm: int


class PushLedger:
    def __init__(self, store: StateStore, bus: EventBus, config: PushSettings):
        self.store, self.bus, self.config = store, bus, config
        store.migrate("""
            CREATE TABLE IF NOT EXISTS push_trials (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, bucket INTEGER NOT NULL,
                arm INTEGER NOT NULL, target_kind INTEGER NOT NULL, target INTEGER NOT NULL, offer INTEGER,
                stage INTEGER NOT NULL, proposal INTEGER, speech INTEGER, mode INTEGER,
                opened REAL, anchor INTEGER, expires REAL NOT NULL, focus_match INTEGER,
                reward REAL, resolved REAL, evidence_id INTEGER
            );
            CREATE UNIQUE INDEX IF NOT EXISTS push_one_waiting ON push_trials((1)) WHERE stage IN (1,2,3);
            CREATE INDEX IF NOT EXISTS push_scored_by_context ON push_trials(bucket,arm) WHERE reward IS NOT NULL;
            CREATE TABLE IF NOT EXISTS push_draws (
                trial INTEGER NOT NULL, arm INTEGER NOT NULL, alpha REAL NOT NULL, beta REAL NOT NULL,
                sample REAL, available INTEGER NOT NULL, local_weight REAL NOT NULL,
                PRIMARY KEY(trial,arm)
            );
            CREATE TABLE IF NOT EXISTS push_posteriors (
                bucket INTEGER NOT NULL, arm INTEGER NOT NULL, positive REAL NOT NULL, negative REAL NOT NULL,
                samples REAL NOT NULL, at REAL NOT NULL, PRIMARY KEY(bucket,arm)
            );
            CREATE TABLE IF NOT EXISTS push_salt (slot INTEGER PRIMARY KEY, key BLOB NOT NULL);
        """)
        with store.connection() as db:
            db.execute('INSERT OR IGNORE INTO push_salt VALUES(1,?)', (token_bytes(16),))
            self.salt = db.execute('SELECT key FROM push_salt WHERE slot=1').fetchone()[0]

    def pending(self, db):
        return db.execute('SELECT * FROM push_trials WHERE stage IN (1,2,3)').fetchone()

    def _evidence(self, row, now):
        factor = exp2(-max(0., now - row['at']) / (self.config.decay_half_life_days * DAY_SECONDS))
        return row['positive'] * factor, row['negative'] * factor, row['samples'] * factor

    def draws(self, db, bucket, stamp, available):
        rows = db.execute('SELECT * FROM push_posteriors WHERE bucket IN (-1,?)', (bucket,))
        evidence = {(r['bucket'], r['arm']): self._evidence(r, stamp) for r in rows}
        local_count = sum(evidence.get((bucket, arm), (0., 0., 0.))[2] for arm in range(len(ARMS)))
        weight = min(1., local_count / self.config.context_min_samples)
        draws = []
        for arm in range(len(ARMS)):
            local = evidence.get((bucket, arm), (0., 0., 0.))
            glob = evidence.get((-1, arm), (0., 0., 0.))
            alpha = self.config.prior_alpha + local[0] + (1 - weight) * max(0., glob[0] - local[0])
            beta = self.config.prior_beta + local[1] + (1 - weight) * max(0., glob[1] - local[1])
            sample = self.store.random.betavariate(alpha, beta) if arm in available else None
            draws.append((arm, alpha, beta, sample, int(arm in available), weight))
        return draws

    def select(self, context: PushContext, available: set[int], target_kind: int, target: int, offer: int | None = None):
        stamp, bucket = self.store.clock.now().timestamp(), context.key()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.PUSH, db=db):
                return None
            blocked = Stage.BUSY if self.pending(db) else Stage.UNOBSERVABLE if not available else None
            if blocked is not None:
                db.execute('INSERT INTO push_trials(at,bucket,arm,target_kind,target,offer,stage,expires) VALUES(?,?,-1,?,?,?,?,?)',
                           (stamp, bucket, target_kind, target, offer, blocked, stamp))
                return None
            draws = self.draws(db, bucket, stamp, available)
            arm = max(available, key=lambda index: (draws[index][3], -index))
            silent = arm == SILENCE
            window = self.config.reward_minutes * 60 if silent else self.config.presentation_seconds
            anchor = db.execute('SELECT COALESCE(MAX(id),0) FROM foundation_event_log').fetchone()[0] if silent else None
            trial = db.execute(
                'INSERT INTO push_trials(at,bucket,arm,target_kind,target,offer,stage,opened,anchor,expires) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)', (stamp, bucket, arm, target_kind, target, offer,
                                              Stage.SILENT if silent else Stage.PLANNED,
                                              stamp if silent else None, anchor, stamp + window),
            ).lastrowid
            db.executemany('INSERT INTO push_draws VALUES(?,?,?,?,?,?,?)', ((trial, *draw) for draw in draws))
            return Selection(trial, arm)

    def _learn(self, db, row, reward, at, evidence_id):
        changed = db.execute('UPDATE push_trials SET stage=?,reward=?,resolved=?,evidence_id=? WHERE id=? AND stage IN (2,3)',
                             (Stage.SCORED, reward, at, evidence_id, row['id'])).rowcount
        if not changed:
            return None
        for bucket in (-1, row['bucket']):
            key = bucket, row['arm']
            prev = db.execute('SELECT * FROM push_posteriors WHERE bucket=? AND arm=?', key).fetchone()
            # A receipt processed after restart still contributes at its actual outcome time.
            now = max(at, prev['at']) if prev is not None else at
            positive, negative, count = self._evidence(prev, now) if prev else (0., 0., 0.)
            factor = exp2(-(now - at) / (self.config.decay_half_life_days * DAY_SECONDS))
            win = max(0., reward)
            loss = self.config.dismiss_weight if reward < 0 else 1 - reward
            db.execute('INSERT OR REPLACE INTO push_posteriors VALUES(?,?,?,?,?,?)',
                       (*key, positive + win * factor, negative + loss * factor, count + factor, now))
        return PushRewarded(row['id'], reward)

    def reconcile(self, visible=None, discarded=None):
        """Open only a confirmed presentation, then score its first terminal response exactly once."""
        now = self.store.clock.now()
        stamp = now.timestamp()
        event = None
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.pending(db)
            if row is None:
                return
            if not self.bus.sensor_enabled(Sensor.PUSH, db=db) or (
                    row['target_kind'] in (APP, FILE) and not self.bus.sensor_enabled(Sensor.ACTIVITY, db=db)):
                self._discard(db, row, Stage.CANCELLED, stamp, discarded)
                return
            if row['stage'] == Stage.PLANNED:
                row = self._presentation(db, row, now, visible, discarded)
                if row is None:
                    return
            outcome = self._feedback(db, row, stamp)
            if outcome is not None:
                event = self._learn(db, row, *outcome)
        if event is not None:
            self.bus.publish(EventName.PUSH_REWARDED, event, plugin_id='push')

    def _discard(self, db, row, stage, stamp, discarded):
        db.execute('UPDATE push_trials SET stage=?,resolved=? WHERE id=?', (stage, stamp, row['id']))
        if discarded is not None and row['offer'] is not None:
            discarded(db, row['offer'])

    def _presentation(self, db, row, now, visible, discarded):
        if row['proposal'] is not None:
            if row['mode'] == -1:
                shown = db.execute(
                    "SELECT id,at FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ? "
                    "AND json_extract(payload,'$.trial_id')=? AND json_extract(payload,'$.code')=0 ORDER BY id LIMIT 1",
                    (EventName.PUSH_FEEDBACK, row['at'], row['expires'], row['id']),
                ).fetchone()
            else:
                topic = EventName.MOMENT_PRESENTED if row['mode'] else EventName.MOMENT_SPOKEN
                shown = db.execute(
                    "SELECT id,at FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ? "
                    "AND json_extract(payload,'$.proposal_id')=? ORDER BY id LIMIT 1",
                    (topic, row['at'], row['expires'], row['proposal']),
                ).fetchone()
            if shown is not None:
                db.execute('UPDATE push_trials SET stage=?,opened=?,anchor=?,expires=? WHERE id=?',
                           (Stage.VISIBLE, shown['at'], shown['id'],
                            shown['at'] + self.config.reward_minutes * 60, row['id']))
                if visible is not None and row['offer'] is not None:
                    visible(db, row['offer'], row['proposal'], datetime.fromtimestamp(shown['at'], tz=now.tzinfo))
                return self.pending(db)
            failed = db.execute("SELECT 1 FROM speech_decisions WHERE id=? AND decision='failed'", (row['speech'],)).fetchone()
            if failed:
                self._discard(db, row, Stage.WITHHELD, now.timestamp(), discarded)
                return None
        if now.timestamp() >= row['expires']:
            self._discard(db, row, Stage.WITHHELD, now.timestamp(), discarded)
        return None

    def _feedback(self, db, row, now):
        events = db.execute(
            "SELECT id,topic,payload,at FROM foundation_event_log WHERE at BETWEEN ? AND ? AND id>? AND "
            "((topic=? AND json_extract(payload,'$.trial_id')=?) OR "
            "(topic=? AND json_extract(payload,'$.proposal_id')=?)) ORDER BY id",
            (row['opened'], min(now, row['expires']), row['anchor'], EventName.PUSH_FEEDBACK, row['id'],
             EventName.MOMENT_FEEDBACK, row['proposal']),
        )
        acknowledgement = None
        for event in events:
            data = loads(event['payload'])
            code = (data['code'] if event['topic'] == EventName.PUSH_FEEDBACK else
                    {'accepted': ACKNOWLEDGED, 'dismissed': DISMISSED, 'snoozed': DISMISSED}.get(data['outcome']))
            if code == STARTED:
                return 1., event['at'], event['id']
            if row['stage'] == Stage.SILENT:
                continue
            if code == DISMISSED:
                return -1., event['at'], event['id']
            if code == ACKNOWLEDGED:
                acknowledgement = event['id']
        if now >= row['expires']:
            return (self.config.acknowledgement_reward if acknowledgement is not None else 0.,
                    row['expires'], acknowledgement)
        return None


def available_tables(db) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='push_trials'").fetchone() is not None


def why(store: StateStore) -> str:
    with store.connection() as db:
        if not available_tables(db) or (row := db.execute('SELECT * FROM push_trials ORDER BY id DESC LIMIT 1').fetchone()) is None:
            return 'No push decisions recorded.'
        draws = db.execute('SELECT * FROM push_draws WHERE trial=? ORDER BY sample DESC,arm', (row['id'],)).fetchall()
    context = PushContext.explain(row['bucket'])
    if row['arm'] < 0:
        reason = ('an earlier nudge is still awaiting feedback' if row['stage'] == Stage.BUSY
                  else 'the target could not be observed with current permissions')
        return f'Skipped this request because {reason}. Context was {context}.'
    stage = Stage(row['stage']).name.lower()
    chosen = ARMS[row['arm']].replace('_', ' ')
    reward = f" Reward {row['reward']:+.2f}." if row['reward'] is not None else ''
    scores = ', '.join(f"{ARMS[d['arm']].replace('_', ' ')} {d['sample']:.3f}"
                       if d['available'] else f"{ARMS[d['arm']].replace('_', ' ')} unavailable" for d in draws)
    weight = draws[0]['local_weight']
    source = 'global' if not weight else 'local' if weight == 1 else f'local plus global ({weight:.0%} local weight)'
    return (f'Chose {chosen} for {context}. The nudge was {stage}.{reward}\n'
            f'Thompson samples, highest first, from {source} evidence. {scores}.')


def stats(store: StateStore, config: PushSettings) -> str:
    now = store.clock.now().timestamp()
    with store.connection() as db:
        if not available_tables(db):
            return 'No scored push trials yet.'
        rows = db.execute("""
            SELECT p.*,t.trials,t.average FROM push_posteriors p JOIN (
                SELECT bucket,arm,COUNT(*) AS trials,AVG(reward) AS average
                FROM push_trials WHERE reward IS NOT NULL GROUP BY bucket,arm
            ) t USING(bucket,arm)
            WHERE bucket>=0 ORDER BY bucket,arm
        """).fetchall()
    if not rows:
        return 'No scored push trials yet.'
    contexts = defaultdict(list)
    for row in rows:
        factor = exp2(-max(0., now - row['at']) / (config.decay_half_life_days * DAY_SECONDS))
        alpha, beta = config.prior_alpha + row['positive'] * factor, config.prior_beta + row['negative'] * factor
        contexts[row['bucket']].append((alpha / (alpha + beta), row))
    lines = []
    for bucket, styles in contexts.items():
        lines += [PushContext.explain(bucket), 'Style            Trials  Avg reward  Decayed estimate']
        lines.extend(f"{ARMS[row['arm']].replace('_', ' '):16} {row['trials']:>6}  {row['average']:>+10.2f}  {score:>16.1%}"
                     for score, row in sorted(styles, key=lambda item: (-item[0], item[1]['arm'])))
        lines.append('')
    return '\n'.join(lines).rstrip()
