"""Offline callback learning. Only Moments can deliver a callback."""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from secrets import token_bytes
from threading import RLock
from typing import TYPE_CHECKING

from core.alive_events import EventName, JokeObserved, Sensor
from core.state_store import StateStore
from services.automation import personality
from services.mind import character, humour
from services.mind.cognition import cognition, redact
from services.mind.speech_budget import digest

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

FEATURE = 'inside_jokes'
DAY = 86400
HOUR = 3600
WORDS = re.compile(r"[^\W_]+", re.UNICODE)
QUOTED = re.compile(r'["“]([^"”]+)["”]')
LABEL = re.compile(r"[^\W_]+(?:[ '\-][^\W_]+)*\Z")
MISHAP = re.compile(r'\b(?:error|crash(?:ed)?|failed|broke|mishap|oops|damn|shit|wtf)\b', re.I)
SENSITIVE = re.compile(r'\b(?:pass(?:word|code)|secret|credential|token|api key|address|phone number)\b', re.I)
POSITIVE = {'nice', 'great', 'love it', 'good one', 'that was good', 'well played', 'perfect', 'that was funny'}
COMMON_WORDS = {'a', 'an', 'and', 'it', 'of', 'one', 'or', 'that', 'the', 'this', 'to', 'was'}
VARIANTS = ('{joke} 2', '{joke}: the sequel', '{title}, undefeated', '{acronym}')
LINES = {
    'bright': '{voice}Look who’s back: {joke}!',
    'gentle': '{voice}a little flashback to {joke}.',
    'dry': '{voice}A familiar name returns: {joke}.',
}
_engine: JokeEngine | None = None


@dataclass(frozen=True)
class Context:
    project: str = ''
    app: str = ''
    hour: int = 0
    emotion: str = ''


@dataclass(frozen=True)
class Callback:
    id: int
    trigger_phrase_or_entity: str
    origin_event_id: int
    origin_context: dict
    created_at: float
    uses: int
    last_used: float | None
    successes: int
    failures: int
    freshness: float
    parent_id: int | None
    retired_at: float | None


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import remote_origin

    return not (remote_request.get() or remote_origin.get())


def bind(engine: JokeEngine | None) -> None:
    global _engine
    _engine = engine


async def note_local_turn(text: str, *, failed: bool = False) -> None:
    import asyncio
    from services.screen_watch.commands import local_request

    engine = _engine
    if engine is not None and local_request.get():
        await asyncio.to_thread(engine.observe, text, failed=failed)


def _desktop(policy: MomentPolicy, now: datetime) -> Context | None:
    from services.activity import projects
    from services.activity.log import PASSWORD_MANAGERS, PRIVATE_TITLE
    from services.activity_plugin import current
    from services.screen_watch.capture import PRIVATE, foreground

    window = foreground()
    tracker = current()
    view = tracker.current() if tracker is not None else {}
    if window is None or view.get('state') == 'private':
        return None
    if (window['app'] in PASSWORD_MANAGERS or PRIVATE_TITLE.search(window['title'])
            or PRIVATE.search(window['title'])
            or (tracker is not None and tracker.policy.sanitize(window['app'] + '.exe', window['title']).private)):
        return None
    owner = policy.owner.snapshot(now)
    app = project = ''
    if policy.bus.sensor_enabled(Sensor.ACTIVITY) and view.get('state') == 'active':
        app = view.get('process') or ''
        if app.removesuffix('.exe').casefold() == window['app']:
            saved = projects.load()
            project = (projects.project_of_row('app', window['app'], None, window['title'], saved)
                       or projects.project_of_process(window['scope']['pid'], saved) or '')
        else:
            app = ''
    return Context(digest(project.casefold()) if project else '', digest(app.casefold()) if app else '',
                   now.weekday() * 24 + now.hour, owner.mood_guess or '')


