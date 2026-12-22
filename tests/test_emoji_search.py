"""Tests for emoji_search (premium Telegram custom-emoji ID lookup).

The module under test must stay importable on machines without pyrogram
(local CPython 3.14 raises at pyrogram import time), so these tests drive it
through the fake-client + raw-constructor seam and never touch the network.
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import emoji_search
import tg_downloader


def _run(coro):
    return asyncio.run(coro)


class FakeClient:
    """Stands in for a started pyrogram user client."""

    def __init__(self, respond=None):
        self.respond = respond or (lambda fn: None)
        self.calls = []
        self.start_calls = 0
        self.is_connected = False

    async def start(self):
        self.start_calls += 1
        self.is_connected = True

    async def invoke(self, fn):
        self.calls.append(fn)
        return self.respond(fn)


class FakeSearchFn:
    def __init__(self, *, emoticon, hash):
        self.emoticon = emoticon
        self.hash = hash


class FakeDocsFn:
    def __init__(self, *, document_id):
        self.document_id = document_id


def _fake_doc(doc_id, alt="✅ Checkmark", mime="image/webp", free=False):
    attrs = []
    if alt is not None:
        attrs.append(SimpleNamespace(alt=alt, stickerset=None,
                                     free=free, text_color=None))
    return SimpleNamespace(id=doc_id, mime_type=mime, attributes=attrs)


class TestLinkAndHelpers(unittest.TestCase):
    def test_link_is_tg_emoji_uri(self):
        self.assertEqual(emoji_search.link(5219899949281453881),
                         "tg://emoji?id=5219899949281453881")

    def test_glyph_picks_the_symbol_character(self):
        self.assertEqual(emoji_search.glyph("✅ Checkmark"), "✅")

    def test_glyph_falls_back_when_no_symbol_char(self):
        self.assertEqual(emoji_search.glyph("fire"), "🔎")
        self.assertEqual(emoji_search.glyph(""), "🔎")

    def test_chunk_splits_grid_rows(self):
        self.assertEqual(emoji_search.chunk(list(range(9)), 4),
                         [[0, 1, 2, 3], [4, 5, 6, 7], [8]])
        self.assertEqual(emoji_search.chunk([], 4), [])


class TestSearch(unittest.TestCase):
    def test_search_returns_document_ids(self):
        emoji_search.clear_raw()
        seen = {}

        def ctor(**kw):
            fn = FakeSearchFn(**kw)
            seen["fn"] = fn
            return fn

        emoji_search.set_raw("SearchCustomEmoji", ctor)
        client = FakeClient(lambda fn: SimpleNamespace(document_id=[1, 2, 3],
                                                       hash=0))
        out = _run(emoji_search.search(client, "✅"))
        self.assertEqual(out, [1, 2, 3])
        self.assertIs(type(seen["fn"]), FakeSearchFn)
        self.assertEqual(seen["fn"].emoticon, "✅")
        self.assertEqual(seen["fn"].hash, 0)

    def test_search_empty_result_is_empty_list(self):
        emoji_search.clear_raw()
        emoji_search.set_raw("SearchCustomEmoji",
                             lambda **kw: FakeSearchFn(**kw))
        client = FakeClient(lambda fn: SimpleNamespace(document_id=[], hash=0))
        self.assertEqual(_run(emoji_search.search(client, "zzzz")), [])


class TestDetails(unittest.TestCase):
    def _client_with_docs(self, docs):
        emoji_search.clear_raw()
        emoji_search.set_raw("GetCustomEmojiDocuments",
                             lambda **kw: FakeDocsFn(**kw))
        return FakeClient(lambda fn: docs)

    def test_details_parses_alt_mime_and_free(self):
        client = self._client_with_docs([_fake_doc(7)])
        out = _run(emoji_search.details(client, [7]))
        self.assertEqual(out[7]["alt"], "✅ Checkmark")
        self.assertEqual(out[7]["mime"], "image/webp")
        self.assertEqual(out[7]["free"], False)

    def test_details_tolerates_missing_attributes(self):
        doc = SimpleNamespace(id=9, mime_type="image/webp", attributes=[])
        client = self._client_with_docs([doc])
        out = _run(emoji_search.details(client, [9]))
        self.assertEqual(out[9]["alt"], "")
        self.assertIsNone(out[9]["free"])

    def test_details_empty_ids_skips_the_client(self):
        client = self._client_with_docs([])
        self.assertEqual(_run(emoji_search.details(client, [])), {})
        self.assertEqual(client.calls, [])


class TestSearcher(unittest.TestCase):
    def test_ensure_started_reuses_a_connected_client(self):
        s = emoji_search.Searcher()
        fake = FakeClient()
        fake.is_connected = True
        s._client = fake
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=True):
            self.assertIs(_run(s.ensure_started()), fake)
        self.assertEqual(fake.start_calls, 0)

    def test_ensure_started_creates_and_starts_once(self):
        s = emoji_search.Searcher()
        fake = FakeClient()
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=True), \
                mock.patch.object(tg_downloader, "user_client",
                                   return_value=fake) as uc:
            _run(s.ensure_started())
            _run(s.ensure_started())
        self.assertEqual(fake.start_calls, 1)
        uc.assert_called_once_with("emoji_search")

    def test_unconfigured_session_raises_friendly_error(self):
        s = emoji_search.Searcher()
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=False):
            with self.assertRaises(emoji_search.EmojiSessionError):
                _run(s.ensure_started())

    def test_failed_start_resets_the_client(self):
        s = emoji_search.Searcher()

        class Broken(FakeClient):
            async def start(self):
                self.start_calls += 1
                raise RuntimeError("401 SESSION_REVOKED")

        fake = Broken()
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=True), \
                mock.patch.object(tg_downloader, "user_client",
                                   return_value=fake):
            with self.assertRaises(RuntimeError):
                _run(s.ensure_started())
        self.assertIsNone(s._client, "a broken client must not be cached")

    def test_available_mirrors_session_configured(self):
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=True):
            self.assertTrue(emoji_search.available())
        with mock.patch.object(tg_downloader, "session_configured",
                               return_value=False):
            self.assertFalse(emoji_search.available())


class TestBank(unittest.TestCase):
    """Built-in premium-emoji bank (harvested from the NexaMod clone,
    verified via getCustomEmojiStickers read-back). Works without a session."""

    def test_bank_entries_are_well_formed(self):
        self.assertGreaterEqual(len(emoji_search.BANK), 40)
        for e in emoji_search.BANK:
            self.assertIsInstance(e["id"], int)
            self.assertGreater(e["id"], 0)
            self.assertTrue(e["name"])
            self.assertTrue(e["glyph"])

    def test_catalog_search_matches_name_substring_case_insensitively(self):
        out = emoji_search.catalog_search("GEM")
        self.assertEqual([e["name"] for e in out], ["gem"])
        self.assertEqual(out[0]["id"], 5427168083074628963)

    def test_catalog_search_matches_glyph(self):
        out = emoji_search.catalog_search("\U0001F525")  # 🔥
        self.assertEqual([e["name"] for e in out], ["fire"])

    def test_catalog_search_glyph_hits_duplicate_ids(self):
        out = emoji_search.catalog_search("\U0001F4CB")  # 📋 = list + copy
        self.assertEqual(sorted(e["name"] for e in out), ["copy", "list"])

    def test_catalog_search_no_match_is_empty(self):
        self.assertEqual(emoji_search.catalog_search("zzzqqq"), [])

    def test_catalog_search_empty_keyword_is_empty(self):
        self.assertEqual(emoji_search.catalog_search("  "), [])

    def test_bank_entry_by_id(self):
        e = emoji_search.bank_entry(5424972470023104089)
        self.assertEqual(e["name"], "fire")
        self.assertIsNone(emoji_search.bank_entry(1))


if __name__ == "__main__":
    unittest.main()
