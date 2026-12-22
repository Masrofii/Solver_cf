"""Premium Telegram custom-emoji ID lookup, driven by the owner's user session.

`/emojis KEYWORD` (and the menu button) searches Telegram's custom-emoji
catalogue through the same USER_SESSION credentials the drain thread uses,
and shows the matching emojis as buttons whose callback carries each
emoji's document ID — the exact value used in `tg://emoji?id=...` links
and `reactionCustomEmoji`.

The MTProto calls (layer 158, shipped in pyrogram 2.0.106):
    messages.searchCustomEmoji(emoticon, hash) -> EmojiList(document_id)
    messages.getCustomEmojiDocuments(document_id) -> [Document]

pyrogram is imported lazily (module import must stay safe on machines
without it); tests inject fake raw constructors through set_raw().
"""
from __future__ import annotations

import asyncio
import unicodedata
from typing import Any, Dict, List, Optional, Sequence

import tg_downloader

# Test seam: fake raw-function constructors (production code fills these
# lazily from pyrogram.raw.functions.messages).
_RAW: Dict[str, Any] = {}


def set_raw(name: str, ctor: Any) -> None:
    _RAW[name] = ctor


def clear_raw() -> None:
    _RAW.clear()


def _raw(name: str) -> Any:
    cls = _RAW.get(name)
    if cls is None:
        from pyrogram.raw.functions import messages as raw_messages  # lazy
        cls = _RAW[name] = getattr(raw_messages, name)
    return cls


class EmojiSessionError(RuntimeError):
    """The owner user session is missing/revoked — the feature is idle, not broken."""


def available() -> bool:
    """True when the env triple (session + api_id + api_hash) is configured."""
    return tg_downloader.session_configured()


def link(doc_id: int) -> str:
    return f"tg://emoji?id={doc_id}"


_SYMBOL_CATEGORIES = ("So", "Sm", "Sc")  # emoji/symbol unicode categories


def glyph(alt: Optional[str], fallback: str = "\U0001F50E") -> str:
    """Pick a display character for a button label from the emoji's name."""
    for ch in alt or "":
        if unicodedata.category(ch) in _SYMBOL_CATEGORIES:
            return ch
    return fallback


def chunk(seq: Sequence[Any], n: int = 4) -> List[List[Any]]:
    """Grid rows: `n` items each, last row short."""
    return [list(seq[i:i + n]) for i in range(0, len(seq), n)]


# Built-in premium-emoji bank: document IDs verified on Telegram via
# getCustomEmojiStickers read-back (harvested from the NexaMod clone's
# verified bank, 2026-11/12). Works with no user session at all — the
# fallback for keyword lookup when the session is missing or revoked.
BANK: List[Dict[str, Any]] = [
    {"id": 5363992034728229166, "name": "sparkles", "glyph": "✨"},
    {"id": 5172484558305625218, "name": "star", "glyph": "⭐"},
    {"id": 6030822047150512346, "name": "gift", "glyph": "🎁"},
    {"id": 5427168083074628963, "name": "gem", "glyph": "💎"},
    {"id": 5224607267797606837, "name": "bolt", "glyph": "⚡"},
    {"id": 5397782960512444700, "name": "pin", "glyph": "📌"},
    {"id": 5291914649481007565, "name": "money", "glyph": "💵"},
    {"id": 5963095996350074382, "name": "party", "glyph": "🥳"},
    {"id": 5445353829304387411, "name": "card", "glyph": "💳"},
    {"id": 5444856076954520455, "name": "receipt", "glyph": "🧾"},
    {"id": 5424972470023104089, "name": "fire", "glyph": "🔥"},
    {"id": 5231200819986047254, "name": "chart", "glyph": "📊"},
    {"id": 5879896690210639947, "name": "trash", "glyph": "🗑"},
    {"id": 5996812868308177363, "name": "edit", "glyph": "✂"},
    {"id": 5233599134019100925, "name": "wave", "glyph": "👋"},
    {"id": 5163555939772533093, "name": "list", "glyph": "📋"},
    {"id": 5296530055697017432, "name": "chat", "glyph": "💬"},
    {"id": 5465277190453085073, "name": "robot", "glyph": "🤖"},
    {"id": 5271604874419647061, "name": "link", "glyph": "🔗"},
    {"id": 5341715473882955310, "name": "settings", "glyph": "⚙"},
    {"id": 5874960879434338403, "name": "search", "glyph": "🔎"},
    {"id": 5931628549088744687, "name": "eye", "glyph": "👁"},
    {"id": 5319120041780726017, "name": "game", "glyph": "🎮"},
    {"id": 4956318888657683127, "name": "media", "glyph": "🖼"},
    {"id": 5888847530904522741, "name": "profile", "glyph": "🎭"},
    {"id": 5334544901428229844, "name": "info", "glyph": "ℹ"},
    {"id": 5920362373129967488, "name": "mic", "glyph": "🎙"},
    {"id": 5348337458754894202, "name": "question", "glyph": "❓"},
    {"id": 5206607081334906820, "name": "check", "glyph": "✔"},
    {"id": 5210952531676504517, "name": "cross", "glyph": "❌"},
    {"id": 4956214946154152674, "name": "note", "glyph": "📝"},
    {"id": 5447644880824181073, "name": "warn", "glyph": "⚠"},
    {"id": 5197288647275071607, "name": "shield", "glyph": "🛡"},
    {"id": 5260293700088511294, "name": "ban", "glyph": "⛔"},
    {"id": 6005986106703613755, "name": "video", "glyph": "📷"},
    {"id": 5361643005444899140, "name": "bell", "glyph": "🔔"},
    {"id": 5942877472163892475, "name": "people", "glyph": "👥"},
    {"id": 5879770735999717115, "name": "person", "glyph": "👤"},
    {"id": 5877536313623711363, "name": "back", "glyph": "⬅"},
    {"id": 4958980449826243126, "name": "plus", "glyph": "➕"},
    {"id": 5217822164362739968, "name": "crown", "glyph": "👑"},
    {"id": 5422439311196834318, "name": "idea", "glyph": "💡"},
    {"id": 5427113717378595836, "name": "zap", "glyph": "⚡"},
    {"id": 5163555939772533093, "name": "copy", "glyph": "📋"},
    {"id": 5879585266426973039, "name": "globe", "glyph": "🌐"},
]

