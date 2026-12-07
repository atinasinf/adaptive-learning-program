# SPDX-License-Identifier: MIT
"""Canonical text normalization and collision-safe skill ID slugging."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

_SPECIAL_SLUG_TOKENS = (
    ("asp.net core", "asp_net_core"),
    (".net core", "dotnet_core"),
    (".net framework", "dotnet_framework"),
    (".net", "dotnet"),
    ("c++", "c_plus_plus"),
    ("c#", "c_sharp"),
    ("ci/cd", "ci_cd"),
)


def normalize_skill_name(name: str) -> str:
    """Normalize a skill label to NFC lowercase with collapsed whitespace."""
    cleaned = unicodedata.normalize("NFC", name or "").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def slugify_skill_id(name: str) -> str:
    """Build an ASCII-safe skill_id preserving Vietnamese đ->d and C#/C++/.NET tokens."""
    text = normalize_skill_name(name)
    if not text:
        raise ValueError("Skill name cannot be empty")
    text = text.replace("đ", "d").replace("Đ", "d")
    for token, replacement in _SPECIAL_SLUG_TOKENS:
        text = text.replace(token, replacement)
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")
    if not slug:
        raise ValueError(f"Could not produce a valid skill_id slug from {name!r}")
    return slug


def normalize_url(url: str) -> str:
    """Canonicalize HTTP(S) URL scheme/host, strip trailing path slash and fragment."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must use HTTP(S) and include a hostname")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), parsed.query, ""))