def _schema(store: StateStore) -> None:
    store.migrate("""
        CREATE TABLE IF NOT EXISTS joke_callbacks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, root INTEGER, parent INTEGER, stage INTEGER NOT NULL,
            fingerprint TEXT NOT NULL, label TEXT NOT NULL, origin INTEGER NOT NULL, context TEXT NOT NULL,
            created REAL NOT NULL, updated REAL NOT NULL, freshness REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
            last_used REAL, successes INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
            retired REAL, last_revive_check REAL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS joke_callback_origin ON joke_callbacks(fingerprint) WHERE root IS NULL;
        CREATE TABLE IF NOT EXISTS joke_deleted (fingerprint TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS joke_uses (
            proposal INTEGER PRIMARY KEY, speech INTEGER NOT NULL, callback INTEGER NOT NULL,
            level INTEGER NOT NULL, seen REAL, outcome TEXT
        );
        CREATE INDEX IF NOT EXISTS joke_open_uses ON joke_uses(outcome);
        CREATE TABLE IF NOT EXISTS joke_decisions (
            id INTEGER PRIMARY KEY, at REAL NOT NULL, callback INTEGER, action TEXT NOT NULL, inputs TEXT NOT NULL
        );
    """)


def _receipt(db, stamp: float, ident: int | None, action: str, **inputs) -> None:
    db.execute('INSERT INTO joke_decisions(at,callback,action,inputs) VALUES(?,?,?,?)',
               (stamp, ident, action, json.dumps(inputs)))


def _freshness(row, stamp: float, half_life_days: float) -> float:
    return row['freshness'] * 0.5 ** (max(0, stamp - row['updated']) / (DAY * half_life_days))


