"""Receptiveness, deferred proposals, and local interruption feedback for Moments."""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from core.alive_config import load_settings as load_alive
from core.alive_events import EventName, MomentFeedback, MomentPresented, Sensor
from core.state_store import StateStore
from services.event_bus import EventBus
from services.mind.etiquette_settings import EtiquetteSettings
from services.remote.context import remote_origin

if TYPE_CHECKING:
    from services.mind.moments import MomentCandidate

NAMESPACE = 'etiquette'
LEVELS = ('silent', 'glow', 'peek', 'expanded')
FOCUSED = {'study', 'focus'}
PROTECTED = {'exam', 'game', 'gaming', 'presentation', 'presenting', 'screen-share', 'screenshare', 'screen share'}
SCREEN_SHARE = {'screen-share', 'screenshare', 'screen share'}
HOUR = 60 * 60
EXPLICIT_REACTIONS = {'shown', 'accepted', 'dismissed', 'snoozed'}


@dataclass(frozen=True)
class DesktopInputs:
    idle_seconds: float | None = None
    window_seconds: float | None = None
    switch_age_seconds: float | None = None
    call: bool = False
    presentation: bool = False
    screen_share: bool = False
    fullscreen: bool = False
    scene: str = 'normal'
    private: bool = False


class DesktopSampler:
    """Use Windows counters and the activity plugin's already filtered state."""

    def __init__(self, bus: EventBus):
        self.bus = bus
        self.lock = threading.Lock()
        self.window = None
        self.since = 0.
        self.switched_at = None

    def __call__(self, now: datetime) -> DesktopInputs:
        from services.activity.log import foreground_ids
        from services.activity_plugin import current as activity
        from services.automation import modes
        from services.briefing_context import desktop
        from services.desktop_visibility import QUNS_FULLSCREEN_GAME, QUNS_PRESENTATION_MODE, shell_state
        from services.mind import state, talk

        tracker = activity() if self.bus.sensor_enabled(Sensor.ACTIVITY) else None
        view = tracker.current() if tracker else {}
        with self.lock:
            stamp = now.timestamp()
            window = foreground_ids() if view.get('state') == 'active' and view.get('since') is not None else None
            if window != self.window or self.since > stamp:
                self.switched_at = stamp if window and window[0] and self.window and self.window[0] else None
                self.window, self.since = window, stamp
            duration = stamp - self.since if window is not None and window[0] is not None else None
            switch_age = stamp - self.switched_at if self.switched_at is not None else None
        if view.get('state') == 'private':
            return DesktopInputs(private=True)
        flags = desktop(include_idle=True)
        scene, _, focused = state.focus_state()
        mode = (modes.active() or {}).get('name')
        scenes = [name.casefold().replace('_', '-') for name in (scene, mode) if isinstance(name, str)]
        scene = next((name for name in scenes if name in PROTECTED | {'sleep'}),
                     next((name for name in scenes if name in FOCUSED), 'focus' if focused else 'normal'))
        shell = shell_state()
        return DesktopInputs(idle_seconds=flags['idle_seconds'], window_seconds=duration, switch_age_seconds=switch_age,
                             call=talk.mic_in_use(), presentation=shell == QUNS_PRESENTATION_MODE or scene in {'presentation', 'presenting'},
                             screen_share=scene in SCREEN_SHARE, fullscreen=shell == QUNS_FULLSCREEN_GAME or flags['fullscreen'] is True,
                             scene=scene)


@dataclass(frozen=True)
class Assessment:
    state: str
    break_reason: str
    urgency: str
    tier: int
    level: int
    receptiveness: float
    matrix_ceiling: int
    remaining: float
    evidence: dict


