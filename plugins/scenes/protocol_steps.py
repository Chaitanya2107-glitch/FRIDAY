"""Finite protocol step grammar using the existing scene and device effects."""

from datetime import datetime
import re
from uuid import uuid4

from services.automation import autonomy
from services.automation.spoken_numbers import _number, normalize_command_numbers
from services.presence import phone, rules
from services.reminders.parser import parse_reminder

from . import actions
from .catalog import key
from .registry import Skipped

DESKTOP = {'open_app': 'open_app', 'close_app': 'close_app', 'set_volume': 'set_volume', 'mute': 'set_mute'}
BRIEFS = {
    "tomorrow's first class": 'first_class', "tomorrow's summary": 'tomorrow',
    'morning brief': 'morning', 'night brief': 'night',
}
_STEP_NAMES = {value: name for name, value in BRIEFS.items()}


def parse_step(text):
    text = text.strip().rstrip('.!?').replace('’', "'")
    if scene := re.fullmatch(r'(?:start )?(.+) (?:scene|mode)|start scene (.+)', text, re.I):
        return dict(type='start_scene', name=scene[1] or scene[2])
    if app := re.fullmatch(r'(open|close) (.+)', text, re.I):
        return dict(type=app[1].casefold() + '_app', name=app[2])
    if volume := re.fullmatch(r'(?:set )?volume (?:to )?(.+?)(?:\s*(?:%| percent))?', text, re.I):
        amount = volume[1]
        return dict(type='set_volume', percent=int(amount) if amount.isascii() and amount.isdigit() else _number(amount))
    if text.casefold() in {'mute', 'unmute'}:
        return dict(type='mute', on=text.casefold() == 'mute')
    if ringer := re.fullmatch(r'(?:set )?(?:the )?phone (?:ringer (?:to )?)?(silent|vibrate|normal)', text, re.I):
        return dict(type='phone_mode', ringer=ringer[1].casefold())
    if dnd := re.fullmatch(r'(?:set )?(?:the )?phone (?:dnd|do not disturb)(?: (?:to )?(on|off|priority|none|all))?', text, re.I):
        value = (dnd[1] or 'on').casefold()
        return dict(type='phone_mode', dnd={'on': 'none', 'off': 'all'}.get(value, value))
    if (brief := re.fullmatch(r'read (?:the )?(.+)', text, re.I)) and brief[1].casefold() in BRIEFS:
        return dict(type='read_briefing', kind=BRIEFS[brief[1].casefold()])
    if re.match(r'remind me\b', text, re.I):
        return dict(type='set_reminder', message=normalize_command_numbers(text))
    raise ValueError('Use a scene, app, volume, phone mode, briefing or reminder step.')


