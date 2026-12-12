"""Private, non-monetary bets. Only Moments can present offers and reactions."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime
from threading import RLock

from core.alive_events import EventName, Sensor, SuggestionFeedback
from core.errors import FridayError
from services.mind import wager_inputs as evidence
from services.mind.odds_inputs import catalog
from services.mind.wager_ledger import Ledger

logger = logging.getLogger(__name__)
LOCAL_ONLY = 'Wagers are available in the desktop Island.'
DISABLED = 'Wagers are off. Enable sensors.wagers in the local alive configuration and restart FRIDAY.'
_live: Wagers | None = None


def mood():
    from services.mind.emotion import local_inner_weather

    model = local_inner_weather()
    return model.published.label if model and model.published and not model.withdrawn else None


def tracking() -> bool:
    from services.activity_plugin import current

    tracker = current()
    if tracker is None:
        return False
    with tracker.lock:
        return not tracker.closed and tracker.timeline_enabled()


class Wagers:
    def __init__(self, policy, odds=None, *, rules=None, forfeits=evidence.stakes, tasks=catalog,
                 activity=evidence.activity, activity_on=tracking, current_mood=mood, file_stamp=evidence.file_stamp):
        self.policy, self.odds, self.store, self.bus = policy, odds, policy.store, policy.bus
        self.rules = rules if rules is not None else evidence.settings()
        self.ledger = Ledger(self.store, self.bus)
        self.forfeits, self.tasks, self.activity, self.activity_on = forfeits, tasks, activity, activity_on
        self.current_mood, self.file_stamp = current_mood, file_stamp
        self.lock = RLock()
        self.next_tick = float('-inf')
        self.next_notice = float('-inf')
        self.next_search = float('-inf')
        self.last_block = ''
        self.task_cache = {}

    def enabled(self) -> bool:
        return self.bus.sensor_enabled(Sensor.WAGERS)

    def _task(self, bet):
        return self.task_cache.get((bet['kind'], bet['target']))

    def _refresh(self, now):
        tasks = self.tasks(now)
        self.task_cache = {(kind, evidence.task_key(task, kind)): task for task in tasks
                           for kind in ('finish', 'start')}
        return tasks

    def _terms(self, kind, task, until, now, focus_seconds):
        date = self._when(until, now)
        if kind == 'no_game':
            return f'Keep games out of tracked foreground activity until {date}.'
        label = evidence.safe_label(task) if task is not None else 'your saved deadline'
        if kind == 'start':
            file = task is not None and task.target and task.target[0] == 'file'
            proof = 'on the linked file or a recorded edit there' if file else 'in the linked app'
            return f'Start “{label}” by {date} with {focus_seconds}s of tracked focus {proof}.'
        return f'Mark “{label}” done by {date}.'

    @staticmethod
    def _when(stamp, now):
        return datetime.fromtimestamp(stamp, now.tzinfo).strftime('%a %H:%M')

    def _policy_ready(self) -> str:
        if self.policy.etiquette is None or not self.bus.sensor_enabled(Sensor.ETIQUETTE):
            return 'Etiquette is off'
        if self.policy.bond is None or not self.policy.bond.allows('wagers'):
            return 'Bond wager permission is unavailable'
        return '' if self.policy.ready() else 'Island is unavailable'

    def _moment(self, key, line, explanation):
        from services.mind.moments import IslandNotice, MomentCandidate

        return self.policy.submit(MomentCandidate(
            Sensor.WAGERS, IslandNotice(line), self.rules.urgency, 0, (), key, explanation,
            bond_behaviour='wagers',
        )) is not None

    def tick(self):
        with self.lock:
            now = self.store.clock.now()
            stamp = now.timestamp()
            if stamp < self.next_tick or not self.enabled():
                return
            self.next_tick = stamp + self.rules.tick_seconds
            self.ledger.expire(now)
            opened = self.ledger.open()
            if opened is not None:
                if opened['kind'] != 'no_game':
                    try:
                        self._refresh(now)
                    except (FridayError, OSError, ValueError, sqlite3.Error):
                        self.task_cache = {}
                        if opened['state'] == 'active' and stamp >= opened['until_at']:
                            self._settle(opened, now, 'void', 'deadline records unavailable')
                        return
                if opened['state'] == 'active':
                    self._resolve(opened, now)
                return
            if self._react(now):
                return
            self.offer(now)

    def offer(self, now) -> bool:
        cfg = self.rules
        stamp = now.timestamp()
        block, count, declines, next_at = self.ledger.eligibility(now, cfg)
        label = self.current_mood()
        reason = block or self._policy_ready()
        if not reason and label not in cfg.playful_moods:
            reason = 'current mood is quiet'
        if not reason and (self.odds is None or not self.odds.ledger.enabled()):
            reason = 'Deadline Odds is off'
        if reason:
            if reason != self.last_block or stamp >= self.next_notice:
                self.ledger.note(now, 'silent', reason=reason, day_offers=count, declines=declines, next_eligible=next_at,
                                 mood=label or 'unavailable')
                self.last_block = reason
                self.next_notice = stamp + cfg.offer_gap_minutes * 60
            return False
        self.last_block = ''
        if stamp < self.next_search:
            return False
        self.next_search = stamp + cfg.offer_gap_minutes * 60
        tasks = self._refresh(now)
        line = evidence.pick_line(self.odds, tasks, now, cfg, self.activity, self.ledger.used, activity_on=self.activity_on())
        if line is None:
            self.ledger.note(now, 'silent', reason='no fair line with sufficient evidence', candidates=len(tasks))
            return False
        catalog = self.forfeits()
        stake = self.store.random.choice(list(catalog.values()))
        ident = self.ledger.reserve(now, line, stake, cfg)
        if ident is None:
            return False
        task = self.task_cache.get((line.kind, line.target))
        terms = self._terms(line.kind, task, line.until, now, cfg.focus_seconds)
        admitted = False
        try:
            admitted = self._moment(self.ledger.key(ident), f'{terms} Optional forfeit · {stake.label}.',
                                    f'Wager {ident}, {line.kind}. Estimated chance {line.probability:.0%} '
                                    f'from {line.basis} with {line.samples} comparisons. '
                                    f'Mood {label}. {count} earlier offers today, {declines} recent declines.')
        finally:
            self.ledger.after_offer(ident, admitted)
            self.ledger.note(now, 'offered' if admitted else 'withheld', bet=ident, reason='Moments admission',
                             chance=f'{line.probability:.0%}', basis=line.basis, comparisons=line.samples,
                             earlier_offers=count, declines=declines, mood=label)
        return admitted

    def _settle(self, bet, now, winner, reason, seconds=0.):
        if self.ledger.finish(bet['id'], now, winner, reason, seconds):
            self.bus.publish('wagers.outcome', {'bet': bet['id'], 'at': now.timestamp(), 'winner': winner,
                                              'reason': reason, 'seconds': seconds}, plugin_id='wagers')

    def _resolve(self, bet, now):
        stamp, until = now.timestamp(), bet['until_at']
        task = self._task(bet)
        if bet['kind'] != 'no_game' and task is None:
            self._settle(bet, now, 'void', 'tracked deadline or binding changed')
            return
        if bet['kind'] == 'finish':
            if task.done:
                if task.actual is None or not bet['accepted'] <= task.actual <= stamp:
                    self._settle(bet, now, 'void', 'completion timestamp unavailable')
                else:
                    won = task.actual <= until
                    self._settle(bet, now, 'me' if won else 'friday', 'deadline completion timestamp')
            elif stamp >= until:
                self._settle(bet, now, 'friday', 'deadline remained unmarked at the line')
            return
        end = min(stamp, until)
        if end <= bet['accepted']:
            return
        try:
            rows = self.activity(bet['accepted'], end)
        except (OSError, ValueError, sqlite3.Error):
            rows = []
        won, seconds = evidence.activity_result(bet['kind'], task.target if task else None, rows,
                                                bet['accepted'], end, bet['focus_seconds'])
        missing = 'activity coverage incomplete'
        if bet['file_before'] and won is not True:
            before = json.loads(bet['file_before'])
            after = self.file_stamp(task.target) if self.activity_on() else None
            if evidence.changed_while_focused(task.target, before, after, rows, bet['accepted'], end):
                self._settle(bet, now, 'me', 'linked file changed while focused')
                return
            if after is None or before[0] != after[0] or not before[-1] <= after[-1] <= until * 1_000_000_000:
                won = None
                missing = 'linked file evidence incomplete'
        positive_event = (won is True and bet['kind'] == 'start') or (won is False and bet['kind'] == 'no_game')
        if positive_event:
            self._settle(bet, now, 'me' if won else 'friday', 'recorded foreground event', seconds)
        elif stamp >= until + self.rules.resolution_grace_seconds:
            if won is None:
                self._settle(bet, now, 'void', missing)
            else:
                self._settle(bet, now, 'me' if won else 'friday', 'continuous recorded foreground coverage', seconds)

    def _react(self, now):
        result = self.ledger.result_notice(now, self.rules.result_hours)
        if result is None or self._policy_ready():
            return False
        ident = result['wager_id']
        winner = result['winner']
        playful = self.current_mood() in self.rules.playful_moods
        if winner == 'me':
            text = 'You got me. Nicely played.' if playful else 'That point is yours. Well done.'
        else:
            text = 'One point for me. I’ll enjoy my tiny victory.' if playful else 'That round goes to me.'
        if not self.ledger.claim_reaction(ident, now, self.rules.result_retry_seconds):
            return False
        if self._moment(f'wagers.result.{ident}', text,
                        f'Wager {ident} settled with {winner} winning from objective evidence. Playful mood {playful}.'):
            self.ledger.announced(ident)
        return True

    def decide(self, ident, accept, *, latest=False, proposal=None) -> tuple[bool, str]:
        with self.lock:
            now = self.store.clock.now()
            if not self.enabled():
                return False, 'Wagers are off.'
            opened = self.ledger.open()
            if opened is None or opened['id'] != ident or opened['state'] != 'offered':
                return False, 'That wager offer is no longer open.'
            file_before = None
            if accept:
                if self._policy_ready():
                    return False, 'Wager permission is unavailable.'
                if opened['kind'] != 'no_game':
                    self._refresh(now)
                    task = self._task(opened)
                    if task is None or task.done:
                        return False, 'The tracked deadline changed before acceptance.'
                catalog = self.forfeits()
                stake = catalog.get(opened['stake'])
                if stake is None or stake.revision() != opened['revision']:
                    return False, 'The offered forfeit changed.'
                if opened['kind'] != 'finish' and not self.activity_on():
                    return False, 'Activity logging is paused.'
                if opened['kind'] == 'start' and task.target[0] == 'file':
                    file_before = self.file_stamp(task.target)
                    if file_before is None:
                        return False, 'The linked file is unavailable for this wager.'
            shown = self.ledger.shown(ident, latest=latest)
            if not self.ledger.reply(ident, now, accept, proposal=proposal, latest=latest, file_before=file_before):
                return False, 'That offer needs a current, visible Island notice.'
            if shown is not None and self.policy.etiquette is not None:
                self.policy.etiquette.feedback(shown, 'accepted' if accept else 'dismissed')
            self.bus.publish(EventName.SUGGESTION_FEEDBACK, SuggestionFeedback(accept), plugin_id='wagers')
            self.bus.publish('wagers.reply', {'bet': ident, 'at': now.timestamp(), 'accepted': accept}, plugin_id='wagers')
            return True, 'Bet accepted.' if accept else 'Pass recorded. I’ll wait longer before another offer.'

    def view(self, *, presented_only=False):
        with self.lock:
            if not self.enabled():
                return None
            now = self.store.clock.now()
            bet = self.ledger.open()
            opened = None
            if bet and (bet['state'] == 'active' or (bet['expires'] > now.timestamp() and self.ledger.shown(bet['id']))):
                try:
                    stake = self.forfeits().get(bet['stake'])
                except (ValueError, OSError):
                    stake = None
                opened = {'id': bet['id'], 'state': bet['state'], 'terms': self._terms(
                    bet['kind'], self._task(bet), bet['until_at'], now, bet['focus_seconds']),
                    'forfeit': stake.label if stake and stake.revision() == bet['revision'] else 'Waived',
                    'probability': bet['probability']}
            score, streak, last, collect = self.ledger.snapshot(presented_only=presented_only)
            return {'me': score['me'], 'friday': score['friday'], 'streak': streak, 'open': opened,
                    'last': {'winner': last['winner'], 'reason': last['reason']} if last else None, 'collect': collect}

    async def run(self):
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (FridayError, OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                logger.debug('Wager evaluation unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.rules.tick_seconds)


def bind(job: Wagers | None):
    global _live
    _live = job


def prepare(policy, odds):
    if policy is None or not policy.settings.sensors.wagers:
        return None
    try:
        return Wagers(policy, odds)
    except (OSError, ValueError, TypeError, sqlite3.Error) as error:
        logger.warning('Wagers unavailable (%s)', type(error).__name__)
        return None


def local():
    from services.mind.routine import local as routine_local

    return routine_local()


def match(text: str) -> str:
    value = ' '.join(text.strip(' .!?/').casefold().split()).removeprefix('friday ')
    return value if value in {'wagers', 'wagers off', 'wagers on', 'why wager'} else ''


def view():
    job = _live
    if job is not None and local():
        try:
            return job.view(presented_only=True)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.debug('Wager card unavailable (%s)', type(error).__name__)
    return None


def presentation(proposal: int) -> int | None:
    job = _live
    return job.ledger.proposal_offer(proposal) if job is not None else None


def feedback(proposal: int, outcome: str) -> tuple[bool, str] | None:
    job = _live
    if job is None or outcome not in {'accepted', 'dismissed'} or not local():
        return None
    ident = job.ledger.proposal_offer(proposal)
    if ident is not None:
        return _apply(job, 'wager_accept' if outcome == 'accepted' else 'wager_decline', ident, proposal=proposal)


def _apply(job: Wagers, name: str, ident: int, *, proposal=None) -> tuple[bool, str]:
    try:
        if name == 'wager_collect':
            line = job.ledger.collect(ident, job.store.clock.now(), job.forfeits())
            return (True, line) if line is not None else (False, 'That forfeit is already closed.')
        return job.decide(ident, name == 'wager_accept', proposal=proposal)
    except (FridayError, OSError, ValueError, sqlite3.Error) as error:
        logger.debug('Wager action unavailable (%s)', type(error).__name__)
        return False, 'Wager history or schedule is unavailable.'


def action(name: str, value: str) -> tuple[bool, str]:
    job = _live
    if job is None or not local() or not job.enabled():
        return False, DISABLED
    if len(value) > 16 or not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**53:
        return False, 'Choose the current wager ID.'
    return _apply(job, name, int(value))


def _command(text: str) -> tuple[bool, str] | None:
    explicit = match(text)
    if not local():
        return (False, LOCAL_ONLY) if explicit else None
    job = _live
    if explicit == 'wagers off':
        if job is not None:
            with job.lock:
                job.ledger.stop(job.store.clock.now())
        else:
            from core.state_store import StateStore
            from services.mind.cognition import cognition

            store = StateStore(cognition.path)
            store.set('sensors', Sensor.WAGERS, False)
        return True, 'Wagers are off.'
    if job is None:
        return (False, DISABLED) if explicit else None
    if explicit == 'wagers on':
        with job.lock:
            job.store.set('sensors', Sensor.WAGERS, True)
            job.next_search = float('-inf')
        return True, 'Wagers are on.'
    if not job.enabled():
        return (False, 'Wagers are paused. Use wagers on to resume.') if explicit else None
    words = text.strip(' .!?').casefold()
    last = job.ledger.last() if explicit == 'why wager' else None
    if explicit == 'why wager':
        if last is None:
            return True, 'No wager decisions yet.'
        state, data = last
        if state == 'withheld' and (filters := job.ledger.filters(data['bet'])):
            data['reason'] = filters
        details = ', '.join(f'{key.replace("_", " ")} {value}' for key, value in data.items())
        return True, f'Last wager decision was {state}. {details}'
    if explicit == 'wagers':
        state = job.view()
        if state is None:
            return False, 'Wagers are off.'
        opened = state['open']
        return True, f"You {state['me']} · FRIDAY {state['friday']}." + (f" {opened['terms']}" if opened else '')
    if words not in {'bet', 'no'}:
        return None
    opened = job.ledger.open()
    if not opened or opened['state'] != 'offered' or not job.ledger.shown(opened['id'], latest=True):
        return None
    from services.automation.intent import is_awaiting_confirmation
    from services.browser.service import automation
    from services.computer.agent import computer_agent
    from services.mind.coaching_commands import pending

    if is_awaiting_confirmation() or pending() or computer_agent.session is not None or automation.status().awaiting_reply:
        return None
    return job.decide(opened['id'], words == 'bet', latest=True)


async def command(text: str) -> tuple[bool, str] | None:
    if not match(text) and text.strip(' .!?').casefold() not in {'bet', 'no'}:
        return None
    try:
        return await asyncio.to_thread(_command, text)
    except (FridayError, OSError, ValueError, sqlite3.Error) as error:
        logger.debug('Wager command unavailable (%s)', type(error).__name__)
        return False, 'Wager history or schedule is unavailable.'
