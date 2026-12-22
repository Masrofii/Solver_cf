"""Local smoke test of the /emojis UI handlers (no network, no PTB app).

Simulates callback data through the real bot.py handlers with a fake
callback_query that captures what would be sent to Telegram.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot


class FakeQ:
    def __init__(self, data):
        self.data = data
        self.captures = []

    async def answer(self, **kw):
        pass

    async def edit_message_text(self, text, **kw):
        self.captures.append({"text": text, "kb": kw.get("reply_markup")})


async def tap(data):
    q = FakeQ(data)
    update = SimpleNamespace(callback_query=q)
    await bot.cb_emojis(update, None)
    assert q.captures, f"{data}: nothing was edited"
    cap = q.captures[0]
    return cap["text"], cap["kb"]


def main():
    # 1) keyword with bank hits (session unconfigured locally -> bank path)
    text, kb = asyncio.run(tap("emojis:kw:fire"))
    assert "built-in bank" in text and "fire" in text, text
    b0 = kb.inline_keyboard[0][0]
    assert b0.callback_data == "emojis:id:5424972470023104089", b0.callback_data
    assert b0.icon_custom_emoji_id == 5424972470023104089
    last = kb.inline_keyboard[-1][0]
    assert last.callback_data == "emojis:back" and last.style == "danger"

    # 2) detail view of the gem (bank id)
    text, kb = asyncio.run(tap("emojis:id:5427168083074628963"))
    assert '<tg-emoji emoji-id="5427168083074628963">' in text, text
    assert "tg://emoji?id=5427168083074628963" in text
    assert "premium" in text and "icon_custom_emoji_id=5427168083074628963" in text

    # 3) back -> prompt with sample grid
    text, kb = asyncio.run(tap("emojis:back"))
    assert "Premium emoji search" in text
    row0 = kb.inline_keyboard[0]
    assert len(row0) == 3 and row0[0].style == "success"
    assert row0[0].icon_custom_emoji_id == 5427168083074628963  # gem first

    # 4) no match
    text, kb = asyncio.run(tap("emojis:kw:zzzqqq"))
    assert "No premium emoji match" in text and kb is not None

    print("SMOKE OK: 4 callback paths render correctly")
    print("--- sample grid row0:", [
        (b.text, b.callback_data, b.icon_custom_emoji_id) for b in row0])


if __name__ == "__main__":
    main()
