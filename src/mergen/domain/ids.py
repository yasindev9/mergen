"""Deterministic ID generation, content hashing, and Turkish text normalization."""

from __future__ import annotations

import hashlib
import re

_TR_LOWER_MAP = str.maketrans(
    {
        "İ": "i",
        "I": "ı",
        "Ş": "ş",
        "Ğ": "ğ",
        "Ü": "ü",
        "Ö": "ö",
        "Ç": "ç",
    }
)

_LEGAL_SUFFIXES = (
    r"\ba\.?ş\.?\b",
    r"\bas\b",
    r"\bltd\.?\s*şti\.?\b",
    r"\bt\.?a\.?ş\.?\b",
    r"\binc\.?\b",
    r"\bcorp\.?\b",
    r"\bllc\.?\b",
)

_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\sçğıöşü]")
_SUFFIX_RE = re.compile("|".join(_LEGAL_SUFFIXES))


def compute_content_hash(payload: str | bytes) -> str:
    """Return full lowercase SHA-256 hex digest for raw payload content."""
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()


def deterministic_id(prefix: str, *parts: object) -> str:
    """Generate a stable, readable deterministic ID using SHA-256.

    Null values and surrounding whitespace are normalized so repeated runs
    produce identical identifiers without random UUIDs.
    """
    canonical_parts = [
        "" if part is None else str(part).strip()
        for part in parts
    ]
    raw_key = "\x1f".join((prefix, *canonical_parts))
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def normalize_name_tr(text: str) -> str:
    """Normalize an entity name for matching while keeping Turkish I/ı rules."""
    lowered = text.translate(_TR_LOWER_MAP).lower()
    without_suffix = _SUFFIX_RE.sub(" ", lowered)
    without_punct = _PUNCT_RE.sub(" ", without_suffix)
    return _WHITESPACE_RE.sub(" ", without_punct).strip()
