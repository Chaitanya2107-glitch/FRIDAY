import asyncio
from datetime import datetime

import pytest

from core.config import config
from services.automation import intent, modes, personality
from services.proactive import timetable

TUESDAY = datetime(2026, 9, 29, 10, 0)


@pytest.fixture
def sarcastic():
    personality.path.write_text('{"off": false}')


def test_command_reply_stays_plain_in_study_mode(sarcastic, monkeypatch):
    modes.begin("study", None, "")
    monkeypatch.setattr(intent.system, 'open_app', lambda app: 'Opening Steam.')
    monkeypatch.setattr(intent.system, 'list_apps', lambda: ['steam'])

    assert asyncio.run(intent.try_system_action('open steam', 'ollama')).message == 'Opening Steam.'
    assert personality.run({'action': 'sarcasm_off'}) == 'Serious mode is on.'


def test_game_toast_once_per_session(sarcastic):
    modes.begin("study", None, "")
    assert personality.game_toast("steam", TUESDAY) == "steam is open during study mode."
    assert personality.game_toast("steam", TUESDAY) is None
    assert personality.game_toast("notepad", TUESDAY) is None


def test_prompt_has_persona_and_the_moment(sarcastic):
    modes.begin("study", None, "")
    assert 'call the user "Boss"' in config.SYSTEM_PROMPT and "study mode is on" in config.SYSTEM_PROMPT
    personality.run({"action": "sarcasm_off"})
    assert "Boss" not in config.SYSTEM_PROMPT and "Right now" not in config.SYSTEM_PROMPT


@pytest.mark.parametrize("text, action", [("be serious", "sarcasm_off"), ("sarcasm on", "sarcasm_on"),
                                          ("roast me", "roast_me"), ("no more jokes", "sarcasm_off")])
def test_commands(text, action):
    assert personality.match_personality_command(text)["action"] == action


def test_personal_assistant_role_survives_custom_prompt_and_serious_mode(monkeypatch):
    monkeypatch.setenv("SYSTEM_PROMPT", "Keep replies very brief.")
    personality.run({"action": "sarcasm_off"})
    prompt = config.SYSTEM_PROMPT
    assert "Keep replies very brief." in prompt
    assert "primary role is the user's personal assistant" in prompt
    assert "schedule, commitments" in prompt
    assert "when the user asks" in prompt and "unverified interpretations" in prompt
    assert "Boss" not in prompt


def test_timetable_is_a_plan_not_observed_attendance(sarcastic):
    timetable._save([{"day": "tuesday", "start": "09:30", "end": "10:30", "subject": "DBMS", "room": None}])
    prompt = personality.now_line(TUESDAY)
    assert "DBMS is scheduled until" in prompt
    assert "attendance is unobserved" in prompt
    assert "they're in DBMS" not in prompt
