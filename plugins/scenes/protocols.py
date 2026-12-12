"""Owner-reviewed definitions and ordered continuations for named protocols."""

import json
import re

from core.logger import logger
from services import quiet_mode, settings_store
from services.automation import autonomy
from services.automation.command_words import normalize_command, strip_leading_filler
from services.mind import signature, wording
from services.presence import phone
from services.presence.rules import digest
from services.remote.context import origin_scope, remote_origin

from .engine import result
from .protocol_steps import ProtocolSteps, parse_step

_CHANGE = re.compile(r'(?:(?:make|create)(?: a)? protocol (?:called|named)|(?P<edit>edit) protocol) '
                     r'(?P<name>.+?)(?::\s*|\s+to\s+)(?P<steps>.+)', re.I)
_DELETE = re.compile(r'(?:delete|remove) protocol (.+)', re.I)
_RUN = re.compile(r'(?:run|start) (?:the )?protocol (.+)', re.I)
_SHORT_RUN = re.compile(r'run (.+)', re.I)
_DETAIL = re.compile(r'what does (?:the )?(?:protocol )?(.+?) do', re.I)
_LIST = re.compile(r'(?:list|show) (?:my )?protocols', re.I)
EXPLICIT = (r'(?s:(?:make|create)(?: a)? protocol\b.*|(?:edit|delete|remove|run|start) (?:the )?protocol\b.*'
            r'|what does (?:the )?protocol\b.*|(?:list|show) (?:my )?protocols)')
_EXPLICIT = re.compile(EXPLICIT, re.I)
_NAME = re.compile(r'[a-z][a-z0-9 _-]{0,47}', re.I | re.ASCII)
_RESERVED = {'yes', 'no', 'cancel', 'confirm', 'okay', 'status', 'sitrep', 'report', 'status report', 'help', 'stop', 'skip',
             'undo that', 'brief me', 'good night', 'goodnight', 'hello', 'hi', 'thanks', 'no thanks', 'yes please'}


def protocol_key(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name.strip()):
        raise ValueError('Use a protocol name of up to 48 letters, numbers, spaces, underscores or hyphens.')
    return ' '.join(re.split(r'[ _-]+', name.strip().casefold())).strip()


def explicit(text):
    return bool(_EXPLICIT.fullmatch(normalize_command(text)))


def local_owner():
    from services.automation.intent import remote_request
    from services.learning.origin import current_actor
    from services.remote.context import conversation_only
    return not (remote_request.get() or remote_origin.get() or conversation_only.get() or current_actor() == 'automatic')


