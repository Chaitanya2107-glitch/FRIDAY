"""Authenticated Island requests reuse the full FRIDAY runtime and its policies."""
from contextlib import contextmanager
import asyncio
import logging
import secrets
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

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


class FridayRuntime:
    def __init__(self, *, moments: 'MomentPolicy | None' = None):
        self.command_lock = asyncio.Lock()
        self.keyboards = {}
        self.epoch = secrets.token_hex(12)
        self.moments = moments
        self.demo = None
        if moments is not None and moments.settings.demo.enabled:
            from services.mind.moments import Demo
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

    async def action(self, action, value=''):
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
            return {'backend': True, 'epoch': self.epoch,
                    'display_suppressed': await asyncio.to_thread(suppressed),
                    'computer': computer,
                    'presence': presence,
                    'body': await body.body(since=body_state.last_id()), 'system': (await asyncio.to_thread(system.get_runtime_status)).model_dump(),
                    'desktop': desktop.snapshot(), 'automation': automation,
                    'provider': config.ACTIVE_PROVIDER, **display}

    async def history(self):
        from interfaces.api.routes.chat import get_history
        with local_turn():
            items = await get_history(limit=6)
            return {'items': [{'role': row['role'], 'content': row['content'][:1800]} for row in items]}
