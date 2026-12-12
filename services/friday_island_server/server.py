"""Versioned WebSocket bridge. Authentication precedes all data and actions."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from core.alive_events import Sensor
from services.activity import reconstruct
from services.mind import milestones, routine, wagers

from . import PROTOCOL_VERSION
from .config import load_config
from .engine import Engine
from .plugins import Registry

logger = logging.getLogger(__name__)
ORIGINS = ["tauri://localhost", "http://tauri.localhost", "https://tauri.localhost", "http://127.0.0.1:1420"]
transport_state = {'ready': False, 'port': None, 'error': ''}


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    hwnd: int = Field(ge=1, le=2**64 - 1)
    pid: int = Field(ge=1, le=2**32 - 1)
    captured_at: FiniteFloat = Field(gt=0)


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    v: Literal[1]
    type: Literal["handshake", "command", "suggestions", "plugin_list", "plugin_widget", "plugin_action", "status", "runtime_action", "history", "keyboard_apply", "projects", "desktop_tools", "desk_pet"]
    id: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=4000)
    token: str = Field(default="", max_length=128)
    plugin: str = Field(default="", max_length=64)
    action: str = Field(default='', max_length=32, pattern=r'^[a-z_]*$')
    item: str = Field(default='', max_length=64)
    value: str = Field(default='', max_length=160)
    revision: int | FiniteFloat | None = None
    target: Target | None = None


class Bridge:
    def __init__(self, path: Path | None = None, registry: Registry | None = None, engine: Engine | None = None, runtime=None):
        self.path = path.resolve() if path is not None else None
        self.registry = registry or Registry()
        self.engine = engine or Engine(self.registry)
        self.clients: set[ServerConnection] = set()
        self.runtime = runtime
        self.http_port = None
        from .tools import DesktopTools
        self.tools = DesktopTools()

    @staticmethod
    async def send(ws: ServerConnection, frame_type: str, id: str | None = None, **data):
        await ws.send(json.dumps({"v": PROTOCOL_VERSION, "type": frame_type, "id": id, **data}, ensure_ascii=False))

    async def updates(self, ws: ServerConnection, token):
        try:
            await self._updates(ws, token)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Island live state unavailable (%s)', type(error).__name__)
            await ws.close(1011, 'FRIDAY state unavailable; reconnect')
        finally:
            if self.runtime:
                from .events import listen
                listen(ws, False)

    async def _updates(self, ws: ServerConnection, token):
        cursor = None
        next_schedule, previous_schedule = 0, None
        while True:
            config = await asyncio.to_thread(load_config, self.path)
            if not hmac.compare_digest(token, config.connection.token):
                await ws.close(1008, 'Token changed; reconnect')
                return
            if time.monotonic() >= next_schedule:
                snippet = await asyncio.to_thread(self.registry.snippet)
                if snippet != previous_schedule:
                    await self.send(ws, "pill_snippet_update", **snippet)
                    previous_schedule = snippet
                next_schedule = time.monotonic() + 5
            if self.runtime:
                state = await self.runtime.snapshot(cursor)
                await self.send(ws, 'runtime_state', **state)
                from .events import cursor_ready, take_private
                if cursor is None:
                    cursor_ready(ws)
                cursor = state['last']
                for reply in take_private(ws):
                    if not state.get('display_suppressed'):
                        await self.send(ws, 'private_response', **reply)
            await asyncio.sleep(1 if self.runtime else 5)

    async def _desk_pet_cursor(self, ws, pet, anchor):
        try:
            await pet.stream_cursor(anchor, lambda payload: self.send(ws, 'desk_pet_cursor', **payload))
            await self.send(ws, 'desk_pet_cursor', paused=True)
        except ConnectionClosed:
            pass
        except (OSError, ValueError) as error:
            logger.warning('Desk pet cursor unavailable (%s)', type(error).__name__)

    async def command(self, ws, request, config):
        try:
            if await reconstruct.island_command(request.text, request.id, ws, self.send):
                return
            from .runtime import local_turn
            with local_turn():
                milestone_reply = await milestones.command(request.text)
                wager_reply = (await wagers.command(request.text)
                               if wagers.match(request.text) or ws not in self.tools.private_pending else None)
            if milestone_reply is not None:
                ok, message = milestone_reply
                await self.send(ws, 'command_result', request.id, text=message, ok=ok, private=True,
                                allow_speech=False, provider='local', model='milestones')
                return
            if wager_reply is not None:
                ok, message = wager_reply
                await self.send(ws, 'command_result', request.id, text=message, ok=ok, private=True,
                                allow_speech=False, provider='local', model='wagers')
                return
            if result := await routine.local_command(request.text):
                ok, message = result
                await self.send(ws, 'command_result', request.id, text=message, ok=ok, private=True,
                                allow_speech=False, provider='local', model='routine')
                return
            if self.runtime:
                await self.tools.outcome(ws, request.text)
            head = request.text.strip().split(maxsplit=1)
            if self.runtime and (not head or head[0].casefold() not in self.registry.commands
                                 or (head[0].casefold() == 'next' and len(head) > 1)
                                 or getattr(self.runtime, 'pending', lambda: False)()):
                result = await asyncio.wait_for(self.runtime.command(request.text, ws,
                    request.target.model_dump() if request.target else None), 120)
            else:
                if self.runtime:
                    from services.mind.cognition import cognition
                    with local_turn(), cognition.operation('feature_request', 'island', 'Local tracker command') as operation:
                        result = await asyncio.wait_for(self.engine.execute(request.text, config), 60)
                        operation.finish('completed' if result.get('ok') else 'failed')
                else:
                    result = await asyncio.wait_for(self.engine.execute(request.text, config), 60)
            if self.runtime:
                if result.get('private') and result.get('awaiting_reply'):
                    self.tools.private_pending.add(ws)
                else:
                    self.tools.private_pending.discard(ws)
            await self.send(ws, 'command_result', request.id, **result)
        except ConnectionClosed:
            pass
        except Exception as error:
            logger.warning('Island command failed (%s)', type(error).__name__)
            await self.send(ws, 'error', request.id, code='handler_failed', text='FRIDAY could not complete that command. It was not retried.')

    def api_port(self):
        if self.runtime:
            from core.config import config
            return config.API_PORT
        return self.http_port

    async def handle(self, ws: ServerConnection):
        if ws.remote_address[0] != "127.0.0.1" or len(self.clients) >= 8:
            await ws.close(1008, "Loopback only or connection limit")
            return
        self.clients.add(ws)
        ticker = None
        work = None
        gaze = None
        seen_ids = deque(maxlen=128)
        try:
            config = await asyncio.to_thread(load_config, self.path)
            try:
                first = Request.model_validate_json(await asyncio.wait_for(ws.recv(), 5))
                valid = first.type == "handshake" and hmac.compare_digest(first.token, config.connection.token)
            except (TimeoutError, ValidationError, TypeError):
                valid = False
            if not valid:
                await ws.close(1008, "Invalid handshake")
                return
            token = config.connection.token
            await self.send(ws, "handshake", first.id, ok=True)
            if self.runtime:
                from .events import listen
                listen(ws, True)
            await self.send(ws, "status", online=True, integrated=self.runtime is not None, plugin_api_port=self.api_port())
            await self.send(ws, "plugin_list", plugins=self.registry.manifests())
            ticker = asyncio.create_task(self.updates(ws, token))
            arrivals: deque[float] = deque()
            async for raw in ws:
                now = time.monotonic()
                while arrivals and arrivals[0] < now - 5:
                    arrivals.popleft()
                if len(arrivals) >= 40:
                    await ws.close(1008, "Rate limit")
                    break
                arrivals.append(now)
                request = None
                try:
                    request = Request.model_validate_json(raw)
                    config = await asyncio.to_thread(load_config, self.path)
                    if not hmac.compare_digest(config.connection.token, token):
                        await ws.close(1008, "Token changed; reconnect")
                        break
                    if request.id in seen_ids:
                        raise ValueError('Duplicate request ID')
                    seen_ids.append(request.id)
                    if request.type == "command":
                        if work and not work.done():
                            # The local privacy switch must stay usable during slow assistant work.
                            if (reconstruct.match(request.text) != reconstruct.Command('logging', 'off')
                                    and routine.match(request.text) != 'routine off'
                                    and wagers.match(request.text) != 'wagers off'
                                    and milestones.match(request.text) != 'milestones off'):
                                raise ValueError('A command is already running')
                            await self.command(ws, request, config)
                        else:
                            work = asyncio.create_task(self.command(ws, request, config))
                    elif request.type == 'desk_pet':
                        from .desk_pet import GazeAnchor

                        pet = getattr(self.runtime, 'desk_pet', None)
                        if request.action == 'demo' and not request.value:
                            ok = pet is not None and await asyncio.to_thread(pet.start_demo)
                        elif request.action == 'track':
                            anchor = GazeAnchor.model_validate_json(request.value) if request.value else None
                            if gaze is not None:
                                gaze.cancel()
                                await asyncio.gather(gaze, return_exceptions=True)
                                gaze = None
                            ok = anchor is None or (pet is not None and pet.cursor_allowed)
                            if ok and anchor is not None:
                                gaze = asyncio.create_task(self._desk_pet_cursor(ws, pet, anchor))
                        else:
                            raise ValueError('Invalid desk pet action')
                        await self.send(ws, 'desk_pet', request.id, ok=ok)
                    elif request.type in {'runtime_action', 'history', 'keyboard_apply', 'projects', 'desktop_tools'}:
                        if self.runtime is None:
                            raise ValueError('Full FRIDAY runtime required')
                        if request.type == 'desktop_tools':
                            if request.action in {'prediction_closed', 'prediction_sent'}:
                                await self.tools.outcome(ws, request.text if request.action == 'prediction_sent' else None)
                                result = {'ok': True}
                            else:
                                from .runtime import local_turn
                                with local_turn():
                                    if request.action in {'files_open', 'files_reveal'} and (await self.runtime.action('local_ready')).get('pending'):
                                        result = {'ok': False, 'text': 'Finish or cancel the pending FRIDAY request first.'}
                                    else:
                                        result = await self.tools.request(ws, request.action, request.item, request.value)
                        elif request.type == 'runtime_action':
                            if request.action == 'tells_visibility':
                                sensor = getattr(self.runtime, 'tells', None)
                                if request.value not in {'visible', 'hidden'}:
                                    raise ValueError('Invalid Tells visibility')
                                if sensor is not None:
                                    sensor.heartbeat(ws, request.value == 'visible')
                                result = {'ok': sensor is not None}
                            else:
                                result = await self.runtime.action(request.action, request.value)
                        elif request.type == 'history':
                            result = await self.runtime.history()
                        elif request.type == 'projects':
                            from .projects import catalog, import_profiles
                            result = await asyncio.to_thread(import_profiles if request.action == 'import' else catalog, config)
                        else:
                            result = await self.runtime.apply_keyboard(request.item, ws)
                        await self.send(ws, request.type, request.id, **result)
                    elif request.type == 'plugin_action':
                        plugin = self.registry.plugins.get(request.plugin)
                        handler = getattr(plugin, 'action', None)
                        if handler is None:
                            raise ValueError('Unknown plugin action')
                        if self.runtime:
                            from .runtime import local_turn
                            from services.mind.cognition import cognition
                            with local_turn(), cognition.operation('feature_request', 'island', 'Local tracker operation') as operation:
                                result = await asyncio.wait_for(handler(request.action, request.item, request.value, request.revision), 60)
                                operation.finish('completed' if result.get('ok') else 'failed')
                        else:
                            result = await asyncio.wait_for(handler(request.action, request.item, request.value, request.revision), 60)
                        await self.send(ws, 'command_result', request.id, **result)
                    elif request.type == "suggestions":
                        personal = await self.tools.suggestions(ws) if self.runtime and not request.text.strip() else []
                        await self.send(ws, "suggestions", request.id,
                                        items=(personal + await asyncio.to_thread(self.engine.suggestions, request.text, config))[:6])
                    elif request.type == "plugin_list":
                        await self.send(ws, "plugin_list", request.id, plugins=self.registry.manifests())
                    elif request.type == "plugin_widget":
                        plugin = self.registry.plugins.get(request.plugin)
                        if not plugin:
                            raise ValueError("Unknown plugin")
                        widget = await asyncio.to_thread(plugin.widget) if plugin.manifest.widget else {
                            "title": plugin.manifest.name, "text": ""}
                        await self.send(ws, "plugin_widget", request.id, plugin=request.plugin, widget=widget)
                    elif request.type == "status":
                        await self.send(ws, "status", request.id, online=True, integrated=self.runtime is not None, plugin_api_port=self.api_port())
                    else:
                        raise ValueError("Already authenticated")
                except (ValidationError, ValueError):
                    await self.send(ws, "error", request.id if request else None,
                                    code="invalid_request", text="Invalid protocol message.")
                except Exception as error:
                    # Never log the token, command text or owner data.
                    logger.warning("Island request failed (%s)", type(error).__name__)
                    await self.send(ws, "error", request.id if request else None,
                                    code="handler_failed", text="FRIDAY could not complete that command.")
        except ConnectionClosed:
            pass
        finally:
            if gaze is not None:
                gaze.cancel()
                await asyncio.gather(gaze, return_exceptions=True)
            if self.runtime:
                from .events import listen
                listen(ws, False)
            if work:
                # Disconnect never replays actions; let an already submitted action finish.
                await asyncio.gather(work, return_exceptions=True)
            self.tools.disconnect(ws)
            if self.runtime:
                self.runtime.disconnect(ws)
            if ticker:
                ticker.cancel()
                await asyncio.gather(ticker, return_exceptions=True)
            self.clients.discard(ws)

    async def run(self):
        from services import plugin_runtime
        manager = await asyncio.to_thread(plugin_runtime.start, asyncio.get_running_loop())
        config = await asyncio.to_thread(load_config, self.path)
        from .http import companion_app
        import uvicorn
        self.http_port = config.connection.api_port
        http = uvicorn.Server(uvicorn.Config(companion_app(manager, self.path), host='127.0.0.1',
                              port=self.http_port, access_log=False, log_level='warning'))
        http_task = None
        try:
            async with serve(self.handle, "127.0.0.1", config.connection.port, origins=ORIGINS,
                             process_request=check_host, max_size=16384, max_queue=16, compression=None):
                logger.info("Island bridge listening on 127.0.0.1:%d", config.connection.port)
                http_task = asyncio.create_task(http.serve())
                await asyncio.shield(http_task)
        finally:
            http.should_exit = True
            if http_task:
                try:
                    await asyncio.wait_for(http_task, 3)
                except (TimeoutError, asyncio.CancelledError):
                    http_task.cancel()
            await asyncio.to_thread(plugin_runtime.stop)


async def check_host(connection, request):
    from .http import allowed_host
    hosts = request.headers.get_all('Host')
    if len(hosts) != 1 or not allowed_host(hosts[0]):
        from http import HTTPStatus
        return connection.respond(HTTPStatus.BAD_REQUEST, 'Invalid localhost Host header\n')


async def run_integrated_bridge():
    from services.health.watchdog import watchdog

    await watchdog.supervise('bridge', _run_integrated_bridge)


async def _run_integrated_bridge():
    from .desk_pet import DeskPet
    from .runtime import FridayRuntime
    from services.automation import personality
    from services.event_bus import event_bus
    from services.health.watchdog import watchdog
    from services.mind import body_double, bond, dream, emotion, jokes, landmarks, odds, push, tells, world_state
    from services.mind.moments import island_policy
    from services.mind.tell_sensor import TellSensor

    try:
        moments = await asyncio.to_thread(island_policy)
    except (OSError, ValueError, sqlite3.Error) as error:
        event_bus.disable_foundation()
        logger.warning('Offline moments disabled (%s)', type(error).__name__)
        moments = None
    world = await asyncio.to_thread(world_state.prepare, moments)
    weather = pet = tell_sensor = dream_job = odds_job = landmark_job = None
    bond.bind(moments.bond if moments is not None else None)
    jokes.bind(moments.jokes if moments is not None else None)
    push.bind(moments)
    personality.bind_moments(moments)
    if moments is not None:
        try:
            if moments.bus.sensor_enabled(Sensor.DESK_PET):
                pet = await asyncio.to_thread(DeskPet, moments.store, moments.bus, moments.settings.desk_pet)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Desk pet startup unavailable (%s)', type(error).__name__)
        try:
            weather = await asyncio.to_thread(emotion.prepare_inner_weather, moments, world)
            emotion.inner_weather = weather
        except Exception as error:
            logger.warning('Inner Weather startup unavailable (%s)', type(error).__name__)
        try:
            if moments.settings.sensors.tells or await asyncio.to_thread(tells.has_data, moments.store):
                model = await asyncio.to_thread(tells.Tells, moments.store, moments.bus, moments.settings)
                tell_sensor = TellSensor(model)
                tells.bind(model)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Tells startup unavailable (%s)', type(error).__name__)
        try:
            if moments.settings.sensors.dream:
                dream_job = await asyncio.to_thread(dream.DreamJob, moments)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Dream startup unavailable (%s)', type(error).__name__)
        try:
            if moments.settings.sensors.odds:
                odds_job = await asyncio.to_thread(odds.Odds, moments.store, moments.bus, moments.settings.odds,
                                                  policy=moments)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Odds startup unavailable (%s)', type(error).__name__)
        try:
            if moments.settings.sensors.landmarks:
                landmark_job = await asyncio.to_thread(landmarks.Landmarks, moments.store, moments.bus,
                                                       moments.settings.landmarks, policy=moments)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning('Landmark startup unavailable (%s)', type(error).__name__)
    tell_task = asyncio.create_task(tell_sensor.run()) if tell_sensor is not None else None
    dream.bind(dream_job)
    dream_task = asyncio.create_task(dream_job.run()) if dream_job is not None else None
    odds.bind(odds_job)
    odds_task = asyncio.create_task(odds_job.run()) if odds_job is not None else None
    landmark_task = asyncio.create_task(landmark_job.run()) if landmark_job is not None else None
    double_job = await asyncio.to_thread(body_double.prepare, moments)
    body_double.bind(double_job)
    double_task = asyncio.create_task(double_job.run()) if double_job is not None else None
    routine_job = await asyncio.to_thread(routine.prepare, moments)
    routine.bind(routine_job)
    routine_task = asyncio.create_task(routine_job.run()) if routine_job is not None else None
    wager_job = await asyncio.to_thread(wagers.prepare, moments, odds_job)
    wagers.bind(wager_job)
    wager_task = asyncio.create_task(wager_job.run()) if wager_job is not None else None
    world_task = asyncio.create_task(world.run()) if world is not None else None
    milestone_job = await asyncio.to_thread(milestones.prepare, moments)
    milestones.bind(milestone_job)
    milestone_task = asyncio.create_task(milestone_job.run()) if milestone_job is not None else None
    try:
        runtime = FridayRuntime(moments=moments, desk_pet=pet, tells=tell_sensor, body_double=double_job, world=world)
        await _serve_integrated_bridge(Bridge(runtime=runtime), watchdog, weather)
    finally:
        tells.bind(None)
        push.bind(None)
        personality.bind_moments(None)
        dream.bind(None)
        odds.bind(None)
        routine.bind(None)
        wagers.bind(None)
        milestones.bind(None)
        body_double.bind(None)
        workers = [task for task in (tell_task, dream_task, odds_task, landmark_task, double_task, routine_task,
                                    wager_task, world_task, milestone_task)
                   if task is not None]
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if double_job is not None:
            await asyncio.to_thread(double_job.close)
        if pet is not None:
            await asyncio.to_thread(pet.close)
        emotion.stop_inner_weather(weather)
        bond.bind(None)
        jokes.bind(None)


async def _serve_integrated_bridge(bridge, watchdog, weather):
    migrated = False
    moments = bridge.runtime.moments
    while True:
        try:
            config = await asyncio.to_thread(load_config)
            async with serve(bridge.handle, '127.0.0.1', config.connection.port, origins=ORIGINS,
                             process_request=check_host, max_size=16384, max_queue=16, compression=None):
                if not migrated and config.projects:
                    from .projects import import_profiles
                    try:
                        await asyncio.to_thread(import_profiles, config)
                    except (ValueError, OSError) as error:
                        logger.warning('Project folders need review (%s)', type(error).__name__)
                    migrated = True
                transport_state.update(ready=True, port=config.connection.port, error='')
                while True:
                    watchdog.heartbeat('bridge')
                    if bridge.runtime.desk_pet is not None:
                        try:
                            await asyncio.to_thread(bridge.runtime.desk_pet.tick)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Desk pet state unavailable (%s)', type(error).__name__)
                    if moments is not None and moments.etiquette is not None:
                        try:
                            await asyncio.to_thread(moments.tick_etiquette)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Interruption etiquette tick unavailable (%s)', type(error).__name__)
                    if moments is not None:
                        from services.phone_signals.context import tick as tick_phone_context
                        try:
                            await asyncio.to_thread(tick_phone_context, moments)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Phone context tick unavailable (%s)', type(error).__name__)
                    if moments is not None and moments.bond is not None:
                        try:
                            await asyncio.to_thread(moments.bond.tick, moments)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Bond Ledger tick unavailable (%s)', type(error).__name__)
                    if moments is not None and moments.jokes is not None:
                        try:
                            await asyncio.to_thread(moments.jokes.tick)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Callback tick unavailable (%s)', type(error).__name__)
                    if moments is not None and moments.push is not None:
                        try:
                            await asyncio.to_thread(moments.push.tick)
                        except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                            logger.warning('Push feedback tick unavailable (%s)', type(error).__name__)
                    if weather is not None:
                        try:
                            await asyncio.to_thread(weather[0].tick)
                        except (OSError, ValueError, sqlite3.Error) as error:
                            logger.warning('Inner Weather tick unavailable (%s)', type(error).__name__)
                    await asyncio.sleep(1)
                    current = await asyncio.to_thread(load_config)
                    if current.connection.port != config.connection.port:
                        break
        except Exception as error:
            kind = type(error).__name__
            if transport_state['error'] != kind:
                logger.error('FRIDAY Island transport unavailable (%s)', kind)
            transport_state.update(error=kind)
            raise
        finally:
            transport_state.update(ready=False)
