"""The HTTP surface plugins use to reach external services.

Plugins receive a concrete implementation on ``ctx.http`` — the core supplies one with timeouts,
bounded retries, a size cap, and an SSRF guard. Plugins should prefer ``ctx.http`` over rolling
their own client so that safety is enforced in one place.

Beside the protocol are the small pieces every plugin needs around it (0.23.0): ``header`` and ``retry_after`` read a
response, ``encode_multipart`` builds the body ``HttpHelper`` has no ``files=`` for.
"""

from __future__ import annotations

import json as _json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, runtime_checkable


@dataclass
class Response:
    """A minimal HTTP response. Enough for the common integration cases; not a full client."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    content: bytes = b""

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return _json.loads(self.content)


@runtime_checkable
class HttpHelper(Protocol):
    """The blessed HTTP client handed to providers. Implemented by the core."""

    def get(self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 15) -> Response: ...

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15,
    ) -> Response: ...

    def put(
        self,
        url: str,
        *,
        json: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15,
    ) -> Response: ...

    def patch(
        self,
        url: str,
        *,
        json: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15,
    ) -> Response: ...

    def delete(self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 15) -> Response: ...


def header(resp: Response, name: str) -> str:
    """The response header ``name``, whatever its case, without surrounding blanks; ``""`` when it is absent."""
    wanted = name.lower()
    return next((str(v).strip() for k, v in (resp.headers or {}).items() if k.lower() == wanted), "")


def retry_after(resp: Response) -> float | None:
    """Seconds to wait, from a ``Retry-After`` header (delta-seconds or an HTTP date), or None when it says nothing
    readable. Never negative."""
    value = header(resp, "retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(name: str, default: str = "file") -> str:
    """A name safe inside a quoted ``Content-Disposition`` parameter, at most 100 characters."""
    cleaned = _UNSAFE_FILENAME.sub("_", name).strip("._")
    return cleaned[:100] or default


@dataclass(frozen=True)
class FormPart:
    """One part of a multipart/form-data body. ``filename`` and ``content_type`` are written only when given.

    ``name`` and ``filename`` go into the part's header as they are: pass anything that came from outside through
    ``safe_filename`` first.
    """

    name: str
    data: str | bytes
    filename: str | None = None
    content_type: str | None = None


def encode_multipart(parts: Iterable[FormPart]) -> tuple[bytes, str]:
    """``(body, Content-Type header value)`` for a multipart/form-data request, the parts in the order given. Send the
    body as ``data=``."""
    payloads = [(part, part.data if isinstance(part.data, bytes) else str(part.data).encode("utf-8")) for part in parts]
    boundary = f"marvin-{uuid.uuid4().hex}"
    while any(boundary.encode() in data for _, data in payloads):  # astronomically unlikely, but cheap to rule out
        boundary = f"marvin-{uuid.uuid4().hex}"
    body = bytearray()
    for part, data in payloads:
        disposition = f'form-data; name="{part.name}"'
        if part.filename is not None:
            disposition += f'; filename="{part.filename}"'
        head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\n"
        if part.content_type is not None:
            head += f"Content-Type: {part.content_type}\r\n"
        body += f"{head}\r\n".encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"