class JokeEngine:
    def __init__(self, policy: MomentPolicy, *, context: Callable[[datetime], Context | None] | None = None):
        self.policy = policy
        self.store, self.bus, self.settings = policy.store, policy.bus, policy.settings.jokes
        self.context = context if context is not None else lambda now: _desktop(policy, now)
        self.lock = RLock()
        self.previous: tuple[str, str, int, Context, float] | None = None
        self.words: set[str] = set()
        self.words_at = self.next_tick = float('-inf')
        _schema(self.store)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            key = self.store.get('jokes', 'fingerprint_salt', db=db)
            if key is None:
                key = token_bytes(32).hex()
                self.store.set('jokes', 'fingerprint_salt', key, db=db)
        self.salt = bytes.fromhex(key)

    def _fingerprint(self, label: str) -> str:
        return sha256(self.salt + label.casefold().encode()).hexdigest()

    def _words(self, text: str) -> set[str]:
        return {self._fingerprint(word) for word in WORDS.findall(text.casefold()) if word not in COMMON_WORDS}

    def _label(self, text: str) -> str:
        if not text or len(text.splitlines()) > 1 or SENSITIVE.search(text) or redact(text) != text:
            return ''
        quoted = QUOTED.search(text)
        label = quoted[1] if quoted else humour.laugh_free(text)
        label = ' '.join(label.strip(' .!?,;:').split())
        return label if (len(label) <= self.settings.max_label_characters and LABEL.fullmatch(label)
                         and any(character.isalpha() for character in label)) else ''

    def observe(self, text: str, *, failed: bool = False) -> None:
        if not _local() or not self.bus.sensor_enabled(Sensor.JOKES):
            return
        with self.lock:
            self._observe(text, failed)

    def _observe(self, text: str, failed: bool) -> None:
        now = self.store.clock.now()
        stamp = now.timestamp()
        context = self.context(now)
        if context is None:
            self.previous, self.words = None, set()
            return
        from services.mind.emotion import is_stress_statement

        if is_stress_statement(text):
            self.previous, self.words = None, set()
            return
        reaction = humour.reaction(text)
        if text.casefold().strip(' .!?') in POSITIVE and reaction != 'disliked':
            reaction = 'positive'
        label = self._label(text) if reaction != 'disliked' and not failed else ''
        mishap = failed or bool(MISHAP.search(text))
        if mishap and not label:
            label = 'the little mishap'
        fingerprint = self._fingerprint(label) if label else ''
        self.words = self._words(text) if label and not failed else set()
        self.words_at = stamp
        previous = self.previous
        self.previous = None

        def persist(db):
            origin = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            answered = self._sync(db, stamp, reaction)
            if answered:
                return
            if reaction in {'liked', 'positive'}:
                if label and (reaction == 'liked' or mishap):
                    self._learn(db, label, fingerprint, origin, context, stamp, 'mishap' if mishap else 'laughter')
                elif previous and 0 <= stamp - previous[-1] <= (
                        self.settings.signal_seconds if reaction == 'liked' else self.settings.quick_positive_seconds):
                    old_label, old_key, old_origin, old_context, _ = previous
                    self._learn(db, old_label, old_key, old_origin, old_context, stamp,
                                'mishap' if MISHAP.search(old_label) else reaction, signal=origin)
            elif label:
                count = db.execute(
                    "SELECT COUNT(*) FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ? "
                    "AND json_extract(payload,'$.fingerprint')=? AND json_extract(payload,'$.reaction')='ignored'",
                    (EventName.JOKE_OBSERVED, stamp - self.settings.repeat_window_days * DAY, stamp, fingerprint),
                ).fetchone()[0]
                if count >= self.settings.repeat_count:
                    self._learn(db, label, fingerprint, origin, context, stamp, 'repetition', repeats=count)

        event = self.bus.publish(EventName.JOKE_OBSERVED, JokeObserved(fingerprint, reaction, mishap),
                                 plugin_id=FEATURE, before_commit=persist)
        if event is not None and label and reaction == 'ignored':
            self.previous = label, fingerprint, event['log_id'], context, stamp

    @staticmethod
    def _learn(db, label, fingerprint, origin, context, stamp, reason, **evidence):
        if db.execute('SELECT 1 FROM joke_deleted WHERE fingerprint=?', (fingerprint,)).fetchone():
            return
        row = db.execute("INSERT OR IGNORE INTO joke_callbacks(stage,fingerprint,label,origin,context,created,updated,freshness) "
                         "VALUES(0,?,?,?,?,?,?,1) RETURNING id",
                         (fingerprint, label, origin, json.dumps(asdict(context)), stamp, stamp)).fetchone()
        if row:
            _receipt(db, stamp, row[0], 'learned', reason=reason, origin_event=origin, **evidence)

    def _sync(self, db, stamp: float, reaction: str | None = None) -> bool:
        # A policy display handoff is sufficient for legacy notices. Etiquette needs a client "shown" event.
        rows = db.execute("""
            SELECT u.*, s.decision, s.at, j.successes, j.failures, j.freshness, j.updated,
                   p.at AS shown_at, json_extract(f.payload,'$.outcome') AS feedback, f.at AS feedback_at
            FROM joke_uses u JOIN speech_decisions s ON s.id=u.speech
            JOIN joke_callbacks j ON j.id=u.callback
            LEFT JOIN foundation_event_log p ON p.topic='moment.presented'
                AND json_extract(p.payload,'$.proposal_id')=u.proposal
            LEFT JOIN foundation_event_log f ON f.topic='moment.feedback'
                AND json_extract(f.payload,'$.proposal_id')=u.proposal
            WHERE u.outcome IS NULL ORDER BY u.proposal DESC
        """).fetchall() if db.execute("SELECT 1 FROM joke_uses WHERE outcome IS NULL LIMIT 1").fetchone() else []
        answered = False
        for row in rows:
            proposal, ident = row['proposal'], row['callback']
            seen = row['seen'] if row['seen'] is not None else (row['shown_at'] if row['level'] else
                                                               row['at'] if row['decision'] == 'submitted' else None)
            if seen is None:
                if row['decision'] == 'failed' or stamp - row['at'] >= self.settings.signal_seconds:
                    db.execute("UPDATE joke_uses SET outcome='unseen' WHERE proposal=?", (proposal,))
                    _receipt(db, stamp, ident, 'unseen', proposal=proposal)
                continue
            if row['seen'] is None:
                db.execute('UPDATE joke_uses SET seen=? WHERE proposal=?', (seen, proposal))
                db.execute('UPDATE joke_callbacks SET uses=uses+1,last_used=? WHERE id=?', (seen, ident))
                _receipt(db, stamp, ident, 'delivered', proposal=proposal, level=row['level'])
            age = stamp - seen
            feedback = row['feedback']
            if feedback and 0 <= row['feedback_at'] - seen <= self.settings.signal_seconds:
                outcome = 'liked' if feedback == 'accepted' else 'ignored'
                resolved = row['feedback_at']
            elif not answered and reaction is not None and 0 <= age < self.settings.signal_seconds:
                outcome = 'liked' if reaction == 'liked' or (
                    reaction == 'positive' and age <= self.settings.quick_positive_seconds) else 'ignored'
                answered = True
                resolved = stamp
            elif age >= self.settings.signal_seconds:
                outcome = 'ignored'
                resolved = seen + self.settings.signal_seconds
            else:
                continue
            success = outcome == 'liked'
            before = _freshness(row, resolved, self.settings.half_life_days)
            after = max(0, min(1, before + (self.settings.success_boost if success else -self.settings.ignore_penalty)))
            db.execute('UPDATE joke_uses SET outcome=? WHERE proposal=?', (outcome, proposal))
            db.execute('UPDATE joke_callbacks SET successes=successes+?,failures=failures+?,freshness=?,updated=? WHERE id=?',
                       (int(success), int(not success), after, resolved, ident))
            _receipt(db, stamp, ident, outcome, proposal=proposal, resolved_at=resolved,
                     freshness_before=before, freshness_after=after)
            if success:
                self._mutate(db, ident, stamp)
            elif after < self.settings.retire_below:
                self._retire(db, ident, stamp, after)
        return answered

    def _mutate(self, db, ident, stamp):
        row = db.execute('SELECT * FROM joke_callbacks WHERE id=?', (ident,)).fetchone()
        stage = row['stage'] + 1
        if row['successes'] < self.settings.mutate_after or stage > len(VARIANTS):
            return
        root = db.execute('SELECT * FROM joke_callbacks WHERE id=?', (row['root'] or ident,)).fetchone()
        original = root['label']
        label = VARIANTS[stage - 1].format(joke=original, title=original.title(),
                                            acronym=''.join(w[0] for w in WORDS.findall(original)).upper())
        child = db.execute("INSERT INTO joke_callbacks(root,parent,stage,fingerprint,label,origin,context,created,updated,freshness) "
                           "VALUES(?,?,?,?,?,?,?,?,?,1) RETURNING id",
                           (root['id'], ident, stage, root['fingerprint'], label, root['origin'], root['context'], stamp, stamp)).fetchone()[0]
        db.execute('UPDATE joke_callbacks SET retired=? WHERE id=?', (stamp, ident))
        _receipt(db, stamp, child, 'mutated', parent=ident, root=root['id'], stage=stage)

    @staticmethod
    def _retire(db, ident, stamp, freshness):
        db.execute('UPDATE joke_callbacks SET retired=? WHERE id=?', (stamp, ident))
        _receipt(db, stamp, ident, 'retired', freshness=freshness)

    def admit(self, db, now: datetime, key: str) -> str:
        if reason := self._blocked(db, key):
            return reason
        count = db.execute("SELECT COUNT(*) FROM joke_uses u JOIN speech_decisions s ON s.id=u.speech "
                           "WHERE s.day=? AND s.decision!='failed'", (now.date().isoformat(),)).fetchone()[0]
        if count >= self.policy.preferences(db=db).quota(self.settings.daily_limit):
            return 'callback daily limit'
        if db.execute('SELECT 1 FROM joke_uses WHERE outcome IS NULL').fetchone():
            return 'waiting for callback feedback'
        return ''

    def _blocked(self, db, key: str) -> str:
        if not self.bus.sensor_enabled(Sensor.JOKES, db=db):
            return 'callback collection is disabled'
        if not personality.is_on():
            return 'humour is turned off'
        match = re.fullmatch(r'joke\.([0-9]{1,19})', key)
        if not match or not db.execute('SELECT 1 FROM joke_callbacks WHERE id=? AND retired IS NULL',
                                       (match[1],)).fetchone():
            return 'callback is no longer active'
        return ''

    def deliverable(self, key: str) -> bool:
        with self.store.connection() as db:
            allowed = not self._blocked(db, key)
        return allowed and self.context(self.store.clock.now()) is not None

    @staticmethod
    def reserve(db, key, proposal, speech, level):
        db.execute('INSERT INTO joke_uses(proposal,speech,callback,level) VALUES(?,?,?,?)',
                   (proposal, speech, int(key.removeprefix('joke.')), level))

    def tick(self):
        from services.mind.moments import IslandNotice, MomentCandidate

        if not _local() or not self.bus.sensor_enabled(Sensor.JOKES):
            return None
        with self.lock:
            now = self.store.clock.now()
            stamp = now.timestamp()
            if stamp < self.next_tick:
                return None
            self.next_tick = stamp + self.settings.tick_seconds
            current = self.context(now)
            if current is None or stamp - self.words_at > self.settings.signal_seconds:
                self.previous, self.words = None, set()
            selected = None
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if not self.bus.sensor_enabled(Sensor.JOKES, db=db):
                    return None
                self._sync(db, stamp)
                if current is not None:
                    selected = self._select(db, current, stamp)
            if selected is None:
                return None
            row, matches, score, freshness = selected
            tier = self.policy.bond.tier() if self.policy.bond is not None else 0
            style = 'gentle' if current.emotion in {'tired', 'low'} else 'bright' if current.emotion == 'positive' else 'dry'
            formal = character.snapshot(now)['traits']['formality'] >= self.settings.formal_voice_at
            voice = 'Oh, ' if style == 'bright' and not formal else 'Just ' if style == 'gentle' else ''
            explanation = f"Callback {row['id']}: {', '.join(matches)} matched ({score:.2f}), freshness {freshness:.2f}, {style} wording."
            return self.policy.submit(MomentCandidate(
                FEATURE, IslandNotice(LINES[style].format(joke=row['label'], voice=voice)), self.settings.urgency,
                tier, (), f"joke.{row['id']}", explanation, bond_behaviour='inside_jokes',
            ))

    def _select(self, db, current, stamp):
        selected = None
        words = self.words if 0 <= stamp - self.words_at <= self.settings.signal_seconds else set()
        rows = db.execute("SELECT j.*,COALESCE(r.label,j.label) AS trigger FROM joke_callbacks j "
                          "LEFT JOIN joke_callbacks r ON r.id=j.root WHERE NOT EXISTS "
                          "(SELECT 1 FROM joke_callbacks c WHERE c.parent=j.id) ORDER BY j.id")
        for row in rows.fetchall():
            ident = row['id']
            freshness = _freshness(row, stamp, self.settings.half_life_days)
            retired = row['retired']
            if retired is None and freshness < self.settings.retire_below:
                self._retire(db, ident, stamp, freshness)
                retired = stamp
            if stamp - (row['last_used'] if row['last_used'] is not None else row['created']) < self.settings.min_gap_hours * HOUR:
                continue
            origin = json.loads(row['context'])
            matches = [key for key, value in asdict(current).items()
                       if (value or key == 'hour') and value == origin[key]]
            if words & self._words(row['trigger']):
                matches.append('word')
            score = sum(self.settings.weights.get(key, 0) for key in matches)
            if score < self.settings.match_score:
                _receipt(db, stamp, ident, 'context mismatch', matches=matches, score=score, freshness=freshness)
                continue
            if retired is not None:
                since = max(retired, row['last_revive_check'] or retired)
                if stamp - since < self.settings.resurrection_days * DAY:
                    continue
                if not db.execute('SELECT 1 FROM joke_callbacks WHERE fingerprint=? AND successes>0',
                                  (row['fingerprint'],)).fetchone():
                    continue
                draw = self.store.random.random()
                db.execute('UPDATE joke_callbacks SET last_revive_check=? WHERE id=?', (stamp, ident))
                chance = self.policy.preferences(db=db).chance(self.settings.resurrection_chance)
                _receipt(db, stamp, ident, 'resurrection check', draw=draw, chance=chance)
                if draw >= chance:
                    continue
                freshness = 1.
                db.execute('UPDATE joke_callbacks SET retired=NULL,freshness=?,updated=? WHERE id=?',
                           (freshness, stamp, ident))
            if selected is None or (score, freshness) > selected[2:]:
                selected = (row, matches, score, freshness)
        return selected


