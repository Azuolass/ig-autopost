import json
import pathlib
import random

import pytest

from autopost.comments import Matcher, combine, decide

DATA = json.loads((pathlib.Path(__file__).resolve().parent.parent / "replies" / "templates.json").read_text())
M = Matcher(DATA)
RNG = random.Random(1)


def ids(text):
    return decide(text, M, RNG)[1]


@pytest.mark.parametrize("text, expected", [
    ("how much is this?", ["price"]),
    ("Price?", ["price"]),
    ("what sizes do you have", ["sizes"]),
    ("do you ship to Canada?", ["worldwide"]),
    ("do you ship to the US?", ["usa", "worldwide"]),
    ("Is this canvas or a poster", ["canvas_or_poster"]),
    ("framed?", ["framed"]),
    ("where can I buy this", ["where_to_buy"]),
    ("I need this for my gym 🔥", ["where_to_buy"]),
    ("link?", ["where_to_buy"]),
    ("can I get a custom size 72x48?", ["custom_size"]),
    ("my canvas arrived damaged", ["damaged"]),
    ("where is my order??", ["where_is_my_order"]),
    ("how long does shipping take to USA", ["usa", "shipping_time"]),
    ("how long does it take to ship to Canada", ["shipping_time", "worldwide"]),
    ("any discount code?", ["discount"]),
    ("how much and how long to ship?", ["price", "shipping_time"]),
])
def test_template_matching(text, expected):
    assert ids(text) == expected


def test_praise_and_noise():
    assert ids("🔥🔥🔥") == ["emoji"]
    assert ids("this goes hard") == ["emoji"]
    assert ids("this piece goes so hard") == ["praise"]
    assert decide("ok", M, RNG)[3] == "emoji"
    reply, _, alert, reason = decide("who is the guy in the picture?", M, RNG)
    assert reply is None and alert and reason == "unanswered question"


def test_spam_is_ignored_even_with_trigger_words():
    assert decide("Promote it on @bestpage for a low price", M, RNG)[3] == "spam"
    assert decide("nice! check https://spam.example", M, RNG)[3] == "spam"


def test_issue_templates_alert_people():
    reply, _, alert, _ = decide("I want a refund", M, RNG)
    assert reply and alert
    assert decide("how much?", M, RNG)[2] is False


def test_combined_reply_has_shop_link_once():
    text = decide("how much and what sizes?", M, RNG)[0]
    assert text.count("link in bio") == 1
    assert "18x12" in text and "depends on the size" in text


def test_all_replies_fit_in_a_comment():
    for t in DATA["templates"]:
        assert len(t["reply"]) < 400
        assert "Send us your" not in t["reply"]  # public comment: always 'send us a DM'


def test_unclear_sentence_gets_no_emoji():
    import random
    for t in ["Average slogan of pro-slavery company owners🥀",
              "Will Smith shouldn’t be on keep your composure."]:
        reply, _, notify, why = decide(t, M, random.Random(0))
        assert reply is None and notify and why == "unclear sentence"


@pytest.mark.parametrize("text", [
    "u support us —> we support u",
    "@successhunters.prints u support us —> we support u",
    "much love and support from Texas",
    "this helps me stay locked in",
])
def test_friendly_support_is_not_a_support_ticket(text):
    reply, found, alert, _ = decide(text, M, RNG)
    assert "support" not in found
    assert not alert
    assert "order number" not in (reply or "")


@pytest.mark.parametrize("text", [
    "how can I contact customer service?",
    "I need help with my order",
    "can someone help me",
    "what's your email",
])
def test_real_support_requests_still_get_support(text):
    assert "support" in ids(text)


@pytest.mark.parametrize("text", [
    "great support team on your page",
    "love the support team energy",
])
def test_support_template_needs_a_real_request(text):
    assert "support" not in ids(text)
