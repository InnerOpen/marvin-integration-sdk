"""Marvin's shared social capabilities (``social.post``, ``social.comments``, ``social.reply``…), written once.

Marvin core defines the contract; every social network's plugin declares actions for it with the same shape and its own
words. ``social_action`` builds the declaration: the shape comes from here, the descriptions, limits and defaults from
the plugin. Beside it are the pieces the plugins' action code shares: reading a yes/no argument, a timestamp, and the
comments cursor for networks that page by time.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime

from .base import ProviderAction

__all__ = [
    "SOCIAL_KINDS",
    "decode_cursor",
    "encode_cursor",
    "flag",
    "page_after",
    "parse_timestamp",
    "social_action",
]

# ---- the action declarations --------------------------------------------------------------------------------------


def _string() -> dict:
    return {"type": "string"}


def _boolean(**more) -> dict:
    return {"type": "boolean", **more}


def _nullable() -> dict:
    return {"type": ["string", "null"]}


def _object(properties: dict, **more) -> dict:
    return {"type": "object", "properties": properties, **more}


def _post() -> tuple[dict, tuple, dict]:
    strings = {"type": "array", "items": _string()}
    inputs = {"text": _string(), "images": dict(strings), "alt": dict(strings), "link": _string(), "dry_run": _boolean(default=False)}
    outputs = {"posted": _boolean(), "post_id": _nullable(), "url": _nullable(), "network": _string(), "would_post": {"type": "object"}}
    return inputs, ("text",), outputs


def _comments() -> tuple[dict, tuple, dict]:
    inputs = {"since": _string(), "limit": {"type": "integer", "minimum": 1}, "kinds": {"type": "array", "items": _string()}}
    author = _object({"id": _string(), "handle": _string(), "name": _string()})
    item = _object(
        {
            "id": _string(),
            "kind": _string(),
            "post_id": _nullable(),
            "post_url": _nullable(),
            "author": author,
            "text": _string(),
            "created_at": {"type": "string", "description": "ISO 8601, UTC."},
            "url": _nullable(),
            "network": _string(),
        }
    )
    return inputs, (), {"items": {"type": "array", "items": item}, "cursor": _string()}


def _reply() -> tuple[dict, tuple, dict]:
    inputs = {"comment_id": _string(), "text": _string(), "private": _boolean(default=True), "dry_run": _boolean(default=False)}
    outputs = {
        "replied": _boolean(),
        "reply_id": _nullable(),
        "private": _boolean(),
        "url": _nullable(),
        "network": _string(),
        "would_reply": {"type": "object"},
    }
    return inputs, ("comment_id", "text"), outputs


def _like() -> tuple[dict, tuple, dict]:
    return {"comment_id": _string()}, ("comment_id",), {"liked": _boolean(), "network": _string()}


def _hide() -> tuple[dict, tuple, dict]:
    return {"comment_id": _string(), "hidden": _boolean(default=True)}, ("comment_id",), {"hidden": _boolean(), "network": _string()}


def _delete_comment() -> tuple[dict, tuple, dict]:
    return {"comment_id": _string()}, ("comment_id",), {"deleted": _boolean(), "network": _string()}


def _repost() -> tuple[dict, tuple, dict]:
    return {"post_id": _string()}, ("post_id",), {"reposted": _boolean(), "url": _nullable(), "network": _string()}


def _message() -> tuple[dict, tuple, dict]:
    to = _object({"id": _string(), "handle": _string()}, additionalProperties=False)
    inputs = {"to": to, "text": _string(), "dry_run": _boolean(default=False)}
    outputs = {"sent": _boolean(), "message_id": _nullable(), "network": _string(), "would_send": {"type": "object"}}
    return inputs, ("to", "text"), outputs


def _inbox_items() -> tuple[dict, tuple, dict]:
    return {"payload": {"type": "object"}}, ("payload",), {"items": {"type": "array"}}


# kind -> (its schemas, whether a person approves it first). The capability is "social.<kind>".
_KINDS: dict[str, tuple[Callable[[], tuple[dict, tuple, dict]], bool]] = {
    "post": (_post, True),
    "comments": (_comments, False),
    "reply": (_reply, True),
    "like": (_like, False),
    "hide": (_hide, False),
    "delete_comment": (_delete_comment, True),
    "repost": (_repost, True),
    "message": (_message, True),
    "inbox_items": (_inbox_items, False),
}
SOCIAL_KINDS = tuple(_KINDS)


def _merge(properties: dict, overrides: Mapping[str, Mapping]) -> None:
    """Add each override to the property its dotted path names (``to.id``, ``items.author.id``), through objects and
    array items. A path the shape does not have is a mistake, and raises ``KeyError``."""
    for path, extra in overrides.items():
        *parents, leaf = path.split(".")
        node = properties
        for name in parents:
            child = node[name]
            node = child["properties"] if "properties" in child else child["items"]["properties"]
        node[leaf].update(deepcopy(dict(extra)))


def social_action(
    kind: str,
    *,
    network: str,
    label: str,
    description: str,
    key: str = "",
    inputs: Mapping[str, Mapping] | None = None,
    outputs: Mapping[str, Mapping] | None = None,
    required_outputs: Sequence[str] = (),
) -> ProviderAction:
    """The ``ProviderAction`` for capability ``social.<kind>`` as ``network``'s plugin declares it.

    ``key`` is the action key saved workflows name (default: ``kind``). ``inputs`` and ``outputs`` add to a property of
    the shared schemas, by name or dotted path: ``{"text": {"description": "…"}, "to.id": {…}}``. ``network`` becomes the
    constant of every ``network`` output; ``required_outputs`` are the outputs the plugin promises.
    """
    shape, approval = _KINDS[kind]
    input_properties, required, output_properties = shape()
    _merge(input_properties, inputs or {})
    if kind == "comments":
        _merge(output_properties, {"items.network": {"const": network}})
    elif "network" in output_properties:
        _merge(output_properties, {"network": {"const": network}})
    _merge(output_properties, outputs or {})
    input_schema = {"type": "object", "properties": input_properties, "additionalProperties": False}
    if required:
        input_schema["required"] = list(required)
    output_schema: dict = {"type": "object", "properties": output_properties}
    if required_outputs:
        output_schema["required"] = list(required_outputs)
    return ProviderAction(
        key=key or kind,
        label=label,
        description=description,
        capability=f"social.{kind}",
        input_schema=input_schema,
        output_schema=output_schema,
        cost_hint="free",
        requires_approval=approval,
    )


# ---- arguments ----------------------------------------------------------------------------------------------------

_YES = ("true", "1", "yes", "y", "on")
_NO = ("false", "0", "no", "n", "off")


def flag(value, default: bool, refuse: Callable[[str], Exception]) -> bool:
    """A yes/no argument. A workflow template can hand over the string "false", which ``bool()`` reads as true. None or
    blank is "not given" (``default``). Any other word raises ``refuse(message)``, the plugin's own error: guessing wrong
    can make a private message public."""
    if value is None:
        return default
    if isinstance(value, str):
        word = value.strip().lower()
        if not word:
            return default
        if word in _YES or word in _NO:
            return word in _YES
        raise refuse(f"{value!r} is not yes or no.")
    return bool(value)


def parse_timestamp(value: str | None) -> datetime | None:
    """A network's timestamp, or None when it is absent or unreadable. Reads Meta's ``2026-09-24T18:03:11+0000`` as well
    as ISO 8601."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None