class ProtocolSteps:
    def __init__(self, engine):
        self.engine = engine
        self.registered = {
            'start_scene': self.start_scene, 'phone_mode': self.phone_mode,
            'read_briefing': self.read_briefing, 'set_reminder': self.set_reminder,
            **{name: self.desktop_step for name in DESKTOP},
        }

    def now(self):
        return datetime.fromtimestamp(self.engine.now())

    def validate(self, step):
        if not isinstance(step, dict) or not isinstance(step.get('type'), str) or step['type'] not in self.registered:
            raise ValueError('Invalid protocol action type.')
        kind = step['type']
        params = {k: v for k, v in step.items() if k != 'type'}
        if kind in DESKTOP:
            self.engine.registry.validate(step)
        elif kind == 'start_scene':
            actions.fields(params, ['name'])
            actions.text(params['name'], 160)
        elif kind == 'phone_mode':
            rules.action(step)
        elif kind == 'read_briefing':
            actions.fields(params, ['kind'])
            if params['kind'] not in _STEP_NAMES:
                raise ValueError('Choose a registered briefing.')
        elif kind == 'set_reminder':
            actions.fields(params, ['message'])
            actions.text(params['message'], 180)
            if not re.match(r'remind me\b', params['message'], re.I):
                raise ValueError('Use remind me with a time and task.')
            parse_reminder(params['message'], self.now())

    def describe(self, step):
        kind = step['type']
        if kind in DESKTOP:
            if kind in {'open_app', 'close_app'}:
                return f'{kind.split("_")[0].capitalize()} {step["name"]}.'
            return self.engine.registry.describe(step).split(';', 1)[0].rstrip('.') + '.'
        if kind == 'start_scene':
            return f'Start the {step["name"]} scene.'
        if kind == 'read_briefing':
            return f'Read {_STEP_NAMES[step["kind"]]}.'
        if kind == 'phone_mode':
            if 'dnd' in step:
                label = {'all': 'off', 'none': 'on', 'priority': 'priority only'}[step['dnd']]
                return f'Set phone Do Not Disturb to {label}.'
            return f'Set the phone ringer to {step["ringer"]}.'
        return step['message'][0].upper() + step['message'][1:].rstrip('.') + '.'

    def scene(self, step):
        return self.engine.catalog.get(step['name']) if step['type'] == 'start_scene' else None

    def skill(self, step):
        kind = step['type']
        return DESKTOP.get(kind, 'run_scene' if kind == 'start_scene' else kind)

    def hard_ask(self, step, scene=None):
        if self.skill(step) in autonomy.CONFIRM_ACTIONS or step['type'] in {'phone_mode', 'close_app'}:
            return True
        if scene is None:
            return False
        # Opaque and third-party scene actions can include a P0 effect.
        safe = self.engine.presence.actions.safe_scene_actions
        return any(action['type'] not in safe or action['type'] in autonomy.CONFIRM_ACTIONS
                   for action in self.engine.catalog.actions(scene))

    def level(self, step, scene):
        if self.hard_ask(step, scene) or scene and self.engine.requires_confirmation(scene):
            return autonomy.ASK
        return autonomy.action_level(self.skill(step))

    def apply(self, step, receipt, scene, target):
        self.validate(step)
        return self.registered[step['type']](step, receipt, scene, target)

    def start_scene(self, step, receipt, scene, target):
        if self.engine.needs_recovery:
            raise ValueError('Restore the previous scene before running this protocol.')
        identity = 'scenes:' + uuid4().hex
        receipt.add(dict(type='scene', id=identity))
        value = self.engine._apply(scene, identity=identity)
        if not value['ok']:
            raise ValueError(value['text'])
        if scene['confirm_first_run']:
            approved = self.engine.api.settings.get('approved_scenes', {})
            self.engine.api.settings.set('approved_scenes', {**approved, scene['key']: scene['hash']})
        return value['text']

    def phone_mode(self, step, receipt, scene, target):
        mode = 'dnd' if 'dnd' in step else 'ringer'
        token = dict(type='protocol_phone', mode=mode, owner=uuid4().hex, device=target)
        earlier = receipt.tokens
        receipt.add(token)
        try:
            identity = phone.send('mode', {mode: step[mode], 'owner': token['owner']}, expected_device=target)
        except ValueError:
            receipt.checkpoint(earlier)  # A rejected handset request was never queued.
            raise
        receipt.checkpoint([*earlier, {**token, 'id': identity}])
        return 'Phone mode requested.'

    def read_briefing(self, step, receipt, scene, target):
        service = self.engine.api.get_service('briefings')
        if not service:
            raise Skipped('Enable local briefings to read this step.')
        kind = step['kind']
        if kind == 'first_class':
            text = service.tomorrow_first_class()
        elif kind == 'tomorrow':
            text = service.tomorrow_summary()
        else:
            text = service.build(kind)
        from services.mind.speech_budget import budget, current, delivery_id
        speech_id = None
        if receipt.origin == 'automatic':
            if current(self.now())[2]:
                return text
            if delivery_id.get() is None:
                speech_id = budget.decide(self.now(), 'protocol_briefing', text,
                                          reason='A saved presence protocol includes a briefing.', public=False)
                if not speech_id:
                    return text
        try:
            self.engine.api.speak(text)
            receipt.add(dict(type='protocol_irreversible', note='A requested reading cannot be recalled after playback.'))
        except Exception:
            budget.finish(speech_id, False)
            raise
        budget.finish(speech_id, True)
        return text

    def set_reminder(self, step, receipt, scene, target):
        from services.reminders.parser import describe_due
        from services.reminders.service import reminders
        now = self.now()
        message, due = parse_reminder(step['message'], now)
        earlier = receipt.tokens
        with autonomy.capture_step('set_reminder', lambda tokens: receipt.checkpoint([*earlier, *tokens])):
            reminders._schedule(message, due.timestamp(), now.timestamp())
        return f'Reminder set for {describe_due(due, now)}.'

    def desktop_step(self, step, receipt, scene, target):
        kind = step['type']
        provider, params = self.engine.registry.validate(step)
        earlier = receipt.tokens
        if kind in {'set_volume', 'mute'}:
            previous = provider.prepare(params)
            if kind == 'set_volume':
                after = {**previous, 'scalar': params['percent'] / 100, 'mute': not params['percent'] and previous['mute']}
            else:
                after = {**previous, 'mute': params['on']}
            receipt.add(dict(type='protocol_audio', previous=previous, after=after))
            provider.do(params)
        else:
            receipt.add(dict(type='protocol_irreversible', note='An app change could not be safely reversed.'))
            if kind == 'open_app':
                with autonomy.capture_step(kind, lambda tokens: receipt.checkpoint([*earlier, *tokens])):
                    provider.do(params)
            else:
                provider.do(params)
        if kind == 'set_volume':
            return f'Volume set to {params["percent"]}%.'
        if kind == 'mute':
            return 'Audio muted.' if params['on'] else 'Audio unmuted.'
        return f'{"Opening" if kind == "open_app" else "Closing"} {params["name"]}.'

    def restore_audio(self, token):
        with self.engine.lock:
            self.engine.ensure_active()
            live = self.engine.desktop.audio_snapshot()
            after = token['after']
            if (live['device'] != after['device'] or live['mute'] != after['mute']
                    or abs(live['scalar'] - after['scalar']) > .005):
                return 'Audio changed later. I kept its current settings.'
            self.engine.desktop.restore_audio(token['previous'])
            return 'Restored protocol audio.'