_BANK_BY_ID: Dict[int, Dict[str, Any]] = {e["id"]: e for e in BANK}


def bank_entry(doc_id: int) -> Optional[Dict[str, Any]]:
    """Bank entry for a document ID, else None."""
    return _BANK_BY_ID.get(doc_id)


def catalog_search(keyword: str) -> List[Dict[str, Any]]:
    """Substring (case-insensitive) match over bank names + glyphs.

    Works fully offline — no user session, no network.
    """
    kw = (keyword or "").strip().lower()
    if not kw:
        return []
    return [e for e in BANK if kw in f"{e['name']} {e['glyph']}".lower()]


async def search(client: Any, keyword: str) -> List[int]:
    """Keyword search over the custom-emoji catalogue -> document IDs."""
    r = await client.invoke(_raw("SearchCustomEmoji")(emoticon=keyword, hash=0))
    return list(getattr(r, "document_id", None) or [])


async def details(client: Any, doc_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Metadata for document IDs: alt name, mime type, free/premium flag."""
    if not doc_ids:
        return {}
    docs = await client.invoke(
        _raw("GetCustomEmojiDocuments")(document_id=list(doc_ids)))
    out: Dict[int, Dict[str, Any]] = {}
    for d in docs or []:
        alt, free = "", None
        for a in getattr(d, "attributes", None) or []:
            if hasattr(a, "alt"):  # documentAttributeCustomEmoji
                alt = getattr(a, "alt") or ""
                free = getattr(a, "free", None)
                break
        out[int(d.id)] = {"alt": alt, "mime": getattr(d, "mime_type", ""),
                          "free": free}
    return out


class Searcher:
    """One lazily-started user-session client, shared by all searches.

    Created on first use, bound to the caller's event loop (the bot's loop);
    never started at import time, so bot boot stays fast.
    """

    def __init__(self) -> None:
        self._client: Any = None
        self._lock: Optional[asyncio.Lock] = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def ensure_started(self) -> Any:
        if not available():
            raise EmojiSessionError(
                "user session not configured (USER_SESSION missing or revoked)")
        async with self._get_lock():
            if self._client is not None and getattr(self._client, "is_connected", False):
                return self._client
            client = tg_downloader.user_client("emoji_search")
            try:
                await asyncio.wait_for(client.start(), timeout=90)
            except Exception:
                self._client = None  # never cache a broken client
                raise
            self._client = client
            return client

    async def search(self, keyword: str) -> List[int]:
        return await search(await self.ensure_started(), keyword)

    async def details(self, doc_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        return await details(await self.ensure_started(), doc_ids)


_searcher = Searcher()


def get_searcher() -> Searcher:
    return _searcher