def list_jokes(store: StateStore) -> list[Callback]:
    stamp = store.clock.now().timestamp()
    from core.alive_config import load_settings

    half_life = load_settings().jokes.half_life_days
    with store.connection() as db:
        if not _has_callbacks(db):
            return []
        return [Callback(r['id'], r['label'], r['origin'], json.loads(r['context']), r['created'], r['uses'],
                         r['last_used'], r['successes'], r['failures'], _freshness(r, stamp, half_life),
                         r['parent'], r['retired'])
                for r in db.execute('SELECT * FROM joke_callbacks ORDER BY id')]


def delete_joke(store: StateStore, ident: int) -> bool:
    if type(ident) is not int or not 0 < ident < 2**63:
        return False
    with store.connection() as db:
        if not _has_callbacks(db):
            return False
        db.execute('PRAGMA secure_delete=ON')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT fingerprint FROM joke_callbacks WHERE id=?', (ident,)).fetchone()
        if row is None:
            return False
        key = row['fingerprint']
        db.execute('INSERT OR IGNORE INTO joke_deleted VALUES(?)', (key,))
        db.execute("UPDATE joke_uses SET outcome='deleted' WHERE outcome IS NULL AND callback IN "
                   "(SELECT id FROM joke_callbacks WHERE fingerprint=?)", (key,))
        db.execute('DELETE FROM joke_callbacks WHERE fingerprint=?', (key,))
        db.execute("DELETE FROM foundation_event_log WHERE topic=? AND json_extract(payload,'$.fingerprint')=?",
                   (EventName.JOKE_OBSERVED, key))
        _receipt(db, store.clock.now().timestamp(), ident, 'deleted')
    return True


def _has_callbacks(db) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='joke_callbacks'").fetchone() is not None


def cli(argv: list[str]) -> int:
    if argv == ['list']:
        if cognition.path.is_file():
            store = StateStore(cognition.path)
            rows = list_jokes(store)
            for row in rows:
                status = 'retired' if row.retired_at is not None else 'active'
                print(f'{row.id}\t{status}\t{row.trigger_phrase_or_entity} '
                      f'({row.uses} uses, {row.successes} liked, {row.failures} missed, {row.freshness:.2f} freshness)')
            if rows:
                return 0
        print('No inside jokes recorded.')
        return 0
    if len(argv) == 2 and argv[0] == 'retire' and re.fullmatch(r'[0-9]{1,19}', argv[1]):
        if cognition.path.is_file():
            store = StateStore(cognition.path)
            if delete_joke(store, int(argv[1])):
                print('Inside joke and its variations deleted.')
                return 0
        print('No inside joke with that ID.')
        return 1
    print('Usage: friday jokes list | friday jokes retire <id>')
    return 2
