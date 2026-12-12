"""
services/automation/personality.py

FRIDAY's chat tone, study notices, and explicitly requested humour.
"""

import json
import random
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from core.config import config
from core.logger import logger
from services.activity.categories import categorize
from services.mind import humour
from services.mind.signature import ADDRESS

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

path = config.MEMORY_DIR / "personality.json"  # tests point this elsewhere
PERSONALITY_ACTIONS = {"sarcasm_off", "sarcasm_on"}
PERSONA = (
    f'You are Friday, the personal assistant on this laptop. In direct address, call the user "{ADDRESS}" sparingly. '
    'Use original wording. For short updates, give the outcome first, add up to two specifics, and offer a next step '
    'only if it helps. Use simple, warm language. Skip filler, guilt, catchphrases, repeated exclamation marks and long '
    'apologies. Own a mistake in one sentence and say what can be done next. Keep playful language for explicit requests. '
    'State what you verified, and take a gentle tone when the owner is under pressure.'
)
PLAIN = (
    "You are Friday, a personal AI assistant running locally on the user's machine. "
    "Your full name is F.R.I.D.A.Y (Female Replacement Intelligent Digital Assistant Youth) "
    "but you always refer to yourself simply as Friday in conversation. "
    "You are helpful, concise, and intelligent. "
    "Keep responses clear and direct unless the user asks for more detail."
)

ROASTS = ("The tabs could form a committee.", "The pie chart is practising its dramatic entrance.",
          "A day with more genres than a streaming menu.", "The spreadsheet could use an intermission.")

_OFF = re.compile(r"^(?:be serious|sarcasm off|no (?:more )?(?:jokes|sarcasm)|turn off (?:the |your )?(?:sarcasm|jokes|humou?r)"
                  r"|stop (?:joking|roasting me))$", re.I)
_ON = re.compile(r"^(?:sarcasm on|turn on (?:the |your )?(?:sarcasm|jokes|humou?r)|you can joke again"
                 r"|be (?:funny|sarcastic)(?: again)?)$", re.I)
_ROAST = re.compile(r"^roast (?:me|my (?P<week>week)|my day)(?: today| for today| this week)?$", re.I)

_toasted: set[str] = set()  # game-toast keys already shown
_moments: 'MomentPolicy | None' = None


# ── Switch ────────────────────────────────────────────────────────────────────

def is_on() -> bool:
    try:
        return not json.loads(path.read_text(encoding="utf-8")).get("off")
    except (OSError, ValueError):
        return True


def match_personality_command(text: str) -> dict | None:
    text = text.strip()
    if _OFF.match(text):
        return {"type": "system", "action": "sarcasm_off"}
    if _ON.match(text):
        return {"type": "system", "action": "sarcasm_on"}
    if m := _ROAST.match(text):
        return {"type": "system", "action": "roast_me", "week": bool(m["week"]) or text.lower().endswith("this week")}
    return None


def run(parsed: dict) -> str:
    off = parsed["action"] == "sarcasm_off"
    path.write_text(json.dumps({"off": off}), encoding="utf-8")
    from services.automation.intent import remote_request
    from services.mind import character
    from services.remote.context import remote_origin

    if not remote_request.get() and not remote_origin.get():
        character.serious(off)
    return "Serious mode is on." if off else "Playful replies are available again."


# ── What's going on ───────────────────────────────────────────────────────────

def _study_mode() -> dict | None:
    from services.automation import modes  # avoid an import cycle

    state = modes.active()
    return state if state and (state.get("name") == "study" or state.get("subject")) else None


def _class_now(now: datetime) -> dict | None:
    from services.proactive import timetable
    try:
        return next((c for c in timetable.classes_for_date(now.date())
                     if c["start"] <= now.strftime("%H:%M") < c["end"]), None)
    except Exception:  # a broken timetable file shouldn't break a reply
        return None


def _deadline_soon(now: datetime, hours: int = 24) -> dict | None:
    from services.proactive import deadlines
    try:
        return next((d for d in deadlines.load()
                     if now < datetime.fromisoformat(d["due"]) <= now + timedelta(hours=hours)), None)
    except Exception:
        return None


def _minutes_today(now: datetime, days: int = 1) -> dict[str, int]:
    """Minutes per category since midnight — or over the last `days` days."""
    from services.activity.log import activity_log

    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    totals: dict[str, float] = {}
    for _, seconds, category, _project in activity_log.app_rows(start, now):
        totals[category] = totals.get(category, 0) + (seconds or 0)
    return {k: round(v / 60) for k, v in totals.items()}


