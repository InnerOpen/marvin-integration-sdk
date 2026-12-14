"""What a plugin needs to know about the media it passes on."""

from __future__ import annotations


def sniff_image(data: bytes) -> str | None:
    """The MIME type of a JPEG, PNG, GIF or WebP, read from its first bytes, or None for anything else. For hosts that
    serve pictures with a wrong or missing ``Content-Type``; a network that takes fewer formats filters the answer."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None