# ---- the comments cursor, for networks that page by time ----------------------------------------------------------


def encode_cursor(newest: str | None, ids_at_newest: list[str]) -> str:
    """The cursor is the newest created_at handed out plus the ids sharing that exact second, so a comment that
    lands in the same second as the last one returned is neither repeated nor lost. Opaque to callers."""
    raw = json.dumps({"t": newest, "ids": sorted(ids_at_newest)}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str | None, set[str]]:
    """``(newest created_at, ids at it)``; ``ValueError`` for anything ``encode_cursor`` did not make."""
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        newest, ids = data["t"], data["ids"]
        if newest is not None:
            datetime.fromisoformat(newest)
        return newest, {str(i) for i in ids}
    except (binascii.Error, ValueError, KeyError, TypeError, UnicodeDecodeError) as e:
        raise ValueError("The 'since' cursor is not one this plugin returned.") from e


def page_after(items: list[dict], since: str | None, limit: int) -> tuple[list[dict], str]:
    """The items (with ``id`` and ``created_at``) newer than the cursor, oldest→newest, at most ``limit``, and the cursor
    to ask with next time.

    With a cursor the *oldest* ``limit`` new items are returned, so a backlog drains in order without gaps. Without one
    (the first poll) the *newest* ``limit`` are, since older history is not what a poller starting now wants.
    """
    items = sorted(items, key=lambda i: (i["created_at"], i["id"]))
    seen_at, seen_ids = decode_cursor(since) if since else (None, set())
    if since and seen_at:
        items = [i for i in items if i["created_at"] > seen_at or (i["created_at"] == seen_at and i["id"] not in seen_ids)]
    page = items[:limit] if since else items[-limit:]
    if not page:
        return [], since or encode_cursor(None, [])
    newest = page[-1]["created_at"]
    ids = [i["id"] for i in page if i["created_at"] == newest]
    if newest == seen_at:
        ids += list(seen_ids)
    return page, encode_cursor(newest, ids)
