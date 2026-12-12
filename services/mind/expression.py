"""Render facts in FRIDAY's voice using local and owner-approved templates."""

from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
import hashlib
import random
import re
import sqlite3
import unicodedata

from core.config import config
from core.logger import logger
from services.mind import signature

COOLDOWN = signature.COOLDOWN
BANDS = ("calm", "focused", "neutral", "bright")


def _bands(calm, focused, neutral, bright):
    return dict(zip(BANDS, (calm, focused, neutral, bright)))


HEADS = {
    "greeting": _bands(
        ("I'm here{boss}.", "Hello{boss}.", "I'm listening{boss}.", "At your desk{boss}."),
        ("I'm here{boss}.", "Ready{boss}.", "Go ahead{boss}.", "I'm listening{boss}."),
        ("I'm here{boss}.", "Hello{boss}.", "Your turn{boss}.", "I'm listening{boss}."),
        ("I'm here{boss}.", "Good to hear you{boss}.", "Over to you{boss}.", "Hello there{boss}."),
    ),
    "thanks": _bands(
        ("You're welcome{boss}.", "Of course{boss}.", "Anytime{boss}."),
        ("You're welcome{boss}.", "Glad to help{boss}.", "Of course{boss}."),
        ("Anytime{boss}.", "You're welcome{boss}.", "Happy to help{boss}."),
        ("My pleasure{boss}.", "Glad that helped{boss}.", "Always welcome{boss}."),
    ),
    "goodbye": _bands(
        ("Talk later{boss}.", "Take care{boss}.", "See you later{boss}."),
        ("Until next time{boss}.", "See you later{boss}.", "Talk soon{boss}."),
        ("Talk later{boss}.", "Until next time{boss}.", "See you around{boss}."),
        ("Catch you later{boss}.", "See you soon{boss}.", "Till next time{boss}."),
    ),
    "back": _bands(
        ("Welcome back{boss}.", "Hello again{boss}.", "The desk is yours again{boss}.", "Good to have you back{boss}."),
        ("Ready when you are{boss}.", "Welcome back{boss}.", "I'm here to help{boss}.", "Hello again{boss}."),
        ("Welcome back{boss}.", "Hello again{boss}.", "Good to have you back{boss}.",
         "Good to see you again{boss}.", "I'm here{boss}.", "Ready when you are{boss}.",
         "Nice to have you back{boss}.", "Hi again{boss}.", "The desk is yours again{boss}."),
        ("Good to see you again{boss}.", "Welcome back{boss}.", "Hello again{boss}.", "Hi there again{boss}."),
    ),
    "checkin": _bands(
        ("How's it going{boss}?", "How are things{boss}?", "Need a hand{boss}?"),
        ("How's it going{boss}?", "How's the work going{boss}?", "How are things coming along{boss}?"),
        ("How's it going{boss}?", "How are things{boss}?", "What needs a hand{boss}?"),
        ("How are we getting on{boss}?", "How's it shaping up{boss}?", "How are things looking{boss}?"),
    ),
    "stress_ack": _bands(
        ("Understood{boss}. I'll keep it brief.", "I'll keep this short{boss}.", "I hear you{boss}."),
        ("I'll keep it brief{boss}.", "Understood{boss}.", "I'll keep this short{boss}."),
        ("Understood{boss}. I'll keep it brief.", "I hear you{boss}.", "We can take it one step at a time{boss}."),
        ("I hear you{boss}.", "I'll keep it brief{boss}.", "Understood{boss}."),
    ),
    "task_done": _bands(
        ("{name} is complete.", "Finished {name}.", "Done with {name}.", "Completed {name}."),
        ("{name} is complete.", "Completed {name}.", "{name} is done.", "Finished {name}."),
        ("{name} is done{boss}.", "Finished {name}{boss}.", "Done with {name}{boss}.", "Completed {name}{boss}."),
        ("{name} is done{boss}.", "All done with {name}{boss}.", "That's {name} finished{boss}.", "Completed {name}{boss}."),
    ),
    "exam_soon": _bands(
        ("{subject} is {when}.", "{subject} is scheduled {when}.", "{subject}{boss}, {when}."),
        ("{subject} is {when}.", "{subject} is scheduled {when}.", "{subject}{boss}, {when}."),
        ("{subject} is {when}{boss}.", "Reminder{boss}, {subject} is {when}.", "{subject} is scheduled {when}."),
        ("Reminder{boss}, {subject} is {when}.", "{subject} is {when}{boss}.", "{subject} is scheduled {when}."),
    ),
    "new": _bands(
        ("What is {program}{window}?", "What's {program}{window} used for?", "Can you place {program}{window}?"),
        ("What is {program}{window}?", "What's {program}{window} used for?", "What sort of app is {program}{window}?"),
        ("That's new{boss}. What is {program}{window}?", "What do you use {program}{window} for?", "What's {program}{window}?"),
        ("New one{boss}. What is {program}{window}?", "What's {program}{window} used for?", "What sort of app is {program}{window}?"),
    ),
    "unknown": _bands(
        ("What is {name}{window}?", "Can you place {name}{window}?", "What's {name}{window}?"),
        ("What is {name}{window}?", "What's {name}{window} used for?", "Can you identify {name}{window}?"),
        ("What is {name}{window}{boss}?", "What's {name}{window} used for?", "Can you place {name}{window}?"),
        ("New to me{boss}. What's {name}{window}?", "Can you place {name}{window}?", "What's {name}{window} used for?"),
    ),
    "feeling": _bands(
        ("Feeling {mood}{boss}.", "My mood is {mood}{boss}."),
        ("Feeling {mood}{boss}.", "My mood is {mood}{boss}."),
        ("Feeling {mood}{boss}.", "I'm {mood}{boss}."),
        ("I'm {mood}{boss}.", "Feeling {mood}{boss}."),
    ),
    "joke": {
        "neutral": (
            "I tried to organise my thoughts, Boss. They asked for another folder.",
            "I asked the calculator to keep it simple. It said that wasn't a function.",
            "I told the taskbar to take a break. It said it was pinned down.",
            "The clock said it would take a minute. Technically, it kept its word.",
            "I tried to tidy the desktop. The recycling bin offered to supervise.",
            "I asked the keyboard for a little space. It was ready for that one.",
        ),
    },
}

