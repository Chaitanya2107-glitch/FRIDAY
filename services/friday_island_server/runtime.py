"""Authenticated Island requests reuse the full FRIDAY runtime and its policies."""
from contextlib import contextmanager
import asyncio
import logging
import secrets
import sqlite3
import time
from typing import TYPE_CHECKING

from core.alive_events import Sensor
from services.mind import milestones, wagers

if TYPE_CHECKING:
    from .desk_pet import DeskPet
    from services.mind.body_double import BodyDouble
    from services.mind.moments import MomentCandidate, MomentPolicy
    from services.mind.tell_sensor import TellSensor
    from services.mind.world_state import World

logger = logging.getLogger(__name__)


def presence_summary():
    """Authenticated display projection only; physical place/device never enter AI context."""
    try:
        from services.presence.engine import current
        state = current()
        return {key: state.get(key) for key in ('state', 'reason', 'confidence', 'since', 'data_available')}
    except Exception:
        return dict(state='away', reason='Presence estimate unavailable.', confidence=0, since=0, data_available=False)


@contextmanager
def local_turn():
    from services.automation.intent import remote_request, telegram_owner, skip_confirmation
    from services.screen_watch.commands import local_request
    tokens = [(var, var.set(value)) for var, value in
              [(remote_request, False), (telegram_owner, False),
               (skip_confirmation, False), (local_request, True)]]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


class Demo:
    def __init__(self, policy: 'MomentPolicy'):
        self.policy, self.store = policy, policy.store

    def tick(self) -> 'MomentCandidate | None':
        from services.mind.moments import MomentCandidate

        settings = self.policy.settings.demo
        if not settings.enabled:
            return None
        stamp = self.store.clock.now().timestamp()
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            due = self.store.get('demo', 'next_proposal_at', db=db)
            if due is None or stamp >= due:
                self.store.set('demo', 'next_proposal_at', stamp + settings.interval_minutes * 60, db=db)
            if due is None or stamp < due:
                return None
        return self.policy.submit(MomentCandidate(
            feature='demo', text_or_action='The offline moments demo reached Island.', urgency=0,
            intimacy_level=0, mood_tags=(), cooldown_key='demo', explanation='The configured demo interval elapsed.',
        ))


def island_policy(*, store=None, bus=None, settings=None) -> 'MomentPolicy':
    from core.alive_config import load_settings
    from core.state_store import StateStore
    from services.desktop_visibility import suppressed
    from services.event_bus import event_bus
    from services.mind.care_safeguard import active as care_paused
    from services.mind.cognition import cognition
    from services.mind.moments import MomentPolicy
    from services.mind.speech_budget import budget
    from services.quiet_mode import suppresses
    from . import events

    def publish(kind, text, stamp, **metadata):
        if suppresses() or suppressed() or care_paused(stamp):
            return False
        return events.publish(kind, text, transient=True, at=stamp, require_listener=True, **metadata)

    def present(proposal, level, text, stamp, expires_at):
        return publish('moment', text, stamp, proposal_id=proposal, level=level, expires_at=expires_at)

    def present_push(proposal, level, text, stamp, expires_at):
        return publish('moment', text, stamp, proposal_id=proposal, level=level or 2, expires_at=expires_at,
                       push=True, etiquette=bool(level))

    def present_local(feature, proposal, level, text, stamp, expires_at):
        if feature == Sensor.LANDMARKS:
            text = ''  # Resolve the extract only when building an authenticated Island frame.
        if level:
            return publish('moment', text, stamp, proposal_id=proposal, level=level, expires_at=expires_at, **{feature: True})
        return publish('notification', text, stamp, proposal_id=proposal, **{feature: True})

    config = settings if settings is not None else load_settings()
    local_store = store if store is not None else StateStore(cognition.path)
    return MomentPolicy(local_store, bus if bus is not None else event_bus, config,
                        deliver=lambda text, stamp: publish('notification', text, stamp),
                        ready=events.live_connected, speech=budget if store is None else None,
                        present=present, present_push=present_push, present_local=present_local)


