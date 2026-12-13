"""
Premium (custom) emoji helper.

Telegram lets bots embed animated *premium* emoji in messages via HTML
`<tg-emoji emoji-id="...">fallback</tg-emoji>` entities (ParseMode.HTML).
Users WITHOUT Telegram Premium automatically see the plain fallback glyph,
so this degrades gracefully for everyone.

The custom_emoji_id values below were pulled from public Telegram emoji packs
(TgPremiumIcon / PremiumIcons / NewsEmoji / RestrictedEmoji) and verified with
getCustomEmojiStickers. send_html() in bot.py strips the tags and retries if a
send is ever rejected, so messaging never breaks even if an ID is revoked.
"""

import html as _html

# name → (custom_emoji_id, fallback unicode glyph)
_EMO = {
    "star":     ("5897792062291449826", "⭐"),
    "diamond":  ("5427168083074628963", "💎"),
    "fire":     ("5424972470023104089", "🔥"),
    "ok":       ("5427009714745517609", "✅"),
    "no":       ("5210952531676504517", "❌"),
    "bolt":     ("5888578476973232531", "⚡"),
    "rocket":   ("5445284980978621387", "🚀"),
    "crown":    ("5217822164362739968", "👑"),
    "money":    ("5431416651838932108", "💰"),
    "gift":     ("5938540495792771769", "🎁"),
    "hourglass":("5431672893882778047", "⏳"),
    "lock":     ("5983353389990285649", "🔒"),
    "chart":    ("5231200819986047254", "📊"),
    "up":       ("5244837092042750681", "📈"),
    "free":     ("5406756500108501710", "🆓"),
    "wings":    ("5233326571099534068", "💸"),
    "cart":     ("5431499171045581032", "🛒"),
    "bell":     ("5458603043203327669", "🔔"),
    "trophy":   ("5409008750893734809", "🏆"),
    "alarm":    ("5983192938602041487", "⏰"),
    "robot":    ("5983534401386976295", "🤖"),
    "party":    ("5461151367559141950", "🎉"),
    "shield":   ("5229142972305515214", "🛡"),
    "refresh":  ("5429166458343011591", "🔄"),
    "link":     ("5778351117733729026", "🔗"),
    "doc":      ("5888646724003566593", "📄"),
    "new":      ("5904471488056005364", "🆕"),
    "wave":     ("5886433441456591581", "👋"),
    "clock":    ("5983192938602041487", "⏰"),
    "ban":      ("5210952531676504517", "⛔"),
    "mega":     ("5458603043203327669", "📣"),
    "key":      ("5938540495792771769", "🔑"),
    "users":    ("5229142972305515214", "👥"),
    "box":      ("5888646724003566593", "📦"),
    "spark":    ("5904471488056005364", "✨"),
    "idcard":   ("5778351117733729026", "🪪"),
    "timer":    ("5431672893882778047", "⏱️"),
    "target":   ("5445284980978621387", "🎯"),
    "bulb":     ("5888578476973232531", "💡"),
    "gem":      ("5427168083074628963", "💠"),
    "crown2":   ("5217822164362739968", "🤴"),
    "money2":   ("5431416651838932108", "💵"),
    "eyes":     ("5461151367559141950", "👀"),
}


def e(name: str) -> str:
    """Return the HTML tg-emoji tag for `name` (or '' if unknown)."""
    pair = _EMO.get(name)
    if not pair:
        return ""
    eid, fb = pair
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'


def esc(text: str) -> str:
    """HTML-escape dynamic text for safe inclusion in an HTML message."""
    return _html.escape(str(text), quote=False)
