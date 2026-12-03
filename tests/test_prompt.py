import re
from pathlib import Path

import pytest

PROMPT = (Path(__file__).resolve().parents[1] / "agent/system_prompt.md").read_text("utf-8")
HARD_CODED_HOURS = [
    r"\b\d{1,2}(:\d{2})?\s?(AM|PM|A\.M\.|P\.M\.)\b",  # 8 AM, 6:00 PM
    r"\b\d{1,2}:\d{2}\b",  # 09:00
    r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?\s*(-|–|to|through)\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun)",  # Mon-Fri
    r"\bclosed (on )?(Sundays?|Saturdays?|Mondays?)\b",
]


@pytest.mark.parametrize("pattern", ["vice city", "YOUR-NGROK-ID", "America/New_York", "Miami"])
def test_prompt_has_no_hard_coded_shop_facts(pattern):
    assert pattern.lower() not in PROMPT.lower()


@pytest.mark.parametrize("pattern", HARD_CODED_HOURS)
def test_prompt_has_no_hard_coded_hours(pattern):
    assert re.search(pattern, PROMPT, re.IGNORECASE) is None


@pytest.mark.parametrize(
    "variable",
    [
        "shop_name",
        "shop_city",
        "shop_address",
        "hours_text",
        "services_text",
        "persona_name",
        "features_text",
        "shop_timezone",
        "languages_text",
        "call_start_local",
        "callback_text",
    ],
)
def test_prompt_uses_shop_dynamic_variables(variable):
    assert "{{" + variable + "}}" in PROMPT


def test_prompt_avoids_per_turn_system_time():
    # {{system__time}} follows the agent's single time zone and changes every turn.
    assert "{{system__time}}" not in PROMPT


def test_persona_name_is_not_hard_coded():
    assert '"Bear,"' not in PROMPT
    assert "this is Bear" not in PROMPT


ALL_OFF = {"sms_confirmations": False, "tow_dispatch": False, "photo_texting": False}
ALL_ON = {"sms_confirmations": True, "tow_dispatch": True, "photo_texting": True}
# Promises that are only true when a feature is on (or never true, like "24/7").
PHOTO_PROMISES = ["text photos", "text them photos", "text us photos"]
TOW_PROMISES = ["15 minutes", "dispatcher will call", "dispatch calls back"]
NEVER = ["24/7", "calendar works"]


def rendered_prompt(features, callback_languages=("en",)):
    from datetime import UTC, datetime

    from bear.initiation import shop_initiation
    from bear.shops import ShopConfig
    from test_shop_config import config

    shop = ShopConfig.model_validate(config(features=features, callback_languages=list(callback_languages)))
    variables = shop_initiation(shop, datetime(2026, 12, 1, 15, tzinfo=UTC)).dynamic_variables.model_dump()
    text = PROMPT
    for name, value in variables.items():
        text = text.replace("{{" + name + "}}", str(value))
    assert "{{" not in text.replace("{{system__", "")
    return text.lower()


@pytest.mark.parametrize("phrase", PHOTO_PROMISES + TOW_PROMISES + NEVER)
def test_no_false_promises_when_features_are_off(phrase):
    assert phrase.lower() not in rendered_prompt(ALL_OFF)


@pytest.mark.parametrize("phrase", NEVER)
def test_never_promises_a_24_7_calendar(phrase):
    assert phrase.lower() not in rendered_prompt(ALL_ON)


def test_features_off_prompt_gives_the_fallbacks():
    text = rendered_prompt(ALL_OFF)
    assert "the shop will call you back as soon as possible" in text
    assert "call 911" in text
    assert "bring photos to the estimate" in text
    assert "i can book you for the next open slot" in text


def test_features_on_prompt_keeps_the_real_promises():
    text = rendered_prompt(ALL_ON)
    assert "text photos" in text
    assert "15 minutes" in text


