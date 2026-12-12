"""Atomic wager, outcome, streak, and score records in the existing local state DB."""
from __future__ import annotations

import json
from datetime import datetime

from core.alive_events import Sensor
from services.mind.wager_inputs import Line, Stake


class Ledger:
    def __init__(self, store, bus):
        self.store, self.bus = store, bus
        store.migrate("""
            CREATE TABLE IF NOT EXISTS wagers (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, day TEXT NOT NULL,
                kind TEXT NOT NULL, target TEXT NOT NULL, until_at REAL NOT NULL,
                probability REAL NOT NULL, basis TEXT NOT NULL, samples INTEGER NOT NULL,
                stake TEXT NOT NULL, revision TEXT NOT NULL, expires REAL NOT NULL,
                state TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, accepted REAL, decided REAL, file_before TEXT,
                focus_seconds INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS wager_one_open ON wagers((1)) WHERE state IN ('offered','active');
            CREATE INDEX IF NOT EXISTS wager_days ON wagers(day,sent);
            CREATE TABLE IF NOT EXISTS wager_outcomes (
                wager_id INTEGER PRIMARY KEY, at REAL NOT NULL,
                winner TEXT NOT NULL CHECK(winner IN ('me','friday','void')),
                reason TEXT NOT NULL, proof_seconds REAL NOT NULL, collected REAL,
                announced INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS wager_scoreboard (
                side TEXT PRIMARY KEY, wins INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO wager_scoreboard VALUES('me',0),('friday',0);
            CREATE TABLE IF NOT EXISTS wager_streaks (
                id INTEGER PRIMARY KEY CHECK(id=1), side TEXT, length INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO wager_streaks VALUES(1,NULL,0);
            CREATE TABLE IF NOT EXISTS wager_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, evidence TEXT NOT NULL
            );
        """)

    @staticmethod
    def key(ident: int) -> str:
        return f'wagers.offer.{ident}'

    @staticmethod
    def _receipt(db, stamp, action, evidence):
        db.execute('INSERT INTO wager_decisions(at,action,evidence) VALUES(?,?,?)',
                   (stamp, action, json.dumps(evidence, allow_nan=False)))

    def note(self, now, action: str, **evidence):
        stamp = now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.WAGERS, db=db):
                return
            self._receipt(db, stamp, action, evidence)
        self.bus.publish('wagers.decision', {'at': stamp, 'action': action, **evidence}, plugin_id='wagers')

    def open(self):
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM wagers WHERE state IN ('offered','active')").fetchone()
            return dict(row) if row else None

    def used(self, kind, target) -> bool:
        with self.store.connection() as db:
            return db.execute("SELECT 1 FROM wagers WHERE kind=? AND target=? "
                              "AND state IN ('active','settled','declined') LIMIT 1", (kind, target)).fetchone() is not None

    def _eligibility(self, db, now, rules):
        stamp = now.timestamp()
        today = now.date().isoformat()
        offers = db.execute('SELECT COUNT(*) FROM wagers WHERE day=? AND sent=1', (today,)).fetchone()[0]
        latest = db.execute("SELECT MAX(CASE WHEN state='declined' THEN decided ELSE at END) FROM wagers").fetchone()[0]
        accepted = db.execute('SELECT COALESCE(MAX(accepted),0) FROM wagers').fetchone()[0]
        declines = db.execute("SELECT COUNT(*) FROM wagers WHERE state='declined' AND decided>?", (accepted,)).fetchone()[0]
        extra = min(rules.decline_cap_minutes, declines * rules.decline_step_minutes)
        next_at = (latest if latest is not None else stamp - rules.offer_gap_minutes * 60) + (rules.offer_gap_minutes + extra) * 60
        if db.execute("SELECT 1 FROM wagers WHERE state IN ('offered','active')").fetchone():
            return 'an offer or bet is open', offers, declines, next_at
        if offers >= rules.daily_limit:
            return 'daily offer limit', offers, declines, next_at
        if stamp < next_at:
            return 'learned offer cooldown', offers, declines, next_at
        return '', offers, declines, next_at

    def eligibility(self, now, rules):
        with self.store.connection() as db:
            return self._eligibility(db, now, rules)

    def reserve(self, now: datetime, line: Line, stake: Stake, rules) -> int | None:
        stamp = now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.WAGERS, db=db) or self._eligibility(db, now, rules)[0]:
                return None
            ident = db.execute("""
                INSERT INTO wagers(at,day,kind,target,until_at,probability,basis,samples,stake,revision,expires,focus_seconds,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'offered')
            """, (stamp, now.date().isoformat(), line.kind, line.target, line.until, line.probability, line.basis,
                  line.samples, stake.id, stake.revision(), min(line.until, stamp + rules.offer_seconds), rules.focus_seconds)).lastrowid
            self._receipt(db, stamp, 'proposed', {'bet': ident, 'kind': line.kind, 'until': line.until,
                          'probability': line.probability, 'basis': line.basis, 'comparisons': line.samples, 'stake': stake.id})
            return ident

    def after_offer(self, ident: int, admitted: bool) -> None:
        with self.store.connection() as db:
            if admitted:
                db.execute('UPDATE wagers SET sent=1 WHERE id=?', (ident,))
            else:
                db.execute("UPDATE wagers SET state='withheld' WHERE id=? AND state='offered'", (ident,))

    def expire(self, now) -> None:
        stamp = now.timestamp()
        with self.store.connection() as db:
            for ident, in db.execute("SELECT id FROM wagers WHERE state='offered' AND expires<=?", (stamp,)).fetchall():
                if db.execute("UPDATE wagers SET state='expired',decided=? WHERE id=? AND state='offered'",
                              (stamp, ident)).rowcount:
                    self._receipt(db, stamp, 'expired', {'bet': ident})

    @staticmethod
    def _has_etiquette(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='etiquette_deliveries'").fetchone()

    def proposal_offer(self, proposal: int) -> int | None:
        with self.store.connection() as db:
            row = db.execute("SELECT w.id FROM wagers w JOIN moment_decisions m "
                             "ON m.cooldown_key='wagers.offer.'||w.id WHERE m.proposal_id=?", (proposal,)).fetchone()
            return row[0] if row else None

    @staticmethod
    def _shown(db, ident: int, *, latest_at=None):
        base = """SELECT e.proposal_id,e.deadline,e.outcome,m.cooldown_key FROM etiquette_deliveries e
                  JOIN moment_decisions m USING(proposal_id) WHERE e.shown=1"""
        key = Ledger.key(ident)
        if latest_at is not None:
            row = db.execute(base + ' ORDER BY e.at DESC,e.proposal_id DESC LIMIT 1').fetchone()
            return row[0] if (row and row['cooldown_key'] == key and row['deadline'] > latest_at
                              and row['outcome'] is None) else None
        row = db.execute(base + ' AND m.cooldown_key=? LIMIT 1', (key,)).fetchone()
        return row[0] if row else None

    def shown(self, ident: int, *, latest=False) -> int | None:
        with self.store.connection() as db:
            stamp = self.store.clock.now().timestamp() if latest else None
            return self._shown(db, ident, latest_at=stamp) if self._has_etiquette(db) else None

    def reply(self, ident: int, now, accept: bool, *, proposal=None, latest=False, file_before=None) -> bool:
        stamp = now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.WAGERS, db=db) or not self._has_etiquette(db):
                return False
            if accept and not all(self.bus.sensor_enabled(sensor, db=db) for sensor in (Sensor.BOND, Sensor.ETIQUETTE)):
                return False
            shown = self._shown(db, ident, latest_at=stamp if latest else None)
            if shown is None or (proposal is not None and shown != proposal):
                return False
            state = 'active' if accept else 'declined'
            changed = db.execute("UPDATE wagers SET state=?,accepted=?,decided=?,sent=1,file_before=? "
                                 "WHERE id=? AND state='offered' AND at<=? AND expires>? AND until_at>?",
                                 (state, stamp if accept else None, stamp, json.dumps(file_before) if file_before else None,
                                  ident, stamp, stamp, stamp)).rowcount
            if changed:
                self._receipt(db, stamp, state, {'bet': ident, 'proposal': shown})
            return bool(changed)

    def _finish(self, db, ident, stamp, winner, reason, seconds) -> bool:
        if not db.execute("UPDATE wagers SET state='settled',decided=? WHERE id=? AND state='active'",
                          (stamp, ident)).rowcount:
            return False
        db.execute('INSERT INTO wager_outcomes(wager_id,at,winner,reason,proof_seconds) VALUES(?,?,?,?,?)',
                   (ident, stamp, winner, reason, seconds))
        if winner != 'void':
            db.execute('UPDATE wager_scoreboard SET wins=wins+1 WHERE side=?', (winner,))
            db.execute('UPDATE wager_streaks SET length=CASE WHEN side=? THEN length+1 ELSE 1 END,side=? WHERE id=1',
                       (winner, winner))
        self._receipt(db, stamp, 'settled', {'bet': ident, 'winner': winner, 'reason': reason, 'seconds': seconds})
        return True

    def finish(self, ident: int, now, winner: str, reason: str, seconds: float = 0.) -> bool:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.WAGERS, db=db):
                return False
            return self._finish(db, ident, now.timestamp(), winner, reason, seconds)

    def stop(self, now) -> None:
        stamp = now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.store.set('sensors', Sensor.WAGERS, False, db=db)
            db.execute("UPDATE wagers SET state='expired',decided=? WHERE state='offered'", (stamp,))
            if active := db.execute("SELECT id FROM wagers WHERE state='active'").fetchone():
                self._finish(db, active[0], stamp, 'void', 'wagers switched off', 0.)
            db.execute('UPDATE wager_outcomes SET announced=1 WHERE announced=0')
            self._receipt(db, stamp, 'disabled', {})

    def result_notice(self, now, hours: int):
        stamp = now.timestamp()
        with self.store.connection() as db:
            row = db.execute("SELECT wager_id,winner FROM wager_outcomes WHERE announced=0 AND winner!='void' AND at>=? "
                             "AND next_attempt<=? ORDER BY at DESC LIMIT 1", (stamp - hours * 3600, stamp)).fetchone()
            return dict(row) if row else None

    def claim_reaction(self, ident, now, retry_seconds):
        stamp = now.timestamp()
        with self.store.connection() as db:
            return db.execute('UPDATE wager_outcomes SET next_attempt=? '
                              'WHERE wager_id=? AND announced=0 AND next_attempt<=?',
                              (stamp + retry_seconds, ident, stamp)).rowcount == 1

    def announced(self, ident):
        with self.store.connection() as db:
            db.execute('UPDATE wager_outcomes SET announced=1 WHERE wager_id=?', (ident,))

    def collect(self, ident, now, catalog) -> str | None:
        stamp = now.timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.WAGERS, db=db):
                return None
            row = db.execute("SELECT b.stake,b.revision FROM wagers b JOIN wager_outcomes o ON o.wager_id=b.id "
                             "WHERE b.id=? AND o.winner!='void' AND o.collected IS NULL", (ident,)).fetchone()
            if row is None:
                return None
            stake = catalog.get(row['stake'])
            db.execute('UPDATE wager_outcomes SET collected=? WHERE wager_id=?', (stamp, ident))
            self._receipt(db, stamp, 'collected', {'bet': ident, 'stake': row['stake']})
            return stake.line if stake and stake.revision() == row['revision'] else 'This forfeit changed. Consider it waived.'

    def snapshot(self, *, presented_only=False):
        with self.store.connection() as db:
            db.execute('BEGIN')
            if presented_only:
                score, streak, last, due = {'me': 0, 'friday': 0}, {}, None, None
                if not self._has_etiquette(db):
                    return score, streak, last, due
                for row in db.execute("""
                    SELECT o.* FROM wager_outcomes o WHERE EXISTS (
                        SELECT 1 FROM moment_decisions m JOIN etiquette_deliveries e USING(proposal_id)
                        WHERE m.cooldown_key='wagers.result.'||o.wager_id AND e.shown=1
                    ) ORDER BY o.at, o.wager_id
                """):
                    last = dict(row)
                    winner = row['winner']
                    if winner in score:
                        score[winner] += 1
                        streak = {'side': winner, 'length': streak.get('length', 0) + 1 if streak.get('side') == winner else 1}
                        if row['collected'] is None:
                            due = row['wager_id']
                return score, streak, last, due
            score = dict(db.execute('SELECT side,wins FROM wager_scoreboard'))
            streak = dict(db.execute('SELECT side,length FROM wager_streaks WHERE id=1').fetchone())
            result = db.execute('SELECT o.*,b.stake,b.revision FROM wager_outcomes o JOIN wagers b ON b.id=o.wager_id '
                                'ORDER BY o.at DESC,o.wager_id DESC LIMIT 1').fetchone()
            due = db.execute("SELECT wager_id FROM wager_outcomes WHERE winner!='void' AND collected IS NULL "
                             "ORDER BY at DESC,wager_id DESC LIMIT 1").fetchone()
            return score, streak, dict(result) if result else None, due[0] if due else None

    def last(self):
        with self.store.connection() as db:
            row = db.execute('SELECT action,evidence FROM wager_decisions ORDER BY id DESC LIMIT 1').fetchone()
            return (row['action'], json.loads(row['evidence'])) if row else None

    def filters(self, ident: int) -> str:
        with self.store.connection() as db:
            row = db.execute('SELECT receipt FROM moment_decisions WHERE cooldown_key=? ORDER BY at DESC LIMIT 1',
                             (self.key(ident),)).fetchone()
        return ', '.join(reason for reason in json.loads(row[0])['filters'].values() if reason) if row else ''
