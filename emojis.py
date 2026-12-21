"""emojis.py -- shared constants.

Telegram premium emoji render as `<tg-emoji emoji-id="...">`; where we do not
have a verified id we fall back to the plain glyph so nothing renders as a
broken box.  Add ids here once, use the constant everywhere else.
"""

from __future__ import annotations

from typing import Dict

# verified ids
CHECK = {"glyph": "✅", "id": "5219899949281453881"}
WRITE = {"glyph": "✍️", "id": "5289930378885214069"}

# glyph-only (no verified id yet -- still renders fine)
_GLYPHS: Dict[str, str] = {
    "fire": "🔥", "bolt": "⚡", "heart": "💔", "star": "✨", "snow": "❄️",
    "paw": "🐾", "music": "🎶", "dice": "🎲", "butterfly": "🦋", "zzz": "💤",
    "refresh": "🔄", "ball": "🎱", "spider": "🕷️", "flag": "🏳️", "boom": "💥",
    "sparkle": "✨", "key": "🔑", "db": "🗄", "queue": "📋", "clock": "⏳",
    "lock": "🔒", "unlock": "🔓", "ban": "⛔️", "ok": "✅", "no": "❌",
    "up": "⬆️", "down": "⬇️", "left": "◀️", "right": "▶️", "gear": "⚙️",
    "money": "💰", "card": "💳", "chart": "📊", "doc": "📄", "folder": "📁",
    "search": "🔍", "peek": "👀", "wave": "👋", "rocket": "🚀", "shield": "🛡",
    "warn": "⚠️", "info": "ℹ️", "crown": "👑", "user": "👤", "bot": "🤖",
}

EMOJI: Dict[str, Dict[str, str]] = {k: {"glyph": v, "id": ""} for k, v in _GLYPHS.items()}
EMOJI["check"] = dict(CHECK)
EMOJI["write"] = dict(WRITE)


def glyph(name: str, default: str = "") -> str:
    return EMOJI.get(name, {}).get("glyph", default)


def tag(name: str) -> str:
    """HTML-safe emoji for parse_mode=HTML messages."""
    e = EMOJI.get(name)
    if not e:
        return default_safe(default="")
    if e.get("id"):
        return f'<tg-emoji emoji-id="{e["id"]}">{e["glyph"]}</tg-emoji>'
    return e["glyph"]


def default_safe(default: str = "") -> str:
    return default


# convenience constants used across handlers
OK = glyph("ok")
NO = glyph("no")
UP = glyph("up")
DOWN = glyph("down")
