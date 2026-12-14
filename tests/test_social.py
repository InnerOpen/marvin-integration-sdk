"""The shared social action declarations, the yes/no reader and the time cursor."""

import json

import pytest

from marvin_integration_sdk.social import SOCIAL_KINDS, decode_cursor, encode_cursor, flag, page_after, parse_timestamp, social_action

APPROVED = {"post", "reply", "delete_comment", "repost", "message"}


@pytest.mark.parametrize("kind", SOCIAL_KINDS)
def test_every_kind_is_a_closed_free_action(kind):
    action = social_action(kind, network="net", label="L", description="D")
    assert (action.key, action.capability, action.cost_hint) == (kind, f"social.{kind}", "free")
    assert action.requires_approval is (kind in APPROVED)
    assert action.input_schema["additionalProperties"] is False
    assert set(action.input_schema.get("required", [])) <= set(action.input_schema["properties"])
    assert "required" not in action.output_schema
    json.dumps([action.input_schema, action.output_schema])


def test_overrides_reach_nested_properties_and_do_not_leak_into_the_next_action():
    kinds = {"enum": ["comment"]}
    action = social_action(
        "comments",
        network="net",
        label="L",
        description="D",
        key="read",
        inputs={"kinds": {"items": {"type": "string", **kinds}}},
        outputs={"items.author.id": {"description": "who"}},
        required_outputs=("items",),
    )
    item = action.output_schema["properties"]["items"]["items"]["properties"]
    assert action.key == "read" and item["author"]["properties"]["id"] == {"type": "string", "description": "who"}
    assert item["network"] == {"type": "string", "const": "net"}
    assert action.output_schema["required"] == ["items"]
    plain = social_action("comments", network="other", label="L", description="D")
    assert "description" not in plain.output_schema["properties"]["items"]["items"]["properties"]["author"]["properties"]["id"]


def test_message_overrides_by_path_and_a_wrong_path_is_an_error():
    action = social_action("message", network="n", label="L", description="D", inputs={"to.handle": {"description": "h"}})
    assert action.input_schema["properties"]["to"]["properties"]["handle"]["description"] == "h"
    with pytest.raises(KeyError):
        social_action("message", network="n", label="L", description="D", inputs={"recipient": {"description": "x"}})


@pytest.mark.parametrize(
    ("value", "expected"), [(None, True), ("", True), (" ", True), ("No", False), ("off", False), ("y", True), (0, False), (False, False)]
)
def test_flag(value, expected):
    assert flag(value, True, ValueError) is expected


def test_flag_raises_the_callers_error_for_any_other_word():
    class Mine(Exception):
        pass

    with pytest.raises(Mine, match="'maybe' is not yes or no."):
        flag("maybe", True, Mine)


def test_parse_timestamp():
    assert parse_timestamp("2026-09-24T18:03:11+0000") == parse_timestamp("2026-09-24T18:03:11+00:00")
    assert parse_timestamp("never") is None and parse_timestamp(None) is None


def test_cursor_pages_a_backlog_without_gaps_or_repeats():
    items = [{"id": i, "created_at": f"2026-01-0{day}T00:00:00+00:00"} for i, day in (("a", 1), ("b", 2), ("c", 2), ("d", 3))]
    first, cursor = page_after(items, None, 2)
    assert [i["id"] for i in first] == ["c", "d"]
    since = encode_cursor(items[0]["created_at"], ["a"])
    page, cursor = page_after(items, since, 1)
    assert [i["id"] for i in page] == ["b"]
    page, cursor = page_after(items, cursor, 10)
    assert [i["id"] for i in page] == ["c", "d"]
    assert page_after(items, cursor, 10) == ([], cursor)
    assert decode_cursor(cursor) == (items[3]["created_at"], {"d"})


@pytest.mark.parametrize("cursor", ["e30", "not a cursor", ""])
def test_a_foreign_cursor_is_refused(cursor):
    with pytest.raises(ValueError, match="not one this plugin returned"):
        decode_cursor(cursor)
