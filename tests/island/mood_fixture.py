"""Loopback mood bridge for isolated UI checks; never imported by FRIDAY."""
import asyncio
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, Header, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from core.state_store import StateStore
from services.event_bus import EventBus
from services.friday_island_server.config import load_config
from services.friday_island_server.http import create_router
from services.mind.inner_weather import InnerWeather, load_settings
from services.plugin_manager import PluginManager
from tools.mood_sim import SimClock


def main():
    config = load_config(Path(sys.argv[1]))
    temporary = tempfile.TemporaryDirectory(prefix='friday-mood-probe-')
    manager = PluginManager(ROOT / 'plugins', Path(temporary.name), bus=EventBus())
    discover = manager.discover
    manager.discover = lambda: {key: value for key, value in discover().items() if key in {'focus', 'mood'}}
    manager.scan()
    legacy = manager.get_service('mood')
    with legacy.lock:
        legacy.idle_seconds = lambda: None
        legacy.active = lambda: False
        legacy.receive({'topic': 'activity.idle_ended'})
    clock = SimClock(datetime(2026, 11, 18, 12, tzinfo=UTC))
    settings = load_settings()
    weather = InnerWeather(StateStore(Path(temporary.name) / 'cognition.db', clock=clock), manager.bus, settings)
    weather.tick()
    visuals = None
    pet_test = os.getenv('FRIDAY_TEST_DESK_PET')
    pet = ({'id': 1, 'pose': 'idle', 'display': 'on', 'cursor_follow': True, 'demo_gaze': False, 'expires_at': None}
           if pet_test == '1' else None)
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=['http://tauri.localhost', 'https://tauri.localhost', 'tauri://localhost'],
                       allow_methods=['GET', 'POST'], allow_headers=['X-Friday-Token', 'Content-Type'])
    app.include_router(create_router(lambda: manager, lambda: config))

    @app.post('/fixture/command')
    def command(payload: dict, x_friday_token: str = Header(default='')):
        if x_friday_token != config.connection.token:
            raise HTTPException(401)
        return manager.command(payload.get('text', '')) or {'ok': False, 'text': 'Unknown test command'}

    @app.post('/fixture/inner-weather')
    async def change_weather(payload: dict, x_friday_token: str = Header(default='')):
        nonlocal visuals
        if x_friday_token != config.connection.token:
            raise HTTPException(401)
        step = payload.get('step')
        if step not in ('show', 'brighten', 'hide'):
            raise HTTPException(422)
        if step == 'brighten':
            weather.record('praise')
            weather.record('praise')
            clock.value += timedelta(seconds=max(settings.publish_interval, settings.debounce_seconds))
            weather.tick(force=True)
        visuals = weather.payload() if step != 'hide' else None
        return {'inner_weather': visuals}

    @app.websocket('/')
    async def websocket(ws: WebSocket):
        await ws.accept()
        hello = await ws.receive_json()
        if hello.get('token') != config.connection.token:
            await ws.close()
            return
        async def send(kind, **data):
            await ws.send_json(dict(v=1, type=kind, **data))
        await send('handshake', id=hello['id'], ok=True)
        await send('status', integrated=False, plugin_api_port=config.connection.api_port)
        await send('plugin_list', plugins=[])
        sent = object()
        next_frame = 0.
        try:
            while True:
                current = visuals
                loop = asyncio.get_running_loop()
                if current != sent or (pet_test is not None and loop.time() >= next_frame):
                    await send('runtime_state', backend=True, epoch='fixture', last=0, events=[], provider='offline',
                               body={}, desktop={'connected': True}, system={'mode': {}, 'screen_watch': {}},
                               automation={'active': False}, inner_weather=current, desk_pet=pet)
                    sent = current
                    next_frame = loop.time() + 1
                try:
                    request = await asyncio.wait_for(ws.receive_json(), .25)
                except TimeoutError:
                    continue
                kind = request['type']
                if kind == 'command':
                    result = await asyncio.to_thread(manager.command, request['text'])
                    await send('command_result', id=request['id'], **(result or {'ok': False, 'text': 'Mood fixture command unavailable.'}))
                elif kind == 'plugin_widget':
                    await send('plugin_widget', id=request['id'], widget={'title': 'Fixture', 'text': ''})
                elif kind == 'desk_pet':
                    await send('desk_pet', id=request['id'], ok=pet is not None)
                    if pet is not None and request.get('value'):
                        await send('desk_pet_cursor', x=.5, y=.25)
                else:
                    await send(kind, id=request['id'], items=[], plugins=[])
        except Exception:
            pass
    try:
        uvicorn.run(app, host='127.0.0.1', port=config.connection.api_port, log_level='error', access_log=False)
    finally:
        manager.close()
        manager.bus.close()
        temporary.cleanup()


if __name__ == '__main__':
    main()
