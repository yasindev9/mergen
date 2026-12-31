"""Lightweight JSON-based UI internationalization (`tr` / `en`) for mergen CLI."""

from __future__ import annotations

import json
import re
import tomllib
from functools import lru_cache
from pathlib import Path

from mergen.domain.errors import ConfigError

DEFAULT_LANGUAGE = "en"
SUPPORTED_LANGUAGES: dict[str, str] = {
    "tr": "Türkçe",
    "en": "English",
}
_LOCALES_DIR = Path(__file__).parent / "locales"
_UI_SECTION_RE = re.compile(r"(?ms)^\[ui\][ \t]*\r?\n(.*?)(?=^\[|\Z)")
_LANG_LINE_RE = re.compile(r'(?m)^language\s*=\s*["\'][^"\']*["\'][ \t]*$')
_active_language: str = DEFAULT_LANGUAGE


@lru_cache(maxsize=8)
def load_catalog(lang: str) -> dict[str, str]:
    """Load and cache a flat key-value JSON locale catalog."""
    code = lang.strip().lower()
    path = _LOCALES_DIR / f"{code}.json"
    if not path.exists():
        path = _LOCALES_DIR / f"{DEFAULT_LANGUAGE}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError(f"Geçersiz dil dosyası: {path}")
    return {str(k): str(v) for k, v in raw.items()}


def get_active_language() -> str:
    return _active_language


def set_active_language(lang: str) -> str:
    code = lang.strip().lower()
    if code not in SUPPORTED_LANGUAGES:
        code = DEFAULT_LANGUAGE
    global _active_language
    _active_language = code
    return code


def t(key: str, *, lang: str | None = None, **kwargs: object) -> str:
    """Translate a UI key with fallback to default English catalog and raw key."""
    chosen = (lang or _active_language).strip().lower()
    text = load_catalog(chosen).get(key)
    if text is None and chosen != DEFAULT_LANGUAGE:
        text = load_catalog(DEFAULT_LANGUAGE).get(key)
    if text is None:
        return key
    if kwargs:
        return text.format(**kwargs)
    return text


def get_language(config_path: Path | None) -> str:
    """Read `[ui].language` from config.toml, defaulting to `en` when absent."""
    if config_path is None or not config_path.exists():
        return DEFAULT_LANGUAGE
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return DEFAULT_LANGUAGE
    ui_cfg = data.get("ui")
    if isinstance(ui_cfg, dict):
        raw = str(ui_cfg.get("language", DEFAULT_LANGUAGE)).strip().lower()
        if raw in SUPPORTED_LANGUAGES:
            return raw
    return DEFAULT_LANGUAGE


def set_language(config_path: Path, lang: str) -> str:
    """Persist `[ui].language` in config.toml while preserving comments and other keys."""
    code = lang.strip().lower()
    if code not in SUPPORTED_LANGUAGES:
        supported = ", ".join(sorted(SUPPORTED_LANGUAGES))
        raise ConfigError(f"Desteklenmeyen dil: {lang!r} (desteklenenler: {supported})")

    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(f'[ui]\nlanguage = "{code}"\n', encoding="utf-8")
        return set_active_language(code)

    content = config_path.read_text(encoding="utf-8")
    section_match = _UI_SECTION_RE.search(content)
    if section_match:
        body = section_match.group(1)
        if _LANG_LINE_RE.search(body):
            new_body = _LANG_LINE_RE.sub(f'language = "{code}"', body, count=1)
        else:
            sep = "" if (not body or body.endswith("\n")) else "\n"
            new_body = f'{body}{sep}language = "{code}"\n'
        updated = content[: section_match.start(1)] + new_body + content[section_match.end(1) :]
    else:
        sep = "" if content.endswith("\n\n") else ("\n" if content.endswith("\n") else "\n\n")
        updated = f'{content}{sep}[ui]\nlanguage = "{code}"\n'

    config_path.write_text(updated, encoding="utf-8")
    return set_active_language(code)


__all__ = [
    "DEFAULT_LANGUAGE",
    "SUPPORTED_LANGUAGES",
    "get_active_language",
    "get_language",
    "load_catalog",
    "set_active_language",
    "set_language",
    "t",
]
