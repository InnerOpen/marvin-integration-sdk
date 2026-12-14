"""Read a provider's logo from its package data.

A provider names its logo with ``IntegrationProvider.logo`` — a path relative to the package the
provider class lives in (``"logo.svg"``) — and ships the file as package data. ``load_logo`` reads it
through ``importlib.resources``, so it works from a wheel, a zip or an editable checkout alike.

The SDK finds and reads the file. Whatever renders it (Marvin core) is the security boundary and must validate the
bytes before serving them; ``logo_problems`` mirrors core's rules so a plugin's tests (the conformance kits) can say
beforehand that core would refuse its logo.
"""

from __future__ import annotations

import re
import sys
from importlib import resources
from pathlib import PurePosixPath

LOGO_CONTENT_TYPES = {".svg": "image/svg+xml", ".png": "image/png"}
MAX_LOGO_BYTES = 64 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_SVG_BANNED = [
    (re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE), "DOCTYPE/ENTITY declaration"),
    (re.compile(r"<script", re.IGNORECASE), "<script>"),
    (re.compile(r"<foreignObject", re.IGNORECASE), "<foreignObject>"),
    (re.compile(r"(?<![\w:-])on[a-z]+\s*=", re.IGNORECASE), "on* event attribute"),
    (re.compile(r"javascript:", re.IGNORECASE), "javascript: URL"),
]
_HREF = re.compile(r"""(?<![\w-])(?:xlink:)?href\s*=\s*(["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)
_CSS_URL = re.compile(r"""url\(\s*["']?\s*([^"')\s]*)""", re.IGNORECASE)
_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?["']?\s*([^"')\s;]*)""", re.IGNORECASE)


def logo_problems(name: str, data: bytes) -> list[str]:
    """Why Marvin core would refuse the logo file ``name`` holding ``data``; empty when it would serve it: at most
    64 KB; a PNG starts with the PNG signature; an SVG has no DOCTYPE/ENTITY, ``<script``, ``<foreignObject``,
    ``on*=`` attribute, ``href`` other than ``#fragment``, ``javascript:``, or ``url(...)``/``@import`` pointing
    anywhere but ``#fragment``."""
    problems = []
    if len(data) > MAX_LOGO_BYTES:
        problems.append(f"{len(data)} bytes is over the {MAX_LOGO_BYTES}-byte limit")
    if name.lower().endswith(".png"):
        if not data.startswith(_PNG_SIGNATURE):
            problems.append("PNG without the PNG signature")
    elif name.lower().endswith(".svg"):
        text = data.decode("utf-8", errors="replace")
        problems += [why for pattern, why in _SVG_BANNED if pattern.search(text)]
        problems += [f"external href {v!r}" for _, v in _HREF.findall(text) if not v.strip().startswith("#")]
        problems += [f"url() to {v!r}" for v in _CSS_URL.findall(text) if not v.startswith("#")]
        problems += [f"@import of {v!r}" for v in _IMPORT.findall(text) if not v.startswith("#")]
    else:
        problems.append("not an .svg or .png")
    return problems


def _package_of(provider) -> str | None:
    cls = provider if isinstance(provider, type) else type(provider)
    module = sys.modules.get(cls.__module__)
    package = getattr(module, "__package__", None) if module is not None else None
    if package:
        return package
    # A top-level module (no package) has nothing to read package data from.
    return cls.__module__.rpartition(".")[0] or None


def load_logo(provider) -> tuple[bytes, str] | None:
    """``(bytes, content_type)`` for the provider's declared logo, or None when it declares none, the
    file is missing, unreadable, outside its package, or not ``.svg``/``.png``. Accepts the provider
    class or an instance. Never raises."""
    logo = getattr(provider, "logo", "") or ""
    if not isinstance(logo, str) or not logo.strip():
        return None
    path = PurePosixPath(logo.strip())
    content_type = LOGO_CONTENT_TYPES.get(path.suffix.lower())
    if content_type is None or path.is_absolute() or ".." in path.parts or "\\" in logo:
        return None
    package = _package_of(provider)
    if package is None:
        return None
    try:
        resource = resources.files(package).joinpath(*path.parts)
        if not resource.is_file():
            return None
        return resource.read_bytes(), content_type
    except Exception:  # noqa: BLE001 — a broken logo must never break the provider
        return None


def check_logo(provider) -> list[str]:
    """What is wrong with the logo ``provider`` declares; empty when it declares none or core would serve it."""
    declared = getattr(provider, "logo", "") or ""
    if not declared:
        return []
    found = load_logo(provider)
    if found is None:
        return [f"{declared!r} is not a readable .svg or .png in the provider's package"]
    return logo_problems(declared.strip(), found[0]) if found[0] else [f"{declared!r} is empty"]