class Etiquette:
    def __init__(self, store: StateStore, bus: EventBus, settings: EtiquetteSettings,
                 sampler: Callable[[datetime], DesktopInputs] | None = None):
        self.store, self.bus, self.settings = store, bus, settings
        self.sampler = sampler if sampler is not None else DesktopSampler(bus)
        self.pending: dict[int, MomentCandidate] = {}
        self.lock = threading.RLock()
        self.next_status = float('-inf')
        store.migrate("""
            CREATE TABLE IF NOT EXISTS etiquette_queue (
                proposal_id INTEGER PRIMARY KEY, cooldown_key TEXT NOT NULL, expires REAL NOT NULL,
                state TEXT NOT NULL, resolved_at REAL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS etiquette_pending_key
                ON etiquette_queue(cooldown_key) WHERE state='pending';
            CREATE TABLE IF NOT EXISTS etiquette_deliveries (
                proposal_id INTEGER PRIMARY KEY, level INTEGER NOT NULL, slot INTEGER NOT NULL,
                at REAL NOT NULL, visible_until REAL NOT NULL, deadline REAL NOT NULL,
                shown INTEGER NOT NULL DEFAULT 0, outcome TEXT, outcome_at REAL
            );
            CREATE INDEX IF NOT EXISTS etiquette_unresolved ON etiquette_deliveries(deadline) WHERE outcome IS NULL;
            CREATE TABLE IF NOT EXISTS etiquette_acceptance (
                slot INTEGER NOT NULL, level INTEGER NOT NULL, accepted INTEGER NOT NULL, rejected INTEGER NOT NULL,
                PRIMARY KEY(slot, level)
            );
        """)
        # shortcut: wording is memory-only. A restarted process can explain, but cannot replay, old pending proposals.
        with store.connection() as db:
            db.execute("UPDATE etiquette_queue SET state='restart',resolved_at=? WHERE state='pending'",
                       (store.clock.now().timestamp(),))

    def observe(self, now: datetime) -> DesktopInputs | None:
        if not self.bus.sensor_enabled(Sensor.ETIQUETTE):
            return None
        return self.sampler(now)

    def cooldown(self, db, stamp: float) -> tuple[dict, float]:
        state = self.store.get(NAMESPACE, 'cooldown', {'gap': self.settings.cooldown.base_seconds}, db=db)
        last = db.execute("SELECT MAX(at) FROM etiquette_deliveries WHERE outcome IS NOT 'failed'").fetchone()[0]
        anchor = max(state.get('anchor', float('-inf')), last if last is not None else float('-inf'))
        return state, max(0., anchor + state['gap'] - stamp, state.get('snoozed_until', 0.) - stamp)

    def assess(self, db, now: datetime, inputs: DesktopInputs, *, tier: int, urgency: float,
               flow: float | None, mood: str | None, hurt: float) -> Assessment:
        from services.mind.emotion import local_inner_weather

        cfg, stamp = self.settings, now.timestamp()
        idle, window = inputs.idle_seconds, inputs.window_seconds
        age = None
        recent_for = max(cfg.signals.pause_seconds, cfg.signals.switch_seconds)
        if not inputs.private and self.bus.sensor_enabled(Sensor.TYPING, db=db):
            burst = db.execute('SELECT MAX(at) FROM foundation_event_log WHERE topic=? AND at BETWEEN ? AND ?',
                               (EventName.OWNER_TYPING_BURST, stamp - recent_for, stamp)).fetchone()[0]
            age = stamp - burst if burst is not None else None
        activity_age = min(value for value in (age, idle) if value is not None) if age is not None or idle is not None else None
        switched = (inputs.switch_age_seconds is not None and activity_age is not None
                    and inputs.switch_age_seconds <= activity_age <= cfg.signals.switch_seconds)
        break_reason = ('idle' if activity_age is not None and activity_age >= cfg.signals.idle_seconds else
                        'window switch after recent input' if switched else
                        'input pause' if activity_age is not None and activity_age >= cfg.signals.pause_seconds else '')
        typing = activity_age is not None and activity_age < cfg.signals.pause_seconds and not switched
        steady = max(flow or 0., min(1., window / cfg.signals.steady_seconds) if window is not None else 0.)
        focus = 1. if inputs.scene in FOCUSED else steady
        protected = inputs.call or inputs.presentation or inputs.screen_share or inputs.fullscreen or inputs.scene in PROTECTED
        state = ('sleep' if inputs.scene == 'sleep' or inputs.private else 'protected' if protected else
                 'typing' if typing else 'focused' if focus >= 1. else 'available')
        urgency_band = 0 if urgency < cfg.urgency.low_below else 2 if urgency >= cfg.urgency.critical_at else 1
        tier_index = min(tier, len(cfg.matrix[state]) - 1)
        ceiling = cfg.matrix[state][tier_index][urgency_band]
        if inputs.private or inputs.scene == 'sleep' or (protected and urgency_band < 2):
            ceiling = 0
        elif typing:
            ceiling = min(ceiling, 1)
        if urgency_band == 0 and not break_reason:
            ceiling = 0

        last, count = None, 0
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            last, count = db.execute("""
                SELECT MAX(at), COALESCE(SUM(at>?), 0) FROM events
                WHERE kind='speech' AND channel='voice' AND status='completed' AND at<=?
            """, (stamp - HOUR, stamp)).fetchone()
        seconds_since = stamp - last if last is not None else None
        scores = cfg.score
        weather = local_inner_weather()
        current_mood = weather.published if weather is not None and weather.store.path == self.store.path else None
        mood_drag = 1. if mood in {'low', 'tense', 'tired'} else 0.
        if current_mood is not None:
            mood_drag = max(mood_drag, -current_mood.valence, -current_mood.social_energy)
        effects = {'recent_input': -scores.typing if typing else 0., 'steady_focus': -scores.focus * focus,
                   'protected': -scores.protected if protected or inputs.scene == 'sleep' or inputs.private else 0.,
                   'mood': -scores.mood * mood_drag, 'hurt': -scores.hurt * hurt,
                   'recent_speech': -scores.recent_speech * max(0., 1 - seconds_since / scores.recent_speech_seconds)
                   if seconds_since is not None else 0.,
                   'hourly_speech': -scores.hourly_speech * min(1., count / scores.hourly_reference)}
        slot = now.weekday() * 24 + now.hour
        learned = {row['level']: (row['accepted'], row['rejected']) for row in
                   db.execute('SELECT * FROM etiquette_acceptance WHERE slot=?', (slot,))}
        prior = cfg.learning.accept_prior / (cfg.learning.accept_prior + cfg.learning.reject_prior)
        acceptance = {}
        level_scores = {}
        for level in (1, 2, 3):
            accepted, rejected = learned.get(level, (0, 0))
            alpha, beta = cfg.learning.accept_prior + accepted, cfg.learning.reject_prior + rejected
            mean = alpha / (alpha + beta)
            acceptance[level] = {'alpha': alpha, 'beta': beta, 'mean': mean}
            level_scores[level] = min(1., max(0., scores.base + sum(effects.values()) + scores.learned * (mean - prior)))
        chosen = (ceiling if urgency_band == 2 else max(
            (level for level in range(1, ceiling + 1) if level_scores[level] >= scores.thresholds[level - 1]), default=0))
        _, remaining = self.cooldown(db, stamp)
        evidence = {**asdict(inputs), 'burst_age_seconds': age, 'flow': flow, 'mood': mood,
                    'inner_weather': current_mood.label if current_mood is not None else None, 'hurt': hurt,
                    'last_speech_seconds': seconds_since, 'speech_this_hour': count, 'slot': slot,
                    'effects': effects, 'acceptance': acceptance, 'level_scores': level_scores}
        return Assessment(state, break_reason, ('low', 'normal', 'critical')[urgency_band], tier, chosen,
                          level_scores[ceiling or 2], ceiling, remaining, evidence)

    def enqueue(self, db, proposal: int, key: str, stamp: float) -> bool:
        self.expire_queue(db, stamp)
        count = db.execute("SELECT COUNT(*) FROM etiquette_queue WHERE state='pending'").fetchone()[0]
        if count >= self.settings.queue.limit:
            return False
        return bool(db.execute("INSERT OR IGNORE INTO etiquette_queue VALUES(?,?,?,'pending',NULL)",
                               (proposal, key, stamp + self.settings.queue.ttl_seconds)).rowcount)

    def expire_queue(self, db, stamp: float) -> None:
        expired = db.execute("UPDATE etiquette_queue SET state='expired',resolved_at=? WHERE state='pending' "
                             'AND expires<=? RETURNING proposal_id', (stamp, stamp))
        for row in expired:
            self.pending.pop(row[0], None)

    def take(self, db, stamp: float) -> tuple[int, MomentCandidate] | None:
        if not self.pending:
            return None
        proposal = max(self.pending, key=lambda ident: self.pending[ident].urgency)
        candidate = self.pending.pop(proposal)
        if db.execute("UPDATE etiquette_queue SET state='rechecked',resolved_at=? WHERE proposal_id=? "
                      "AND state='pending' AND expires>?", (stamp, proposal, stamp)).rowcount:
            return proposal, candidate
        return None

    def reserve(self, db, proposal: int, level: int, now: datetime) -> float:
        stamp = now.timestamp()
        visible_until = stamp + self.settings.display_seconds[level - 1]
        db.execute('INSERT INTO etiquette_deliveries(proposal_id,level,slot,at,visible_until,deadline) VALUES(?,?,?,?,?,?)',
                   (proposal, level, now.weekday() * 24 + now.hour, stamp, visible_until,
                    visible_until + self.settings.feedback_grace_seconds))
        return visible_until

    def fail(self, proposal: int) -> None:
        with self.store.connection() as db:
            db.execute("UPDATE etiquette_deliveries SET outcome='failed',outcome_at=? WHERE proposal_id=? AND shown=0 AND outcome IS NULL",
                       (self.store.clock.now().timestamp(), proposal))

    def _record(self, db, row, outcome: str, stamp: float) -> None:
        db.execute('UPDATE etiquette_deliveries SET outcome=?,outcome_at=? WHERE proposal_id=?',
                   (outcome, stamp, row['proposal_id']))
        accepted, rejected = outcome == 'accepted', outcome in {'dismissed', 'ignored'}
        if accepted or rejected:
            db.execute('INSERT INTO etiquette_acceptance VALUES(?,?,?,?) ON CONFLICT(slot,level) DO UPDATE SET '
                       'accepted=accepted+excluded.accepted, rejected=rejected+excluded.rejected',
                       (row['slot'], row['level'], int(accepted), int(rejected)))
        state, _ = self.cooldown(db, stamp)
        cfg = self.settings.cooldown
        state['gap'] = min(cfg.max_seconds, max(cfg.min_seconds, state['gap'] * getattr(cfg, outcome)))
        if rejected:
            state['anchor'] = max(state.get('anchor', 0.), stamp)
        if outcome == 'snoozed':
            state['snoozed_until'] = max(state.get('snoozed_until', 0.), stamp + cfg.snooze_seconds)
        self.store.set(NAMESPACE, 'cooldown', state, db=db)

    def feedback(self, proposal: int, action: str) -> bool:
        from services.automation.intent import remote_request

        if (type(proposal) is not int or proposal <= 0 or proposal >= 2**63 or action not in EXPLICIT_REACTIONS
                or remote_origin.get() or remote_request.get()):
            return False
        stamp = self.store.clock.now().timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.bus.sensor_enabled(Sensor.ETIQUETTE, db=db):
                return False
            row = db.execute('SELECT * FROM etiquette_deliveries WHERE proposal_id=? AND outcome IS NULL',
                             (proposal,)).fetchone()
            if row is None or not row['at'] <= stamp < row['deadline']:
                return False
            if action == 'shown':
                if row['shown'] or stamp >= row['visible_until']:
                    return False
                db.execute('UPDATE etiquette_deliveries SET shown=1 WHERE proposal_id=?', (proposal,))
            elif not row['shown']:
                return False
            else:
                self._record(db, row, action, stamp)
        if action == 'shown':
            return self.publish_delivery(MomentPresented(proposal, row['level']))
        return self.publish_delivery(MomentFeedback(proposal, row['level'], action))

    def publish_delivery(self, event: MomentPresented | MomentFeedback) -> bool:
        def retained(db):
            if not db.execute('SELECT 1 FROM etiquette_deliveries WHERE proposal_id=?', (event.proposal_id,)).fetchone():
                raise LookupError('The delivery was removed.')

        topic = EventName.MOMENT_PRESENTED if isinstance(event, MomentPresented) else EventName.MOMENT_FEEDBACK
        try:
            self.bus.publish(topic, event, before_commit=retained)
        except LookupError:
            return False
        return True

    def expire_deliveries(self, db, stamp: float) -> list[MomentFeedback]:
        ignored = []
        rows = db.execute('SELECT * FROM etiquette_deliveries WHERE outcome IS NULL AND deadline<=? ORDER BY deadline',
                          (stamp,)).fetchall()
        for row in rows:
            if row['shown'] and row['level'] > 1:
                self._record(db, row, 'ignored', row['deadline'])
                ignored.append(MomentFeedback(row['proposal_id'], row['level'], 'ignored'))
            else:
                db.execute('UPDATE etiquette_deliveries SET outcome=?,outcome_at=? WHERE proposal_id=?',
                           ('elapsed' if row['shown'] else 'unseen', row['deadline'], row['proposal_id']))
        return ignored

    def disable_pending(self, db, stamp: float) -> None:
        db.execute("UPDATE etiquette_queue SET state='disabled',resolved_at=? WHERE state='pending'", (stamp,))
        db.execute("UPDATE etiquette_deliveries SET outcome='disabled',outcome_at=? WHERE outcome IS NULL", (stamp,))
        self.pending.clear()