# Fla. Stat. 934.03: every greeting says the call may be recorded before asking anything.
NOTICES = {"en": "may be recorded", "es": "puede ser grabada", "fr": "peut être enregistré", "ht": "ka anrejistre"}


def first_messages_in_prompt():
    rows = re.findall(r"^\| \*\*(en|es|fr|ht)\*\*[^|]*\| `([^`]+)` \|$", PROMPT, re.MULTILINE)
    return dict(rows)


def test_prompt_lists_a_first_message_per_language():
    assert set(first_messages_in_prompt()) == set(NOTICES)


@pytest.mark.parametrize("language", sorted(NOTICES))
def test_prompt_first_message_gives_the_recording_notice_first(language):
    message = first_messages_in_prompt()[language]
    question = min(i for i in (message.find("?"), message.find("¿")) if i >= 0)
    assert 0 <= message.lower().find(NOTICES[language]) < question


def test_prompt_repeats_the_recording_notice_on_the_first_language_switch():
    text = PROMPT.lower()
    assert "first time you switch language" in text
    assert "recording notice" in text
    assert "once in the new language" in text


def test_french_first_message_is_french_only():
    assert first_messages_in_prompt()["fr"] == (
        "Bonjour, vous êtes bien chez {{shop_name}}, je suis {{persona_name}}. "
        "Juste pour vous le dire, l'appel peut être enregistré. Comment puis-je vous aider ?"
    )


AI_TELLS = ("ai assistant", "virtual assistant", "asistente virtual", "assistant virtuel", "asistan vityèl")


@pytest.mark.parametrize("language", sorted(NOTICES))
def test_prompt_first_message_does_not_volunteer_ai(language):
    message = first_messages_in_prompt()[language].lower()
    assert not any(tell in message for tell in AI_TELLS)


def test_prompt_does_not_volunteer_ai_but_answers_truthfully_if_asked():
    text = PROMPT.lower()
    assert "don't volunteer" in text
    assert "real person" in text
    assert "answer truthfully" in text
    assert "ai assistant" in text
    assert "never claim to be a human" in text
    assert "keep helping" in text
    assert "casual" in text
    assert "contractions" in text


CREOLE_CALLBACK_PROMISE = "ki pale kreyòl ap rele w tounen"


def test_static_prompt_never_promises_a_creole_callback():
    assert CREOLE_CALLBACK_PROMISE not in PROMPT.lower()


def test_creole_callback_is_not_promised_when_unstaffed():
    text = rendered_prompt(ALL_OFF, ["en", "es"])
    assert CREOLE_CALLBACK_PROMISE not in text
    assert "garaj la ap rele w tounen" in text
    assert "staff can call back in english and spanish." in text


def test_creole_callback_is_promised_when_staffed():
    assert CREOLE_CALLBACK_PROMISE in rendered_prompt(ALL_OFF, ["en", "ht"])


def test_prompt_offers_a_real_person_when_asked_about_ai():
    text = PROMPT.lower()
    assert "offer them a real person in the same breath" in text
    assert "a transfer if the shop is open, or a message for staff if it's closed" in text
    assert "lead with that offer" in text
    assert "takes you up on your offer of a real person" in text


def test_prompt_handles_rude_callers_without_scolding_and_never_jokes_on_safety_calls():
    text = PROMPT.lower()
    assert "don't scold" in text
    assert "quip back lightly, and keep helping" in text
    assert "no jokes at all on a safety problem" in text
    assert "never make up a fact, a price, or a promise for the sake of a joke" in text


def test_prompt_never_reasks_for_information_and_never_wraps_up_early():
    text = PROMPT.lower()
    assert "never ask for it again" in text
    assert "keep all five" in text
    assert "never wrap up early" in text
    assert "one short, warm goodbye" in text


def test_prompt_drops_filler_words_for_safety_calls_and_read_backs():
    text = PROMPT.lower()
    assert "drop all of that when it's a safety or tow call" in text
    assert "don't translate english filler words" in text