# Each tail is a complete optional sentence. Combining it with a head creates its own template.
TAILS = {
    "greeting": (
        ("What needs doing?", "How can I help?", "Where shall we start?"),
        ("Which job should we start with?", "What's first on the list?"),
    ),
    "back": (
        (
            "We can pick up whenever you're ready.", "What would you like to do next?",
            "I'm here if you need a hand.", "We can carry on when you're ready.",
            "Say the word when you want to continue.", "Where shall we pick up?",
            "Let me know what's next.", "We can start fresh or carry on.",
            "I'm here if you'd like to resume.", "Tell me where you'd like to start.",
        ),
        (
            "Tell me what you'd like to pick up, and we can take it from there.",
            "We can return to what you were doing or start something new whenever you're ready.",
            "If you'd like to carry on, tell me what you want to work on first.",
        ),
    ),
}

SUPPORTED = frozenset(HEADS) | {"start", "command", "graph_answer", "heads_up", "mistake_owned"}
_FACT_KINDS = {"command", "heads_up", "mistake_owned"}
_SEASONED = {"greeting": "greeting", "task_done": "done", "heads_up": "heads-up", "mistake_owned": "mistake-owned"}
REQUIRED = {
    "task_done": ("name",), "exam_soon": ("subject", "when"), "new": ("program",),
    "unknown": ("name",), "feeling": ("mood",),
}


def _clock(now):
    if now is None:
        return datetime.now()
    return now if isinstance(now, datetime) else datetime.fromtimestamp(now)


def _word_key(line):
    text = unicodedata.normalize("NFKC", line).casefold().replace("’", "'")
    return " ".join(re.findall(r"\w+(?:'\w+)*", text))