class Protocols:
    def __init__(self, engine):
        self.engine, self.steps = engine, ProtocolSteps(engine)
        self.path = engine.api.data_dir / 'protocols.json'

    def _validate(self, row):
        if (not isinstance(row, dict) or set(row) != {'name', 'aliases', 'steps'}
                or not isinstance(row['aliases'], list) or len(row['aliases']) > 4
                or not isinstance(row['steps'], list) or not 1 <= len(row['steps']) <= 8):
            raise ValueError('Use one name, up to four aliases, and one to eight protocol steps.')
        names = [protocol_key(name) for name in [row['name'], *row['aliases']]]
        if (len(set(names)) != len(names) or set(names) & _RESERVED
                or any(name != name.strip() for name in [row['name'], *row['aliases']])):
            raise ValueError('Choose distinct protocol names and aliases outside the command words.')
        for step in row['steps']:
            self.steps.validate(step)
        return names

    def _index(self, rows):
        index = {}
        for row in rows:
            for name in self._validate(row):
                if name in index:
                    raise ValueError('A protocol name or alias is already in use.')
                index[name] = row
        return index

    def load(self):
        try:
            if self.path.is_symlink():
                raise ValueError('Protocol storage must be a local file.')
            if self.path.stat().st_size > 512 * 1024:
                raise ValueError('Protocol storage exceeds its size limit.')
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return []
        if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('protocols'), list):
            raise ValueError('Protocol storage is damaged. I kept the file for review.')
        if len(value['protocols']) > 64:
            raise ValueError('Save at most 64 protocols.')
        return value['protocols']

    def get(self, name):
        row = self._index(self.load()).get(protocol_key(name))
        if row is None:
            raise ValueError('I couldn’t find that protocol. Say list protocols.')
        return row

    def match(self, text):
        if explicit(text):
            return True
        if not local_owner() or not self.path.exists():
            return False
        from services.automation.intent import AFFIRMATIVE_REPLIES, NEGATIVE_REPLIES

        normalized = normalize_command(text)
        if normalized.casefold() in AFFIRMATIVE_REPLIES | NEGATIVE_REPLIES:
            return False
        match = _DETAIL.fullmatch(normalized) or _SHORT_RUN.fullmatch(normalized)
        name = match[1] if match else normalized
        if not _NAME.fullmatch(name) or protocol_key(name) in _RESERVED:
            return False
        if match is None and name.casefold().split()[0] in {'open', 'close', 'set', 'delete', 'remove', 'start', 'show', 'mute', 'unmute', 'read', 'remind'}:
            return False
        try:
            return protocol_key(name) in self._index(self.load())
        except (OSError, ValueError, TypeError):
            return False

    def plan(self, row):
        self._validate(row)
        scenes = [self.steps.scene(step) for step in row['steps']]
        return digest([row, [scene['hash'] if scene else None for scene in scenes]]), scenes

    def binding(self, name):
        return self.plan(self.get(name))[0]

    def risky(self, name):
        row = self.get(name)
        return any(self.steps.hard_ask(step, scene) for step, scene in zip(row['steps'], self.plan(row)[1]))

    def preview(self, row):
        title = row['name'] + (f" (aliases: {', '.join(row['aliases'])})" if row['aliases'] else '')
        return '\n'.join([title + ' protocol.', *[f'{i}. {self.steps.describe(step)}'
                          for i, step in enumerate(row['steps'], 1)]])

    def _changed_rows(self, rows, before, after):
        result = [row for row in rows if row != before] + ([after] if after else [])
        if len(result) > 64:
            raise ValueError('Save at most 64 protocols.')
        self._index(result)
        return result

    def handle(self, text):
        if not local_owner():
            return result('Protocols are available at the laptop.', ok=False, error='local_only')
        from services.automation.intent import cancel_pending_confirmation
        cancel_pending_confirmation()
        if autonomy.active_offer():
            autonomy.answer_offer(None)
        normalized = normalize_command(text)
        if _LIST.fullmatch(normalized):
            rows = self.load()
            self._index(rows)
            return result('\n'.join(row['name'] for row in rows) or 'No protocols saved.')
        if match := _CHANGE.fullmatch(strip_leading_filler(text).strip().rstrip('.!?')):
            names = re.split(r',?\s+(?:with\s+)?alias(?:es)?\s+', match['name'], maxsplit=1, flags=re.I)
            name, aliases = names[0], names[1] if len(names) == 2 else ''
            before = self.get(name) if match['edit'] else None
            if before:
                name = before['name']
            parsed = [parse_step(step) for step in re.split(r'\s*(?:[,;](?:\s*(?:and )?then\b)?|\b(?:and )?then\b)\s*',
                                                            match['steps'], flags=re.I)]
            for step in parsed:
                if step['type'] == 'start_scene':
                    step['name'] = self.steps.scene(step)['name']
            draft = dict(name=name.strip(), aliases=[alias.strip() for alias in aliases.split('/')]
                         if aliases else before['aliases'] if before else [], steps=parsed)
            self._changed_rows(self.load(), before, draft)
            binding, _ = self.plan(draft)
            return self.engine._card('Save protocol?', self.preview(draft), 'protocol_save', before=before,
                                     draft=draft, binding=binding)
        if match := _DELETE.fullmatch(normalized):
            row = self.get(match[1])
            return self.engine._card('Delete protocol?', self.preview(row), 'protocol_save', before=row, draft=None)
        if match := _DETAIL.fullmatch(normalized):
            return result(self.preview(self.get(match[1])))
        if match := _RUN.fullmatch(normalized) or _SHORT_RUN.fullmatch(normalized):
            return self.run(match[1])
        if explicit(text):
            return result('Use make a protocol called NAME: STEP, then STEP. Say list protocols to see your saved names.',
                          ok=False, error='protocol_grammar')
        return self.run(normalized)

    def answer(self, pending, choice):
        if not local_owner():
            return result('Protocol confirmation is available at the laptop.', ok=False, error='local_only')
        if pending['kind'] == 'protocol_save':
            if choice != 'yes':
                return result('Protocol left as it was.')
            before, draft = pending['before'], pending['draft']
            with settings_store.lock:
                rows = self.load()
                if ((before is not None and before not in rows)
                        or draft is not None and self.plan(draft)[0] != pending['binding']):
                    raise ValueError('The protocol or a scene changed. Review the draft again.')
                settings_store.save(self.path, dict(version=1, protocols=self._changed_rows(rows, before, draft)))
            return result(f'{(draft or before)["name"]} protocol {"saved" if draft else "deleted"}.')
        run = pending['run']
        if choice != 'yes':
            step = run['row']['steps'][run['index']]
            if not pending['hard']:
                autonomy.reject(self.steps.skill(step))
            return self.abandon(run, 'Protocol stopped at your request.', declined=True)
        return self.advance(run, approved=pending)

    def run(self, name, *, presence_rule=None, guard=None, finished=None):
        row = self.get(name)
        binding, _ = self.plan(row)
        if guard is not None and not guard():
            return result('The presence condition changed before the protocol began.', ok=False, error='rule_stale')
        receipt = autonomy.Receipt('run_protocol', origin='automatic' if presence_rule else 'owner', protocol_rule=presence_rule)
        return self.advance(dict(row=row, index=0, binding=binding, receipt=receipt, guard=guard, finished=finished,
                                 notes=[], learn=None, speak=False))

    def abandon(self, run, headline, *, declined=False, failed=False):
        receipt = run['receipt']
        receipt.finish('failed' if receipt.tokens or failed else 'cancelled')
        if run['finished']:
            run['finished'](receipt.id, 'declined' if declined else 'failed')
        if failed and receipt.origin == 'owner':
            fact, *detail = headline.splitlines()
            try:
                from services.automation import modes
                from services.mind import emotion, rhythm, state
                now = self.steps.now()
                scene, _, focused = state.focus_state()
                daily = rhythm.current(now)
                present = {'scene': scene, 'focus': focused, 'quiet': quiet_mode.enabled(), 'rhythm': daily,
                           'live': {'mode_name': (modes.active(strict=True) or {}).get('name')},
                           'emotion': emotion.snapshot(now, daily_rhythm=daily)}
                spoken = wording.render({'kind': 'mistake_owned', 'fact': fact}, snapshot=present, now=now)
                headline = '\n'.join([spoken, *detail])
            except (OSError, ValueError, TypeError, RuntimeError) as error:
                logger.debug('Protocol failure wording unavailable (%s)', type(error).__name__)
        lines = [headline, *run['notes']]
        if receipt.tokens:
            lines.append('Say undo that to reverse the changes I can restore.')
        return result('\n'.join(lines), ok=not failed, error='protocol_stopped' if failed else None)

    def advance(self, run, *, approved=None):
        from services.learning.origin import action_scope

        receipt = run['receipt']
        name = run['row']['name']
        try:
            receipt.finish('running')
            for index in range(run['index'], len(run['row']['steps'])):
                self.engine.ensure_active()
                run['index'] = index
                current = self.get(name)
                binding, scenes = self.plan(current)
                if binding != run['binding'] or run['guard'] is not None and not run['guard']():
                    raise ValueError('The protocol, scene or presence condition changed. Start again to review it.')
                step, scene = current['steps'][index], scenes[index]
                level = self.steps.level(step, scene)
                hard = self.steps.hard_ask(step, scene)
                if approved is None and level == autonomy.ASK:
                    preview = self.steps.describe(step)
                    if scene:
                        preview = self.engine.preview(scene)
                    target = None
                    if step['type'] == 'phone_mode':
                        try:
                            target = phone.mode_target()
                        except ValueError:
                            preview += ' Select a paired native phone with phone modes enabled first.'
                    receipt.finish('awaiting_confirmation')
                    title = f'{name} step {index + 1} of {len(current["steps"])}'
                    previous = signature.compact(run['notes'][-1], 18) + '\n' if run['notes'] else ''
                    body = previous + preview if len(previous + preview) <= 4000 else preview
                    return self.engine._card(title, body, 'protocol_step',
                                             run=run, target=target, hard=hard)
                target = approved.get('target') if approved is not None else None
                approved = None
                if step['type'] == 'phone_mode' and target is None:
                    raise ValueError('Select a paired native phone before running the phone step.')
                automatic = receipt.origin == 'automatic'
                with receipt.as_parent(), origin_scope(automatic), action_scope('automatic' if automatic else 'requested'):
                    line = self.steps.apply(step, receipt, scene, target)
                if level != autonomy.SILENT:
                    run['notes'].append(line)
                    run['speak'] = True
                if receipt.origin == 'owner' and not hard:
                    skill = self.steps.skill(step)
                    autonomy.protocol_step_done(skill)
                    run['learn'] = skill
        except Exception as error:
            logger.debug('Protocol stopped at a step (%s)', type(error).__name__)
            from services.automation.system_control import AutomationError
            from services.remote.security import Denied
            from .registry import Skipped
            if isinstance(error, Denied):
                reason = 'Check the selected phone and its phone modes grant.'
            else:
                reason = str(error) if isinstance(error, (ValueError, Skipped, AutomationError)) else 'I couldn’t verify this step.'
            fact = f'I stopped {name} at step {run["index"] + 1}.'
            return self.abandon(run, fact + '\n' + reason, failed=True)

        receipt.finish('completed')
        if run['finished']:
            run['finished'](receipt.id, 'completed')
        line = f'{name} protocol complete.'
        summary = (line + ' ' + signature.compact(' '.join(run['notes']), 15)) if receipt.origin == 'automatic' and run['notes'] else line
        self.cue(summary)
        text = '\n'.join([line, *run['notes']])
        before_offer = text
        if run['learn']:
            text = autonomy.offer_text(run['learn'], text)
        value = result(text, data={'run': receipt.id})
        value['speech'] = line if run['speak'] else ''
        if text != before_offer:
            value['speech'] = line + ' ' + text.rsplit('\n', 1)[-1]
        return value

    def cue(self, line):
        from services.mind.care_safeguard import active
        if quiet_mode.enabled() or active():
            return
        try:
            with origin_scope(False):
                self.engine.api.publish('ui.card', dict(title='FRIDAY', body=line, urgency='normal', ttl_s=5,
                                                        protocol_complete=True))
                self.engine.api.set_mood('happy', duration_s=1, priority=2)
        except (ValueError, OSError, RuntimeError) as error:
            logger.debug('Protocol completion cue unavailable (%s)', type(error).__name__)
