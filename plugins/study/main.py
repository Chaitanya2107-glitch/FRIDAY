"""Bring deterministic study services into FRIDAY's local plugin lifecycle."""

from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import zip_longest
import math
import random
import sqlite3
import threading
from uuid import uuid4

from interfaces.study_window import StudyWindows
from services.science import EngineResult, Verification
from services.science.result import speak
from services.study import commands, lab, planner, practice, simulations
from services.study.grading import number
from .plans import Plans, action, exams_for

_study = None
EXAMPLES = ['quiz me on quadratics', 'ten questions on kinematics', 'viva prep on Newton’s laws',
            'quiz me on what I am weak at', 'quiz me for my exams', 'study plan', 'lab mode',
            'projectile at 20 m/s and 45 degrees', 'pendulum', 'RC circuit', 'simple orbit']


def reply(text, *, ok=True, speech=None, calculation=None):
    return {'ok': ok, 'text': text, 'speech': speech if speech is not None else text,
            'computation': calculation.card() if calculation else None}


@dataclass
class Quiz:
    id: str
    topics: tuple
    formula: str | None = None
    index: int = 0
    correct: int = 0
    problem: practice.Problem | None = None


class Study:
    def __init__(self, api, *, clock=datetime.now, rng=None, windows=None):
        self.api, self.clock = api, clock
        self.rng = rng or random.Random()
        self.windows = windows or StudyWindows()
        self.lock = threading.RLock()
        self.plans = Plans(api, self.beliefs, clock=clock)
        self.quiz = None

    def beliefs(self):
        rows = self.api.settings.get('quiz_beliefs', {})
        if not isinstance(rows, dict):
            raise ValueError('Saved quiz progress is unreadable. Check Study Tools settings.')
        for key, row in rows.items():
            if key not in practice.TOPICS or not isinstance(row, dict) or set(row) != {'right', 'wrong', 'at'} or any(
                    type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in row.values()):
                raise ValueError('Saved quiz progress is unreadable. Check Study Tools settings.')
        return rows

    def _begin(self, requested, size, *, viva=False):
        phrase = practice.words(requested)
        now = self.clock()
        beliefs = self.beliefs()
        estimate = lambda key: practice.weakness(beliefs.get(key), now.timestamp())
        if phrase in {'my exams', 'exams', 'my upcoming exams', 'upcoming exams'}:
            exams = [exam for exam in exams_for(now, beliefs) if exam.topics]
            if not exams:
                raise ValueError('No upcoming exam matches these study topics. Check your exam subjects in College Schedules.')
            topics = tuple(dict.fromkeys(topic for tier in zip_longest(*(exam.topics for exam in exams)) for topic in tier if topic))
        elif phrase in {'what i am weak at', 'what im weak at', 'my weaknesses', 'weak topics', 'what i need to practice'}:
            ranked = sorted(practice.TOPICS, key=estimate, reverse=True)
            topics = (ranked[0], *self.rng.choices(ranked, weights=[estimate(k)**4 for k in ranked], k=size-1))
        else:
            topics = practice.topics_for(phrase)
            if not topics:
                raise ValueError('Choose a topic. Try quadratics, kinematics, stoichiometry or “study help” for the full list.')
        formula = None
        if viva:
            choices = [key for key in topics if practice.TOPICS[key].formulas]
            if not choices:
                raise ValueError('Viva topics include kinematics, Newton’s laws, energy and circuits.')
            topics = (self.rng.choice(choices),)
            size = 3
            formula = self.rng.choice(practice.TOPICS[topics[0]].formulas)
        self.quiz = Quiz(uuid4().hex, tuple(topics[i % len(topics)] for i in range(size)), formula)
        return self._question()

    def _question(self):
        quiz = self.quiz
        if quiz is None:
            raise ValueError('Start a quiz, for example “quiz me on quadratics”.')
        if quiz.index >= len(quiz.topics):
            return reply(f'Quiz complete. {quiz.correct} of {len(quiz.topics)} correct.')
        topic = quiz.topics[quiz.index]
        if quiz.problem is None:
            quiz.problem = practice.viva(topic, self.rng, quiz.index, formula_id=quiz.formula) if quiz.formula else practice.generate(topic, self.rng)
        title = f'{practice.TOPICS[topic].name} · {quiz.index+1}/{len(quiz.topics)}'
        prompt = quiz.problem.prompt + '\nSay “my answer is …” or type “answer: …”.'
        self.api.show_card(title, prompt, [action('skip', 'Show solution', quiz=quiz.id, index=quiz.index)], ttl_s=300)
        return reply(f'{title}\n{prompt}', speech=speak(quiz.problem.prompt))

    def _grade(self, answer=None):
        quiz = self.quiz
        if quiz is None or quiz.problem is None:
            raise ValueError('Ask for the next quiz question first.')
        problem = quiz.problem
        correct = answer is not None and problem.accepts(answer)
        beliefs = self.beliefs()
        beliefs[problem.topic] = practice.updated(beliefs.get(problem.topic), correct, self.clock().timestamp())
        self.api.settings.set('quiz_beliefs', beliefs)
        quiz.index += 1
        quiz.correct += int(correct)
        quiz.problem = None
        label = 'Correct.' if correct else 'Solution shown.' if answer is None else 'Check the solution.'
        text = label + '\n' + problem.result.render()
        actions = []
        if quiz.index < len(quiz.topics):
            actions.append(action('next', 'Next question', quiz=quiz.id, index=quiz.index))
            text += '\nSay “next question” to continue.'
        else:
            text += f'\nQuiz complete. {quiz.correct} of {len(quiz.topics)} correct.'
        card = problem.result.card()
        self.api.show_card('Worked solution', text[:3900], actions, ttl_s=300, **({'computation': card} if card else {}))
        return reply(text, speech=label + ' ' + (problem.result.speech or speak(problem.result.value)), calculation=problem.result)

    def open_lab(self, readings=''):
        if readings:
            lab.table(readings)
        self.api._active()
        self.windows.open('lab', {'readings': readings})
        text = 'Lab mode is open. Review the readings, then choose a folder to save the graph and report.'
        return text

    def open_ocr(self):
        self.api._active()
        self.windows.open('ocr', {})
        return 'Select the problem on screen, then review the text before solving.'

    def capture_hotkey(self, stop):
        from plugins.smart_clipboard.windows import Hotkey

        hotkey = Hotkey()
        if not hotkey.register('ctrl+shift+alt+o'):
            self.api.log.warning('The screen capture hotkey is in use.')
            return
        try:
            while not stop.wait(.12):
                if hotkey.pressed():
                    self.open_ocr()
        finally:
            hotkey.close()

    def _simulation(self, text):
        model = simulations.setup(text)
        self.api._active()
        self.windows.open('simulation', asdict(model))
        text = model.description()
        result = EngineResult(True, 'physics', text, verification=Verification('verified', 'M1 checked the displayed formula values by substitution with units.'))
        self.api.show_card(model.title, text, ttl_s=90, computation=result.card())
        return reply(f'{model.title} opened.\n{text}', calculation=result)

    def _command(self, kind, match):
        if kind in {'quiz', 'count', 'viva'}:
            size = number(match['count']) if kind == 'count' else 5.0
            if not size.is_integer() or not 1 <= size <= 20:
                raise ValueError('Choose 1 to 20 questions.')
            return self._begin(match['topic'] or ('kinematics' if kind == 'viva' else 'what I am weak at'), int(size), viva=kind == 'viva')
        if kind == 'answer':
            return self._grade(match['text'])
        if kind == 'next':
            if match[0].lower().startswith(('stop', 'end')):
                self.quiz = None
                return reply('Quiz closed.')
            return self._grade() if match[0].lower().startswith('skip') else self._question()
        if kind == 'weakness':
            rows, now = self.beliefs(), self.clock().timestamp()
            if not rows:
                text = 'Answer a few practice questions to start estimating weak topics.'
            else:
                ranked = sorted(rows, key=lambda key: practice.weakness(rows[key], now), reverse=True)
                text = '\n'.join(f'{practice.TOPICS[key].name}: {practice.weakness(rows[key], now):.0%} estimated weakness' for key in ranked)
            self.api.show_card('Quiz progress', text, ttl_s=120)
            return reply(text)
        if kind in {'plan', 'rules'}:
            options = None
            if kind == 'rules':
                numbers = [number(match[key]) for key in ('maximum', 'rest')]
                maximum, rest = numbers
                numbers.append(number(match['daily']) if match['daily'] else max(90, maximum))
                if any(not value.is_integer() for value in numbers):
                    raise ValueError('Use whole minutes.')
                options = planner.options(*map(int, numbers))
            self.plans.refresh(options)
            self.plans.page = 0
            return reply(self.plans.show())
        if kind == 'page':
            self.plans.page += 1 if (match['direction'] or match['after']).lower() == 'next' else -1
            return reply(self.plans.show())
        if kind == 'block':
            block = self.plans.block(int(number(match['number'] or '1')))
            verb = match['action'].lower()
            if verb == 'review':
                return reply(self.plans.review(block))
            if verb == 'start':
                return reply(self.plans.start(block))
            return reply(self.plans.record(block, 'finished' if verb.startswith('finish') else 'missed'))
        if kind == 'decision':
            return reply((self.plans.confirm if match['action'].lower() == 'confirm' else self.plans.cancel)())
        if kind == 'lab':
            text = self.open_lab(match['readings'] or '')
            self.api.show_card('Lab mode', text, ttl_s=60)
            return reply(text)
        if kind == 'simulation':
            return self._simulation(match[0])
        text = '\n'.join(EXAMPLES) + '\n\nTopics: ' + ', '.join(topic.name for topic in practice.TOPICS.values())
        self.api.show_card('Study tools', text, ttl_s=120)
        return reply(text, speech='Study tools include quizzes, exam planning, lab reports and physics simulations.')

    def command(self, parsed):
        from services.automation.intent import remote_request
        from services.remote.context import conversation_only, remote_origin

        if remote_request.get() or remote_origin.get() or conversation_only.get():
            return reply('Study tools are available at your laptop.', ok=False, speech='')
        try:
            with self.lock:
                return self._command(*parsed)
        except ValueError as error:
            return reply(str(error)[:500], ok=False)
        except (OSError, sqlite3.Error, KeyError, TypeError, ArithmeticError):
            return reply('Study data or a local helper is unavailable. Check the settings and try again.', ok=False)

    def card_action(self, kind, payload):
        try:
            with self.lock:
                if kind in {'next', 'skip'}:
                    if self.quiz is None or payload.get('quiz') != self.quiz.id or payload.get('index') != self.quiz.index:
                        raise ValueError('That quiz card expired.')
                    return self._question() if kind == 'next' else self._grade()
                if kind == 'page' and type(payload.get('page')) is int:
                    self.plans.page = payload['page']
                    return reply(self.plans.show())
                if kind == 'review' and isinstance(payload.get('block'), str):
                    return reply(self.plans.review(self.plans.block(identity=payload['block'])))
                if kind in {'confirm', 'cancel'} and isinstance(payload.get('token'), str):
                    return reply((self.plans.confirm if kind == 'confirm' else self.plans.cancel)(payload['token']))
                raise ValueError('That study card expired.')
        except ValueError as error:
            return reply(str(error)[:500], ok=False)
        except (OSError, sqlite3.Error, KeyError, TypeError):
            return reply('Study data is unavailable. Review a fresh study plan.', ok=False)

    def tick(self):
        self.windows.reap()
        with self.lock:
            try:
                self.plans.tick()
            except (OSError, sqlite3.Error, ValueError):
                self.api.log.debug('Study replan waiting for local schedule data.')

    def focus_done(self, event):
        with self.lock:
            try:
                self.plans.focus_done(event)
            except (OSError, sqlite3.Error, ValueError):
                self.api.log.debug('Study focus update waiting for local schedule data.')


def register(api):
    global _study
    _study = Study(api)
    api.provide('study', _study)
    api.on_command(list(commands.PATTERNS.values()), lambda match: _study.command(commands.match(match.string)),
                   help='Offline science practice, study planning, labs and simulations.', examples=EXAMPLES)
    for kind in ('next', 'skip', 'page', 'review', 'confirm', 'cancel'):
        api.on_action(kind, lambda payload, kind=kind: _study.card_action(kind, payload))
    api.subscribe('focus.done', _study.focus_done)
    api.every(20, _study.tick)
    import os

    if os.name == 'nt':
        api.run_background(_study.capture_hotkey)


def unload():
    if _study:
        _study.windows.close()
