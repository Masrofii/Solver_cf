"""
Premium (custom) emoji helper — ULP edition.

Custom-emoji IDs come from the verified NexaMod premium-emoji bank
(every id was read back through getCustomEmojiStickers). Slots the bank
does not cover keep the earlier verified ids.

Bots embed custom emoji with HTML <tg-emoji emoji-id="...">glyph</tg-emoji>;
users without Telegram Premium see the plain glyph. send_html() in bot.py
strips the tags and retries if Telegram ever rejects an id, so messaging
never breaks.
"""

import html as _html

# slot -> (custom_emoji_id, fallback unicode glyph) — NexaMod verified bank
PE = {
    'sparkles': ('5363992034728229166', '✨'),
    'star': ('5172484558305625218', '⭐'),
    'gift': ('6030822047150512346', '🎁'),
    'gem': ('5427168083074628963', '💎'),
    'bolt': ('5224607267797606837', '⚡️'),
    'pin': ('5397782960512444700', '📌'),
    'money': ('5291914649481007565', '💵'),
    'party': ('5963095996350074382', '🥳'),
    'card': ('5445353829304387411', '💳'),
    'receipt': ('5444856076954520455', '🧾'),
    'fire': ('5424972470023104089', '🔥'),
    'chart': ('5231200819986047254', '📊'),
    'trash': ('5879896690210639947', '🗑'),
    'edit': ('5996812868308177363', '✂️'),
    'wave': ('5233599134019100925', '👋'),
    'list': ('5163555939772533093', '📋'),
    'chat': ('5296530055697017432', '💬'),
    'robot': ('5465277190453085073', '🤖'),
    'link': ('5271604874419647061', '🔗'),
    'settings': ('5341715473882955310', '⚙️'),
    'search': ('5874960879434338403', '🔎'),
    'eye': ('5931628549088744687', '👁'),
    'game': ('5319120041780726017', '🎮'),
    'media': ('4956318888657683127', '🖼'),
    'profile': ('5888847530904522741', '🎭'),
    'info': ('5334544901428229844', 'ℹ️'),
    'mic': ('5920362373129967488', '🎙'),
    'question': ('5348337458754894202', '❓'),
    'check': ('5206607081334906820', '✔️'),
    'cross': ('5210952531676504517', '❌'),
    'note': ('4956214946154152674', '📝'),
    'warn': ('5447644880824181073', '⚠️'),
    'shield': ('5197288647275071607', '🛡'),
    'ban': ('5260293700088511294', '⛔️'),
    'video': ('6005986106703613755', '📷'),
    'bell': ('5361643005444899140', '🔔'),
    'people': ('5942877472163892475', '👥'),
    'person': ('5879770735999717115', '👤'),
    'back': ('5877536313623711363', '⬅️'),
    'plus': ('4958980449826243126', '➕'),
    'crown': ('5217822164362739968', '👑'),
    'idea': ('5422439311196834318', '💡'),
    'zap': ('5427113717378595836', '⚡'),
    'copy': ('5163555939772533093', '📋'),
    'globe': ('5879585266426973039', '🌐'),
}

# previously verified ids for glyphs the NexaMod bank does not carry
LEGACY = {
    'rocket': ('5445284980978621387', '🚀'),
    'hourglass': ('5431672893882778047', '⏳'),
    'lock': ('5983353389990285649', '🔒'),
    'up': ('5244837092042750681', '📈'),
    'free': ('5406756500108501710', '🆓'),
    'wings': ('5233326571099534068', '💸'),
    'cart': ('5431499171045581032', '🛒'),
    'trophy': ('5409008750893734809', '🏆'),
    'alarm': ('5983192938602041487', '⏰'),
    'refresh': ('5429166458343011591', '🔄'),
    'new': ('5904471488056005364', '🆕'),
    'clock': ('5983192938602041487', '⏰'),
    'key': ('5938540495792771769', '🔑'),
    'box': ('5888646724003566593', '📦'),
    'timer': ('5431672893882778047', '⏱️'),
    'target': ('5445284980978621387', '🎯'),
}

# legacy / short names used across bot.py -> bank slot
ALIASES = {
    'diamond': 'gem',
    'ok': 'check',
    'no': 'cross',
    'ban': 'ban',
    'mega': 'bell',
    'spark': 'sparkles',
    'bolt': 'bolt',
    'users': 'people',
    'party': 'party',
    'link': 'link',
    'gift': 'gift',
    'doc': 'note',
    'fire': 'fire',
    'shield': 'shield',
    'wave': 'wave',
    'bulb': 'idea',
    'idcard': 'person',
    'chart': 'chart',
    'eyes': 'eye',
    'crown': 'crown',
    'money': 'money',
    'crown2': 'crown',
    'money2': 'money',
    'gem': 'gem',
    'star': 'star',
    'bell': 'bell',
    'robot': 'robot',
    'plus': 'plus',
    'search': 'search',
    'settings': 'settings',
    'list': 'list',
    'chat': 'chat',
    'question': 'question',
    'warn': 'warn',
    'info': 'info',
    'profile': 'profile',
    'game': 'game',
    'media': 'media',
    'pin': 'pin',
    'card': 'card',
    'receipt': 'receipt',
    'trash': 'trash',
    'edit': 'edit',
    'copy': 'copy',
    'eye': 'eye',
    'note': 'note',
    'check': 'check',
    'cross': 'cross',
    'back': 'back',
    'globe': 'globe',
    'person': 'person',
    'people': 'people',
    'sparkles': 'sparkles',
    'zap': 'zap',
    'gem2': 'gem',
    'snipe': 'search',
    'login': 'person',
    'hint': 'idea',
    'key2': 'settings',
    'verified': 'check',
}


def _build() -> dict:
    table = dict(LEGACY)
    table.update(PE)
    for name, slot in ALIASES.items():
        if slot in PE:
            table[name] = PE[slot]
    return table


_EMO = _build()


def e(name: str) -> str:
    """Return the HTML tg-emoji tag for `name` (or '' if unknown)."""
    pair = _EMO.get(name)
    if not pair:
        return ""
    eid, fb = pair
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'


def eid(name: str) -> str | None:
    """Raw custom-emoji id for API calls (button icons, entities)."""
    pair = _EMO.get(name)
    return pair[0] if pair else None


def names() -> list[str]:
    return sorted(_EMO)


def esc(text: str) -> str:
    """HTML-escape dynamic text for safe inclusion in an HTML message."""
    return _html.escape(str(text), quote=False)
