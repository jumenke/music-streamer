"""Texts in German and English: web interface, messages for people and the log.

The translations live in lang/<language>.json, one flat dictionary per language:
ui.*      web interface (sent to the browser)
msg.*     messages from the server for people (sent to the browser and translated there,
          so everyone sees them in their own language)
log.*     log messages, in the language of the server (setting LANGUAGE)
server.*  other texts the server shows in its own language (e.g. on a speaker's display)

Placeholders are written {name}. A key with the suffix _one is used instead when the
parameter n is 1 (singular).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

LANG_DIR = Path(__file__).resolve().parent / "lang"
LANGUAGES = ("de", "en")
FALLBACK = "en"
COOKIE = "ms-lang"
CLIENT_PREFIXES = ("ui.", "msg.")

CATALOGS: dict[str, dict[str, str]] = {
    lang: json.loads((LANG_DIR / f"{lang}.json").read_text(encoding="utf-8")) for lang in LANGUAGES
}

_server_language = FALLBACK


class _Params(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def translate(lang: str, key: str, params: dict | None = None) -> str:
    catalog = CATALOGS.get(lang) or CATALOGS[FALLBACK]
    params = params or {}
    if params.get("n") == 1 and f"{key}_one" in catalog:
        key = f"{key}_one"
    text = catalog.get(key) or CATALOGS[FALLBACK].get(key) or key
    values = _Params()
    for name, value in params.items():
        if isinstance(value, Message):
            value = value.text(lang)
        elif isinstance(value, dict) and "key" in value:
            value = translate(lang, str(value["key"]), value.get("params") or {})
        values[name] = value
    return text.format_map(values)


class Message:
    """A text for people: key and parameters. It is translated for every reader separately."""

    __slots__ = ("key", "params")

    def __init__(self, key: str, **params):
        self.key = key
        self.params = params

    def text(self, lang: str) -> str:
        return translate(lang, self.key, self.params)

    def to_json(self) -> dict:
        params = {name: value.to_json() if isinstance(value, Message) else value for name, value in self.params.items()}
        return {"key": self.key, "params": params}

    def __str__(self) -> str:
        return self.text(_server_language)

    def __repr__(self) -> str:
        return f"Message({self.key!r}, {self.params!r})"


class TextError(Exception):
    """Base class for errors whose message is meant for people (shown in the web interface)."""

    def __init__(self, key: str | Message, **params):
        self.message = key if isinstance(key, Message) else Message(key, **params)
        super().__init__(self.message.key)

    def __str__(self) -> str:
        return str(self.message)


def message_text(value, lang: str) -> str:
    """Text of a stored message: a dictionary {key, params} or (from older versions) plain text."""
    if isinstance(value, Message):
        return value.text(lang)
    if isinstance(value, dict) and "key" in value:
        return translate(lang, str(value["key"]), value.get("params") or {})
    return "" if value is None else str(value)


def system_language() -> str:
    """Language of the operating system (LC_ALL, LC_MESSAGES, LANG, LANGUAGE), otherwise English."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        value = os.environ.get(name, "").strip().lower()
        if value:
            base = value.split(":")[0][:2]
            return base if base in LANGUAGES else FALLBACK
    return FALLBACK


def resolve(setting: str | None) -> str:
    """The setting LANGUAGE (auto, de, en) as a language for the server."""
    return setting if setting in LANGUAGES else system_language()


def set_server_language(lang: str) -> None:
    global _server_language
    _server_language = lang if lang in LANGUAGES else FALLBACK


def server_language() -> str:
    return _server_language


def log_text(key: str, **params) -> str:
    """A text in the language of the server (log, speaker displays)."""
    return translate(_server_language, key, params)


def from_accept_language(header: str | None) -> str | None:
    """The first supported language from an Accept-Language header, by preference."""
    choices = []
    for position, part in enumerate((header or "").split(",")):
        tag, _, rest = part.strip().partition(";")
        quality = 1.0
        if rest.strip().startswith("q="):
            try:
                quality = float(rest.strip()[2:])
            except ValueError:
                quality = 0.0
        base = tag.strip().lower()[:2]
        if base in LANGUAGES and quality > 0:
            choices.append((-quality, position, base))
    return min(choices)[2] if choices else None


def pick_language(cookie: str | None, accept: str | None, setting: str | None) -> str:
    """Language for one browser: its own choice (cookie), else the setting, else the browser language."""
    if cookie in LANGUAGES:
        return cookie
    if setting in LANGUAGES:
        return setting
    return from_accept_language(accept) or FALLBACK


def client_texts(lang: str) -> dict[str, str]:
    catalog = CATALOGS.get(lang) or CATALOGS[FALLBACK]
    return {key: value for key, value in catalog.items() if key.startswith(CLIENT_PREFIXES)}
