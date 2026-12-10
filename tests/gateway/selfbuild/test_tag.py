"""``parse_tag``: what counts as an ``@Hermes`` self-build request (protocol §1)."""

import pytest

from gateway.selfbuild.tag import parse_tag


@pytest.mark.parametrize("text,body,hint", [
    ("@Hermes fix this issue I found", "fix this issue I found", None),
    ("  @hermes, the picker flickers  ", "the picker flickers", None),
    ("@HERMES: the picker flickers", "the picker flickers", None),
    ("@Hermes app: the model picker flickers", "the model picker flickers", "app"),
    ("@Hermes android the model picker flickers", "the model picker flickers", "app"),
    ("@Hermes Compose, tabs overlap", "tabs overlap", "app"),
    ("@Hermes gateway cron jobs run twice", "cron jobs run twice", "gateway"),
    ("@Hermes server: restart loses the queue", "restart loses the queue", "gateway"),
    ("@Hermes dashboard: logs page is blank", "logs page is blank", "gateway"),
    ("@Hermes agent: tool output is cut", "tool output is cut", "gateway"),
    ("@Hermes\nthe picker flickers\nwhen it reloads", "the picker flickers\nwhen it reloads", None),
    ("@Hermes fix `@Hermes` parsing in ```code```", "fix `@Hermes` parsing in ```code```", None),
])
def test_tag_is_recognized(text, body, hint):
    request = parse_tag(text)
    assert request is not None
    assert (request.body, request.hint) == (body, hint)
    assert request.text == text.strip()


@pytest.mark.parametrize("text", ["@Hermes", "@hermes  ", "@Hermes:", "@Hermes app", "@Hermes gateway:"])
def test_bare_tag_has_an_empty_body(text):
    request = parse_tag(text)
    assert request is not None and request.body == ""


@pytest.mark.parametrize("text", [
    "email me @hermes later",
    "hey @Hermes fix this",
    "@HermesBot fix this",
    "@Hermes_ fix this",
    "@Hermes-agent is nice",
    "@Hermes.fix",
    "@Hermes's picker flickers",
    "`@Hermes` fix this",
    "```\n@Hermes fix this\n```",
    "```@Hermes fix this```",
    "~~~\n@Hermes fix\n~~~",
    "/epic @Hermes",
    "Hermes fix this",
    "@ Hermes fix this",
    "",
    "   ",
    None,
    42,
    ["@Hermes fix"],
])
def test_ordinary_text_is_not_a_tag(text):
    assert parse_tag(text) is None


def test_hint_word_must_be_a_whole_word():
    request = parse_tag("@Hermes application menu is slow")
    assert request.hint is None and request.body == "application menu is slow"
    request = parse_tag("@Hermes apps list is slow")
    assert request.hint is None