class FridayRuntime:
    def __init__(self, *, moments: 'MomentPolicy | None' = None, desk_pet: 'DeskPet | None' = None,
                 tells: 'TellSensor | None' = None, body_double: 'BodyDouble | None' = None, world: 'World | None' = None):
        self.command_lock = asyncio.Lock()
        self.keyboards = {}
        self.epoch = secrets.token_hex(12)
        self.moments = moments
        self.desk_pet = desk_pet
        self.tells = tells
        self.body_double = body_double
        self.world = world
        self.demo = None
        if moments is not None and moments.settings.demo.enabled:
            self.demo = Demo(moments)

    def pending(self):
        from services.automation.intent import is_awaiting_confirmation
        with local_turn():
            return is_awaiting_confirmation()

    async def command(self, text, owner, target=None):
        from interfaces.api.routes import chat
        from services.friday_island_server.desktop_link import desktop
        async with self.command_lock:
            with local_turn():
                state = desktop.snapshot()
                command_id = None
                try:
                    if state.get('connected'):
                        command_id = desktop.enqueue('typed', text)
                        deadline = time.monotonic() + 3
                        while not desktop.acknowledged(command_id):
                            if time.monotonic() >= deadline:
                                raise ValueError('Desktop did not confirm readiness. The assistant command was not run.')
                            await asyncio.sleep(.025)
                        state = desktop.snapshot()
                    if state.get('listening'):
                        from interfaces.api.routes.voice import stop_listening
                        await stop_listening(discard=True)
                    from .focus import prepare_request
                    await prepare_request(text, target)
                    result = await chat.chat(chat.ChatRequest(message=text,
                        provider=state.get('provider'),
                        speak=bool(state.get('speak_typed') or state.get('conversation'))))
                finally:
                    if command_id:
                        desktop.cancel_pending(command_id)
                    try:
                        if command_id and desktop.snapshot().get('connected'):
                            desktop.enqueue('typed_done')
                    except ValueError:
                        pass  # Completion signalling must not mask an already executed command.
                data = result.model_dump()
                steps = data.pop('keyboard', [])
                data.update(text=result.response, ok=result.action_success is not False)
                if steps:
                    data['private'] = True  # Typing requests must not enter the Island transcript.
                    if not target or not target.get('hwnd') or not target.get('pid'):
                        data.update(ok=False, text='Typing requires the original desktop window. Summon Island with a hotkey and try again.')
                    else:
                        token = secrets.token_hex(24)
                        self.keyboards = {key: value for key, value in self.keyboards.items() if value['expires'] > time.monotonic()}
                        if len(self.keyboards) >= 16:
                            raise ValueError('Too many pending typing results')
                        self.keyboards[token] = dict(owner=owner, target=target, steps=steps, expires=time.monotonic() + 30)
                        data['keyboard_token'] = token
                return data

    async def apply_keyboard(self, token, owner):
        item = self.keyboards.get(token)
        if not item or item['owner'] is not owner:
            raise ValueError('Typing result expired or belongs to another connection')
        self.keyboards.pop(token)
        if item['expires'] < time.monotonic():
            raise ValueError('Typing result expired; repeat the command')
        from services.automation import keyboard
        await asyncio.to_thread(self._type, item, keyboard.run_steps)
        return {'ok': True, 'text': 'Typed into your original window.'}

    @staticmethod
    def _type(item, run):
        import win32gui
        import win32process
        import psutil
        target = item['target']
        hwnd = win32gui.GetForegroundWindow()
        pid = win32process.GetWindowThreadProcessId(hwnd)[1] if hwnd else 0
        if hwnd != target['hwnd'] or pid != target['pid'] or psutil.Process(pid).create_time() > item['target']['captured_at']:
            raise ValueError('Your active window changed. No text was typed.')
        run(item['steps'])

    def disconnect(self, owner):
        self.keyboards = {key: item for key, item in self.keyboards.items() if item['owner'] is not owner}
        if self.tells is not None:
            self.tells.heartbeat(owner, False)

    async def action(self, action, value=''):
        if action in {'alive_settings', 'alive_save', 'moment_history'}:
            if self.moments is None:
                return {'ok': False, 'text': 'Alive settings and decisions are unavailable.'}
            if action == 'moment_history':
                from services.mind.moment_history import parse_limit, recent

                decisions = await asyncio.to_thread(recent, parse_limit(value), self.moments.store)
                return {'ok': True, 'decisions': decisions}
            if action == 'alive_save':
                prefs = await asyncio.to_thread(self.moments.save_preferences, value)
            else:
                prefs = await asyncio.to_thread(self.moments.preferences)
            return {'ok': True, 'preferences': prefs.model_dump()}
        if action in ('milestone_wrapped', 'milestone_export', 'milestone_switch', 'milestone_launch'):
            return await asyncio.to_thread(milestones.action, action, value)
        if action in ('world_settings', 'world_city', 'world_weather', 'world_notices'):
            if self.world is not None:
                try:
                    return await asyncio.to_thread(self.world.control, action, value)
                except (OSError, ValueError, sqlite3.Error) as error:
                    logger.debug('World setting unavailable (%s)', type(error).__name__)
            return {'ok': False, 'text': 'World settings are unavailable.'}
        if action in ('wager_accept', 'wager_decline', 'wager_collect'):
            with local_turn():
                ok, message = await asyncio.to_thread(wagers.action, action, value)
            return {'ok': ok, 'text': message}
        if action == 'moment_feedback':
            proposal, separator, outcome = value.partition(':')
            if (not separator or not proposal.isascii() or not proposal.isdecimal()
                    or len(proposal) > 19 or not 0 < int(proposal) < 2**63):
                raise ValueError('Invalid moment feedback')
            policy = self.moments.etiquette if self.moments is not None else None
            with local_turn():
                wager_reply = await asyncio.to_thread(wagers.feedback, int(proposal), outcome)
                if wager_reply is not None:
                    ok, message = wager_reply
                    return {'ok': ok, 'text': message}
                if self.moments is not None and self.moments.push is not None:
                    result = await asyncio.to_thread(self.moments.push.island_feedback, int(proposal), outcome)
                    if result is not None:
                        return {'ok': result}
                accepted = policy is not None and await asyncio.to_thread(policy.feedback, int(proposal), outcome)
                if accepted and self.moments.push is not None:
                    try:
                        await asyncio.to_thread(self.moments.push.reconcile)
                    except (OSError, ValueError, sqlite3.Error) as error:
                        logger.debug('Push presentation reconciliation unavailable (%s)', type(error).__name__)
            return {'ok': accepted}
        from .desktop_link import desktop
        from services.mind.cognition import cognition
        with local_turn(), cognition.operation('feature_request', 'island', 'Local Island control') as operation:
            if action == 'local_ready':
                from services.mind.coaching_commands import pending as coaching_pending
                from services.computer.agent import computer_agent
                from interfaces.api.routes.chat import automation_status
                task = await automation_status()
                blocked = (self.command_lock.locked() or self.pending() or coaching_pending()
                           or computer_agent.session is not None or task.get('awaiting_reply', False))
                operation.finish('completed')
                return {'ok': True, 'pending': bool(blocked)}
            elif action == 'speech_stop':
                from services.voice.tts import tts
                tts.stop()
            elif action == 'voice_stop':
                from interfaces.api.routes.voice import stop_listening
                await stop_listening(discard=False)
            elif action == 'automation_stop':
                from services.browser.service import automation
                from services.computer.agent import computer_agent
                from services.automation.intent import cancel_pending_confirmation
                from core.config import config
                await automation.handle('browser stop', config.ACTIVE_PROVIDER)
                computer_agent.cancel()
                cancel_pending_confirmation()
            elif action == 'history_clear':
                from interfaces.api.routes.chat import clear_history
                async with self.command_lock:
                    await clear_history()
            elif action == 'provider':
                if value not in {'', 'openrouter', 'anthropic', 'openai', 'ollama'}:
                    raise ValueError('Unknown provider')
                desktop.enqueue(action, value)
            elif action == 'notification':
                from urllib.parse import urlsplit, parse_qs
                from services.proactive.buttons import respond
                url = urlsplit(value)
                query = parse_qs(url.query)
                if url.scheme != 'friday' or set(query) != {'token', 'answer'}:
                    raise ValueError('Invalid notification action')
                reply = await asyncio.to_thread(respond, query['token'][0], query['answer'][0])
                operation.finish('completed')
                return {'ok': True, 'text': reply}
            else:
                desktop.enqueue(action, value)
            operation.finish('completed')
        return {'ok': True, 'text': 'Requested. Live status shows the resulting state.'}

    async def snapshot(self, since=None):
        from interfaces.api.routes import body, chat, system
        from .desktop_link import desktop
        from .events import snapshot
        from core.config import config
        from services import body_state
        from services.desktop_visibility import suppressed
        from services.computer.agent import computer_agent
        from services.mind.emotion import local_inner_weather
        from services.plugin_runtime import current_manager
        from services.quiet_mode import enabled as quiet
        with local_turn():
            automation = await chat.automation_status()
            automation['response'] = automation.get('response', '')[:12000]
            session = computer_agent.session
            computer = {'active': computer_agent._busy or session is not None,
                        'planning': computer_agent._busy,
                        'awaiting': bool(session and session.pending and session.expires > time.monotonic()),
                        'steps': session.steps if session else 0}
            presence = await asyncio.to_thread(presence_summary)
            # The first frame establishes a cursor, so a new connection can see the next notice.
            if self.demo is not None and since is not None:
                try:
                    await asyncio.to_thread(self.demo.tick)
                except Exception as error:
                    logger.warning('Island moment demo unavailable (%s)', type(error).__name__)
            display = snapshot(since, now=self.moments.store.clock.now().timestamp() if self.moments else None)
            if any(row['kind'] == 'moment' or row.get('dream') or row.get('odds') for row in display['events']):
                async def enabled(sensor):
                    return self.moments is not None and await asyncio.to_thread(self.moments.bus.sensor_enabled, sensor)

                etiquette, push, dream, odds, routine, wagering, world, celebrating = await asyncio.gather(
                    enabled(Sensor.ETIQUETTE), enabled(Sensor.PUSH), enabled(Sensor.DREAM), enabled(Sensor.ODDS),
                    enabled(Sensor.ROUTINE), enabled(Sensor.WAGERS), enabled(Sensor.WORLD_STATE), enabled(Sensor.MILESTONES),
                )
                display['events'] = [row for row in display['events'] if (not row.get('dream') or dream)
                                     and (not row.get('odds') or odds)
                                     and (not row.get('routine') or routine and etiquette)
                                     and (not row.get('wagers') or wagering and etiquette)
                                     and (not row.get('world_state') or self.world is not None and world and etiquette)
                                     and (not row.get('milestones') or celebrating and etiquette)
                                     and (row['kind'] != 'moment' or
                                          (not row.get('push') or push) and (not row.get('etiquette', True) or etiquette))]
                for row in display['events']:
                    if row.get('wagers'):
                        row['wager_offer'] = await asyncio.to_thread(wagers.presentation, row['proposal_id']) is not None
                    if row.get('milestones') and self.moments is not None:
                        row['milestone_major'] = await asyncio.to_thread(milestones.major_notice, self.moments.store, row['proposal_id'])
            weather = local_inner_weather()
            display_suppressed = await asyncio.to_thread(suppressed)
            if display_suppressed:
                display['events'] = [row for row in display['events'] if not (row.get('wagers') or row.get('world_state') or row.get('milestones'))]
            visuals = None
            if weather is not None:
                manager = current_manager()
                mood_plugin = manager.get_service('mood') if manager is not None else None
                allowed = getattr(mood_plugin, 'allows_idle_expression', lambda: not quiet())
                if await asyncio.to_thread(allowed):
                    visuals = weather.payload()
                    if visuals and visuals.get('residue_episode') is not None and not display_suppressed:
                        try:
                            await asyncio.to_thread(weather.residue.mark_shown, visuals['residue_episode'])
                        except (OSError, ValueError, sqlite3.Error) as error:
                            logger.debug('Residue display receipt unavailable (%s)', type(error).__name__)
            state = {'backend': True, 'epoch': self.epoch,
                    'inner_weather': visuals,
                    'desk_pet': self.desk_pet.view if self.desk_pet is not None else None,
                    'body_double': (await asyncio.to_thread(self.body_double.view)
                                    if self.body_double is not None and not display_suppressed else None),
                    'wagers': await asyncio.to_thread(wagers.view) if not display_suppressed else None,
                    'world_state': self.world.view() if self.world is not None and not display_suppressed else None,
                    'display_suppressed': display_suppressed,
                    'computer': computer,
                    'presence': presence,
                    'body': await body.body(since=body_state.last_id()), 'system': (await asyncio.to_thread(system.get_runtime_status)).model_dump(),
                    'desktop': desktop.snapshot(), 'automation': automation,
                    'provider': config.ACTIVE_PROVIDER, **display,
                    **(await asyncio.to_thread(self.tells.status) if self.tells is not None else {})}
            if any(row.get('landmarks') for row in state['events']):
                from services.mind.landmarks import present

                for row in state['events']:
                    if row.get('landmarks'):
                        row['text'] = await asyncio.to_thread(present, self.moments, row['proposal_id'],
                                                              row.get('level', 0)) if self.moments else None
                state['events'] = [row for row in state['events'] if not row.get('landmarks') or row['text']]
            state['events'] = [row for row in state['events'] if not row.get('body_double') or
                               self.body_double is not None and await asyncio.to_thread(self.body_double.notice_visible, row['proposal_id'])]
            return state

    async def history(self):
        from interfaces.api.routes.chat import get_history
        with local_turn():
            items = await get_history(limit=6)
            return {'items': [{'role': row['role'], 'content': row['content'][:1800]} for row in items]}