def explain_assessment(value: dict) -> str:
    evidence = value['evidence']
    reasons = [key.replace('_', ' ') for key, effect in evidence['effects'].items() if effect < 0]
    reasons.extend(key.replace('_', ' ') for key in ('call', 'presentation', 'screen_share', 'fullscreen', 'private') if evidence[key])
    if evidence['scene'] != 'normal':
        reasons.append(f"{evidence['scene']} scene")
    chosen = LEVELS[value['level']]
    seconds = evidence['last_speech_seconds']
    return (f"Receptiveness {value['receptiveness']:.2f}, {value['state']}, Bond tier {value['tier']}, "
            f"{value['urgency']} urgency. Matrix permits {LEVELS[value['matrix_ceiling']]}. "
            f"Etiquette permits {chosen}. Break is {value['break_reason'] or 'pending'}. "
            f"Signals lowering the score include {', '.join(reasons) or 'none'}. "
            f"Spoken this hour {evidence['speech_this_hour']}." +
            (f" Last recorded speech {seconds:.0f}s ago." if seconds is not None else ''))


def status(store: StateStore | None = None) -> str:
    if store is None:
        from services.mind.cognition import cognition

        if not load_alive().sensors.etiquette:
            return 'Interruption etiquette is off. Enable sensors.etiquette in the local alive configuration.'
        if not cognition.path.is_file():
            return 'Start the Island backend to measure receptiveness.'
        store = StateStore(cognition.path)
    if store.get('sensors', Sensor.ETIQUETTE, True) is False:
        return 'Interruption etiquette collection is disabled.'
    value = store.get(NAMESPACE, 'status')
    if value is None:
        return 'No current receptiveness sample. Start the Island backend with interruption etiquette enabled.'
    now = store.clock.now().timestamp()
    with store.connection() as db:
        row = db.execute("""
            SELECT d.result,d.receipt,s.decision,q.state AS queue_state,e.level,e.outcome,e.shown
            FROM moment_decisions d LEFT JOIN speech_decisions s ON s.id=d.speech_id
            LEFT JOIN etiquette_queue q ON q.proposal_id=d.proposal_id
            LEFT JOIN etiquette_deliveries e ON e.proposal_id=d.proposal_id
            WHERE json_type(d.receipt,'$.etiquette')='object' ORDER BY d.proposal_id DESC LIMIT 1
        """).fetchone()
    detail = [explain_assessment(value['assessment']),
              f"Current cooldown {value['gap']:.1f}s, {max(0., value['ready_at'] - now):.1f}s remaining. "
              f"{value['pending']} queued. Sample age {max(0., now - value['at']):.1f}s."]
    acceptance = value['assessment']['evidence']['acceptance']
    detail.append('Learned acceptance in this hour-of-week. ' + ', '.join(
        f"{LEVELS[int(level)]} {counts['mean']:.0%} (Beta {counts['alpha']:g}, {counts['beta']:g})"
        for level, counts in acceptance.items()) + '.')
    if row is not None:
        receipt = json.loads(row['receipt'])
        reasons = ', '.join(reason for reason in receipt['filters'].values() if reason)
        delivery = f"{LEVELS[row['level']]} shown" if row['shown'] else row['decision']
        score = receipt['etiquette']
        detail.append(f"Last proposal {row['queue_state'] or delivery or row['result']}. "
                      f"Its score was {score['receptiveness']:.2f} in the {score['state']} state. " +
                      (f"{reasons.capitalize()}. " if reasons else '') +
                      (f"Outcome {row['outcome']}." if row['outcome'] else ''))
    return '\n'.join(detail)