def opener(line):
    head = re.split(r"(?<=[.!?])(?:\s|$)", line, maxsplit=1)[0]
    return _word_key(re.sub(r", " + re.escape(signature.ADDRESS) + r"(?=[.!?])", "", head))


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _choose(rows, now, *, track_opener=False, phrases=(), kind=None):
    """Atomically reserve a phrase and its template across speakers and restarts."""
    path = config.MEMORY_DIR / "mind" / "expression.db"
    stamp = now.timestamp()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=.1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS recent (identity TEXT PRIMARY KEY, spoken_at REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS voice_progress (id INTEGER PRIMARY KEY, position INTEGER, last_phrase INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS openers (identity TEXT PRIMARY KEY, position INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM recent WHERE spoken_at <= ?", (stamp - COOLDOWN.total_seconds(),))
            used = {row[0] for row in db.execute("SELECT identity FROM recent")}
            position, last_phrase = db.execute("SELECT position,last_phrase FROM voice_progress WHERE id=1").fetchone() or (0, None)
            position += 1
            db.execute("DELETE FROM openers WHERE position < ?", (position - signature.VOICE['opener_window_lines'],))
            recent_openers = {row[0] for row in db.execute("SELECT identity FROM openers")}
            can_season = last_phrase is None or position - last_phrase >= signature.VOICE['phrase_interval_lines']
            for template, line, callback in rows:
                head = _hash(opener(line)) if track_opener else None
                if head in recent_openers:
                    continue
                identities = ["template:" + template, "line:" + _word_key(line)]
                if callback:
                    identities.append("callback:" + callback)
                hashes = [_hash(identity) for identity in identities]
                if used.isdisjoint(hashes):
                    for phrase in phrases if can_season else ():
                        key = _hash('phrase:' + _word_key(phrase))
                        seasoned = line + ' ' + phrase
                        if key not in used and signature.fits(kind, seasoned):
                            hashes.append(key)
                            line, last_phrase = seasoned, position
                            break
                    db.executemany("INSERT INTO recent VALUES (?, ?)", ((key, stamp) for key in hashes))
                    if head is not None:
                        db.execute("INSERT INTO openers VALUES (?, ?)", (head, position))
                    db.execute("INSERT OR REPLACE INTO voice_progress VALUES (1, ?, ?)", (position, last_phrase))
                    return line
    except (OSError, sqlite3.Error) as error:
        logger.debug("Expression history unavailable (%s)", type(error).__name__)
    return None


def claim(template_id: str, text: str, *, now=None, joke=False) -> bool:
    """Share the recent-line check with personality's existing quips."""
    identity = ("joke:" if joke else "") + template_id
    return bool(text.strip() and _choose(((identity, text, None),), _clock(now)))


def humour_allowed(snapshot: Mapping, situation=None, *, explicit=False) -> bool:
    from services.automation import personality

    where = situation if isinstance(situation, str) else None
    emotion = snapshot.get("emotion", {})
    return bool((explicit or personality.is_on()) and not emotion.get("owner_stressed") and not snapshot.get("focus")
                and not snapshot.get("quiet") and where not in {"study", "deadline", "exam", "late"})


def _callback(kind, fields, situation, snapshot, now, rng):
    if kind != "task_done" or not humour_allowed(snapshot, situation):
        return None
    from services.mind import humour

    where = situation if isinstance(situation, str) else "chill"
    if not humour.should_joke(where, rng=rng):
        return None
    topic = fields["name"]
    temporal = situation if isinstance(situation, Mapping) else snapshot.get("situation", {})
    for row in temporal.get("closed", ()):
        quote, noted = row.get("quote", ""), row.get("source_noted", "")
        if (row.get("status") != "completed" or row.get("superseded_by")
                or row.get("subject", "").casefold() != topic.casefold()
                or not re.fullmatch(r"I (?:finished|completed) " + re.escape(topic) + r"[.!]?", quote, re.I)):
            continue
        try:
            day = datetime.fromisoformat(noted).date()
        except (TypeError, ValueError):
            continue
        if day < now.date():
            return str(row.get("id") or noted), f"On {day:%B} {day.day}, you said you'd finished it."
    return None


def _traits(snapshot, now):
    sheet = snapshot.get("character")
    if sheet is None:
        from services.mind import character
        sheet = character.snapshot(now)
    return sheet["traits"]


def _phrases(kind, situation, snapshot, now, live):
    group = _SEASONED.get(kind)
    if kind == 'goodbye' and (situation == 'late' or now.hour >= 23 or now.hour < 6):
        group = 'late-night'
    blocked = {'sleep', 'asleep', 'exam', 'focus', 'study', 'deadline'}
    mode = snapshot.get('live', {}).get('mode_name')
    emotion = snapshot.get('emotion', {})
    if (not group or snapshot.get('quiet') or snapshot.get('focus') or emotion.get('owner_stressed')
            or emotion.get('band') == 'focused' or snapshot.get('presence', {}).get('state') == 'asleep'
            or snapshot.get('scene') in blocked or mode in blocked or snapshot.get('rhythm', {}).get('phase') in blocked
            or isinstance(situation, str) and situation in blocked):
        return ()
    from services.automation import personality
    from services.mind import writers_room
    phrases = writers_room.approved_phrases(group)
    if phrases and not personality.is_on():
        return ()
    if phrases and live:
        from services.mind.speech_budget import current
        if current(now)[2]:
            return ()
    return phrases


def render(raw: Mapping, situation, snapshot: Mapping, *, now=None, live=False) -> str | None:
    """Render only supported safe intents. None leaves the caller its literal fallback."""
    kind = raw.get("kind")
    if kind not in SUPPORTED:
        return None
    if kind == 'start':
        return signature.BOOT
    if kind == 'graph_answer':
        return str(raw['fact'])
    if now is None and snapshot.get("as_of"):
        now = datetime.fromisoformat(snapshot["as_of"])
    now = _clock(now)
    emotion = snapshot.get("emotion", {})
    band = emotion.get("band", "neutral")
    stressed = bool(emotion.get("owner_stressed"))
    if stressed:
        band = "calm"
    elif (snapshot.get("focus") or situation in ("study", "deadline", "exam")) and band != "calm":
        band = "focused"
    elif band not in BANDS:
        band = "neutral"
    if kind == "joke" and not humour_allowed(snapshot, situation, explicit=True):
        return None

    traits = _traits(snapshot, now)
    verbosity = traits.get("verbosity", .5)
    brief = stressed or emotion.get('residue_withdrawn') or verbosity < .35 or emotion.get("chatty", .5) < .25
    full = not brief and verbosity >= .7
    boss = ", " + signature.ADDRESS if traits.get("warmth", .5) >= .4 and traits.get("formality", .5) < .72 else ""
    fields = {"boss": boss}
    for name in REQUIRED.get(kind, ()):
        value = raw.get(name)
        if not isinstance(value, str) or not value.strip() or "\n" in value:
            return None
        fields[name] = value
    fields["window"] = f" ({raw['its_window']})" if raw.get("its_window") else ""
    detail = ""
    if kind == "back" and raw.get("before_leaving"):
        detail = f" You were {raw['before_leaving']}."
    elif kind == "checkin" and raw.get("the_boss_is"):
        detail = f" You've been {raw['the_boss_is']} for {raw['for_minutes']} minutes."
    elif kind == "feeling":
        if raw.get("because") and not brief:
            detail = f" Reason: {raw['because'].rstrip('.')}."
        if raw.get("my_day_so_far") and (raw.get("include_day") or full):
            detail += f" Today, {raw['my_day_so_far']}"

    rng = random.Random(f"{kind}:{now.timestamp()}")
    grouped = HEADS.get(kind, {})
    heads = grouped.get(band, grouped.get("neutral", ()))
    if kind == "task_done" and raw.get("owner_report"):
        heads = ("{name} is marked complete{boss}.", "Marked {name} complete{boss}.",
                 "Saved your completion report for {name}.", "Logged {name} as complete.")
    tails = TAILS[kind][int(full)] if not brief and kind in TAILS else ("",)
    return_marker = f"return:{raw['return_event']}" if raw.get("return_event") is not None else None
    if return_marker and kind == 'back':
        heads = tuple(head for head in heads if re.search(r'\b(?:back|again)\b', head, re.I))
    rows = [(kind + ":" + head + tail, head.format_map(fields) + detail + (" " + tail if tail else ""), return_marker)
            for head in heads for tail in tails]
    if kind != "joke":
        rng.shuffle(rows)
    preferred = {'greeting': "I'm here", 'feeling': 'Feeling'}.get(kind)
    if preferred:
        rows.sort(key=lambda row: not row[1].startswith(preferred))

    fact = raw.get("fact", "")
    if kind in _FACT_KINDS and isinstance(fact, str) and signature.fits(kind, fact):
        rows.append((kind + ':' + _word_key(fact), fact, None))
    if (fact and not stressed and not snapshot.get("quiet") and "\n" not in fact and "?" not in fact
            and len(fact.split()) <= (12 if brief else 30)):
        from services.mind import writers_room

        approved = [(f"approved:{item['id']}", item["template"].replace("{fact}", fact, 1), None)
                    for item in writers_room.approved_templates(kind, band)
                    if boss or ", Boss" not in item["template"]]
        approved = [row for row in approved if len(row[1].split()) <= (12 if brief else 30)]
        rng.shuffle(approved)
        rows = approved + rows

    if not brief and (callback := _callback(kind, fields, situation, snapshot, now, rng)):
        identity, sentence = callback
        rows = [(template, line + " " + sentence, identity) for template, line, _ in rows
                if len((line + " " + sentence).split()) <= 30] + rows
    rows = [row for row in rows if signature.fits(kind, row[1])]
    phrases = _phrases(kind, situation, snapshot, now, live)
    return _choose(rows, now, track_opener=kind not in {'heads_up', 'mistake_owned'}, phrases=phrases, kind=kind) if rows else None