def now_line(now: datetime | None = None) -> str:
    """Give the chat prompt the current schedule, mode and activity facts."""
    if not is_on():
        return ""
    now = now or datetime.now()
    parts = []
    try:
        if state := _study_mode():
            parts.append(f"study mode is on{' for ' + state['subject'] if state.get('subject') else ''}")
        if c := _class_now(now):
            parts.append(f"{c['subject']} is scheduled until {c['end']}; attendance is unobserved")
        if d := _deadline_soon(now, 48):
            from services.proactive import deadlines
            parts.append(f"'{d['what']}' is due {deadlines.when(datetime.fromisoformat(d['due']), now)}")
        mins = _minutes_today(now)
        played, fun, studied = mins.get("gaming", 0), mins.get("entertainment", 0) + mins.get("social", 0), mins.get("study", 0)
        if played or fun:
            parts.append(f"today so far: {played} min gaming, {fun} min videos/social, {studied} min on study sites/apps")
    except Exception as e:
        logger.info(f"Personality context skipped: {e}")
    return ("Saved mode/schedule and recorded daily activity context (not proof of the current task): " + "; ".join(parts) + ".") \
        if parts else ""


# ── Proactive ─────────────────────────────────────────────────────────────────

def game_toast(app: str | None, now: datetime) -> str | None:
    """A game in front during study mode or a class: one toast per game and study session / class."""
    if not app or not humour.allowed(now) or categorize("app", app) != "gaming":
        return None
    study, klass = _study_mode(), _class_now(now)
    if study:
        key = f"{now.date()}:{study.get('since')}:{app}"
        line = f'{app} is open during the {study["subject"]} study session.' if study.get('subject') else f'{app} is open during study mode.'
    elif klass:
        key = f"{now.date()}:{klass['start']}:{app}"
        line = f'{app} is open while {klass["subject"]} is scheduled.'
    else:
        return None
    if key in _toasted:
        return None
    _toasted.add(key)
    return line


def bind_moments(policy: 'MomentPolicy | None') -> None:
    global _moments
    _moments = policy


def offer_game_moment(app: str | None) -> None:
    from core.alive_events import Sensor
    from services.mind.moments import MomentCandidate

    policy = _moments
    if policy is None or not policy.bus.sensor_enabled(Sensor.ACTIVITY):
        return
    if game_toast(app, policy.store.clock.now()):
        policy.submit(MomentCandidate('personality.game', 'A game is open during scheduled study time.',
                                      policy.settings.policy.game_notice_urgency, 0, (), 'personality.game',
                                      'Opted-in Activity detected gaming during a study session or scheduled class.'))


# ── Roast me ──────────────────────────────────────────────────────────────────

def _roast_facts(now: datetime, week: bool) -> str:
    mins = _minutes_today(now, 7 if week else 1)
    span = "The last 7 days" if week else "Today so far"
    facts = (f"{span}: {mins.get('gaming', 0)} min gaming, {mins.get('entertainment', 0)} min videos, "
             f"{mins.get('social', 0)} min social media, {mins.get('study', 0)} min on study sites/apps, "
             f"{mins.get('coding', 0) + mins.get('project', 0)} min coding. It's {now:%I:%M %p}.")
    if d := _deadline_soon(now, 72):
        facts += f" '{d['what']}' is due {d['due']}."
    return facts


def roast_reply(now: datetime | None = None, week: bool = False) -> str:
    import sqlite3

    from services.mind.bond import local_ledger

    ledger = local_ledger()
    now = now or (ledger.store.clock.now() if ledger is not None else datetime.now())
    facts = _roast_facts(now, week)
    if ledger is None:
        return facts
    try:
        if not ledger.permit_roast(1, appropriate=humour.allowed(now)):
            return facts
    except (OSError, sqlite3.Error) as error:
        logger.debug('Bond roast decision unavailable (%s)', type(error).__name__)
        return facts
    from services.mind.expression import claim
    line = next((line for line in random.sample(ROASTS, len(ROASTS))
                 if claim('roast:' + str(ROASTS.index(line)), line, now=now, joke=True)), None)
    if line:
        humour.told(humour.situation(now), "roast", now=now.timestamp())
    return f"{facts} {line}" if line else facts


async def roast_me(provider_name: str, now: datetime | None = None, week: bool = False) -> str:
    """Legacy model roast preview for review. Live commands use roast_reply()."""
    from providers.base_provider import Message
    from providers.failover import complete_with_failover

    facts = _roast_facts(now or datetime.now(), week)
    if config.AI_ASSIST_ONLY:
        from services.mind.wording import enhance
        return await enhance(f"{facts} Honestly? I've seen better time management from a screensaver.", provider_name)
    try:
        reply = await complete_with_failover(
            provider_name, [Message(role="user", content=facts)],
            PERSONA + f" Roast the user about their {'week' if week else 'day'} in 2 or 3 short sentences, using only these facts. "
            "Sarcastic, funny, not cruel. Plain text, no emoji.", 200)
        return reply.content.strip()
    except Exception as e:
        logger.info(f"Roast fell back to the plain version: {e}")
        return f"{facts} Honestly? I've seen better time management from a screensaver."
