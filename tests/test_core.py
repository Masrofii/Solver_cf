"""Offline test suite: smartdb, sniper (against a local mock login server), emojis."""

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from aiohttp import web

import emojis
import smartdb
import sniper


LOGIN_HTML = """<html><body>
<h1>Sign in</h1>
<form method="post" action="/do-login">
  <input type="hidden" name="csrf" value="tok-1">
  <input type="text" name="username" placeholder="Username">
  <input type="password" name="password">
  <button type="submit">Log in</button>
</form>
</body></html>"""

DASH_HTML = "<html><body><h1>Welcome back</h1><a href='/logout'>Logout</a></body></html>"
BAD_HTML = "<html><body><p>Invalid username or password. Try again.</p></body></html>"


class MockSite:
    """Tiny login site: good user redirects to /dashboard, others are denied."""

    def __init__(self, good_user="good@example.com", good_pass="secret123"):
        self.good_user = good_user
        self.good_pass = good_pass
        self.posts = 0
        self.gets = 0
        self.runner = None
        self.port = 0

    async def _login_page(self, request):
        self.gets += 1
        return web.Response(text=LOGIN_HTML, content_type="text/html")

    async def _do_login(self, request):
        self.posts += 1
        data = await request.post()
        if data.get("username") == self.good_user and data.get("password") == self.good_pass:
            raise web.HTTPSeeOther("/dashboard")
        return web.Response(text=BAD_HTML, content_type="text/html")

    async def _dashboard(self, request):
        return web.Response(text=DASH_HTML, content_type="text/html")

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self._login_page)
        app.router.add_get("/login", self._login_page)
        app.router.add_post("/do-login", self._do_login)
        app.router.add_get("/dashboard", self._dashboard)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()


class SmartDBTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = os.environ.get("ULP_DB_PATH")
        os.environ["ULP_DB_PATH"] = os.path.join(self.tmp, "test.db")
        smartdb.close()
        smartdb._initialised = False
        smartdb.init()

    def tearDown(self):
        smartdb.close()
        if self.old is None:
            os.environ.pop("ULP_DB_PATH", None)
        else:
            os.environ["ULP_DB_PATH"] = self.old

    def test_pragmas(self):
        conn = smartdb.connect()
        self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)   # NORMAL
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 60000)
        self.assertGreater(conn.execute("PRAGMA mmap_size").fetchone()[0], 1_000_000_000)

    def test_cache_roundtrip_and_ttl(self):
        self.assertIsNone(smartdb.cache_get("example.com", "a:b"))
        smartdb.cache_put("example.com", "a:b", "hit", "ok: logout")
        row = smartdb.cache_get("example.com", "a:b")
        self.assertEqual(row["status"], "hit")
        self.assertEqual(row["evidence"], "ok: logout")
        self.assertIsNone(smartdb.cache_get("example.com", "a:b", ttl=0))
        self.assertEqual(smartdb.cache_prune(ttl=0), 1)

    def test_hits_dedupe_and_clear(self):
        self.assertTrue(smartdb.add_hit(7, "example.com", "a:b", "https://example.com", "ev"))
        self.assertFalse(smartdb.add_hit(7, "example.com", "a:b", "https://example.com", "ev"))
        self.assertEqual(len(smartdb.hits_for_user(7)), 1)
        self.assertEqual(smartdb.clear_hits(7), 1)
        self.assertEqual(smartdb.hits_for_user(7), [])

    def test_profile_and_session_and_job(self):
        smartdb.save_profile("example.com", "https://example.com/login", "username",
                             "password", '{"csrf": "1"}')
        smartdb.save_profile("example.com", "https://example.com/login2", "email",
                             "password", "{}")
        p = smartdb.get_profile("example.com")
        self.assertEqual(p["login_url"], "https://example.com/login2")
        self.assertEqual(p["confidence"], 2)

        self.assertFalse(smartdb.has_session(5))
        smartdb.save_session(5, "SESSIONSTR", "+10000000000")
        self.assertEqual(smartdb.get_session(5), "SESSIONSTR")
        smartdb.delete_session(5)
        self.assertIsNone(smartdb.get_session(5))

        jid = smartdb.new_job(5, "example.com", 10)
        smartdb.update_job(jid, 4, 1, "done")
        smartdb.kv_set("k", "v")
        self.assertEqual(smartdb.kv_get("k"), "v")
        info = smartdb.info()
        self.assertIn("pragmas", info)


class ParserTests(unittest.TestCase):
    def test_parse_line_url(self):
        t = sniper.parse_line("https://shop.example.com/login:user@x.com:pw")
        self.assertEqual(t.url, "https://shop.example.com/login")
        self.assertEqual(t.domain, "shop.example.com")
        self.assertEqual(t.login, "user@x.com")
        self.assertEqual(t.password, "pw")

    def test_parse_line_host_port(self):
        t = sniper.parse_line("http://127.0.0.1:8080:good@example.com:secret123")
        self.assertEqual(t.url, "http://127.0.0.1:8080")
        self.assertEqual(t.login, "good@example.com")
        self.assertEqual(t.password, "secret123")

    def test_parse_line_domain_and_default(self):
        t = sniper.parse_line("netflix.com:user@x.com:pw")
        self.assertEqual((t.url, t.login, t.password), ("https://netflix.com", "user@x.com", "pw"))
        t2 = sniper.parse_line("user@x.com:pw", default_domain="netflix.com")
        self.assertEqual((t2.url, t2.login), ("https://netflix.com", "user@x.com"))
        self.assertIsNone(sniper.parse_line("android://abc", default_domain="x.com"))
        self.assertIsNone(sniper.parse_line("garbage"))

    def test_parse_targets_dedupes(self):
        lines = ["netflix.com:a:b", "netflix.com:a:b", "netflix.com:c:d", "junk"]
        targets, skipped = sniper.parse_targets(lines, domain="netflix.com")
        self.assertEqual(len(targets), 2)
        self.assertEqual(skipped, 1)

    def test_form_parser(self):
        form = sniper.parse_login_form(LOGIN_HTML, "https://example.com/login")
        self.assertEqual(form["action"], "https://example.com/do-login")
        self.assertEqual(form["user_field"], "username")
        self.assertEqual(form["pass_field"], "password")
        self.assertEqual(form["hidden"], {"csrf": "tok-1"})
        self.assertIsNone(sniper.parse_login_form("<html>no form</html>", "https://x.com"))

    def test_score(self):
        v, _ = sniper.score_response(302, "https://x.com/dashboard", "https://x.com/login", "", "")
        self.assertEqual(v, "hit")
        v, _ = sniper.score_response(200, "https://x.com/login", "https://x.com/login", BAD_HTML, "")
        self.assertEqual(v, "fail")
        v, _ = sniper.score_response(200, "https://x.com/login", "https://x.com/login", DASH_HTML, "")
        self.assertEqual(v, "hit")
        v, _ = sniper.score_response(200, "https://x.com/login", "https://x.com/login",
                                    "<p>please wait</p>", "")
        self.assertEqual(v, "unknown")


class SniperEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = os.environ.get("ULP_DB_PATH")
        os.environ["ULP_DB_PATH"] = os.path.join(self.tmp, "snipe.db")
        smartdb.close()
        smartdb._initialised = False
        smartdb.init()
        self.site = await MockSite().start()
        self.base = f"http://127.0.0.1:{self.site.port}"

    async def asyncTearDown(self):
        await self.site.stop()
        smartdb.close()
        if self.old is None:
            os.environ.pop("ULP_DB_PATH", None)
        else:
            os.environ["ULP_DB_PATH"] = self.old

    def targets(self):
        return [
            sniper.Target(self.base, "127.0.0.1", "good@example.com", "secret123", "x"),
            sniper.Target(self.base, "127.0.0.1", "bad@example.com", "nope", "y"),
        ]

    async def test_hit_fail_and_learning(self):
        eng = sniper.Sniper(user_id=11, concurrency=4, per_domain=2)
        res = await eng.run(self.targets())
        self.assertEqual(res.checked, 2)
        self.assertEqual(res.hits, 1)
        self.assertEqual(res.fails, 1)
        self.assertEqual(res.hit_list[0]["combo"], "good@example.com:secret123")
        # form learned
        prof = smartdb.get_profile("127.0.0.1")
        self.assertIsNotNone(prof)
        self.assertEqual(prof["user_field"], "username")
        # hit persisted
        self.assertEqual(len(smartdb.hits_for_user(11)), 1)

    async def test_cache_skips_requests(self):
        eng = sniper.Sniper(user_id=11, concurrency=4, per_domain=2)
        await eng.run(self.targets())
        posts, gets = self.site.posts, self.site.gets
        eng2 = sniper.Sniper(user_id=11, concurrency=4, per_domain=2)
        res2 = await eng2.run(self.targets())
        self.assertEqual(res2.cached, 2)
        self.assertEqual(res2.checked, 2)
        self.assertEqual(self.site.posts, posts)   # no new POSTs
        self.assertEqual(self.site.gets, gets)     # no new discovery GETs

    async def test_snipe_lines_wrapper_uses_domain(self):
        lines = ["good@example.com:secret123", "bad@example.com:nope"]
        res = await sniper.snipe_lines(lines, domain="127.0.0.1", default_url=self.base, user_id=12)
        self.assertEqual(res.hits, 1)
        out = sniper.format_hits(res, header="hits")
        self.assertIn("good@example.com:secret123", out)


class EmojiTests(unittest.TestCase):
    def test_premium_bank(self):
        tag = emojis.e("crown")
        self.assertIn('<tg-emoji emoji-id="5217822164362739968">', tag)
        self.assertIn("👑", tag)
        self.assertIn("5874960879434338403", emojis.e("snipe"))  # NexaMod search id
        self.assertEqual(emojis.e("does_not_exist"), "")
        self.assertGreaterEqual(len(emojis._EMO), 60)


class V1MigrationTests(unittest.TestCase):
    """Regression (prod crash 2026-12): /data/keys.db was written by the old
    ulp-dump bot, whose schema is users(uid INTEGER PK, ..., expires_at REAL).
    Importing the new keys module must migrate it so `SELECT ... WHERE user_id`
    doesn't raise sqlite3.OperationalError: no such column: user_id."""

    ROOT = os.path.dirname(HERE)

    def setUp(self):
        import shutil
        self.dir = tempfile.mkdtemp(prefix="ulp_v1_db_")
        self.db = os.path.join(self.dir, "keys.db")
        now = time.time()
        far, past = now + 365 * 86400, now - 86400
        conn = sqlite3.connect(self.db)
        conn.executescript(
            "CREATE TABLE users ("
            "  uid INTEGER PRIMARY KEY, plan TEXT NOT NULL DEFAULT 'free',"
            "  expires_at REAL, banned INTEGER NOT NULL DEFAULT 0,"
            "  locked INTEGER NOT NULL DEFAULT 0, note TEXT,"
            "  created_at REAL NOT NULL, updated_at REAL NOT NULL);"
            "CREATE TABLE licenses ("
            "  code TEXT PRIMARY KEY, plan TEXT NOT NULL, days INTEGER NOT NULL,"
            "  issued_by INTEGER, issued_at REAL NOT NULL, used_by INTEGER, used_at REAL);"
            "CREATE INDEX idx_licenses_unused ON licenses(used_by);"
            "CREATE TABLE audit ("
            "  id INTEGER PRIMARY KEY, ts REAL NOT NULL, actor INTEGER,"
            "  action TEXT NOT NULL, target TEXT, meta TEXT);"
            "CREATE TABLE migrations (name TEXT PRIMARY KEY, done_at REAL NOT NULL);"
        )
        conn.executemany(
            "INSERT INTO users(uid, plan, expires_at, banned, locked, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            [(111, "vip", far, 0, 0, now, now),        # active paid user
             (222, "free", None, 1, 0, now, now),       # banned free user
             (333, "vip_pro", past, 0, 0, now, now),    # expired user
             (444, "free", None, 0, 0, now, now)],      # plain free user
        )
        conn.executemany(
            "INSERT INTO licenses(code, plan, days, issued_by, issued_at, used_by, used_at)"
            " VALUES(?,?,?,?,?,?,?)",
            [("LIC-UNUSED", "vip", 30, 8319534224, now, None, None),
             ("LIC-USED", "vip", 30, 8319534224, now, 555, now)],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run_keys(self):
        """Fresh interpreter (like a bot (re)start) with KEYS_DB_PATH on the v1 DB."""
        code = (
            "import json, keys\n"
            "print(json.dumps({\n"
            "  'a111': keys.is_authorised(111),\n"
            "  'a222': keys.is_authorised(222),\n"
            "  'a333': keys.is_authorised(333),\n"
            "  'a444': keys.is_authorised(444),\n"
            "  'b222': keys.is_banned(222),\n"
            "  'k': list(keys.redeem_key(666, 'LIC-UNUSED')),\n"
            "  'k2': list(keys.redeem_key(777, 'LIC-USED')),\n"
            "  'a666': keys.is_authorised(666),\n"
            "}))\n"
        )
        env = dict(os.environ)
        env["KEYS_DB_PATH"] = self.db
        env.pop("DATABASE_URL", None)
        r = subprocess.run(
            [sys.executable, "-c", code], cwd=self.ROOT, env=env,
            capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            self.fail(f"keys import/calls failed:\n{r.stdout}\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_v1_db_migrates_on_import(self):
        out = self._run_keys()
        self.assertTrue(out["a111"], "active v1 vip user must stay authorised")
        self.assertFalse(out["a222"], "banned free user must not be authorised")
        self.assertTrue(out["b222"], "banned v1 user must land in the banned table")
        self.assertFalse(out["a333"], "expired v1 user must not be authorised")
        self.assertFalse(out["a444"], "plain free user stays on the free tier")
        self.assertTrue(out["k"][0], "unused v1 license must be redeemable as a key")
        self.assertTrue(out["a666"], "key redeemer gets lifetime access")
        self.assertFalse(out["k2"][0], "used v1 license must stay used")

    def test_migration_is_idempotent(self):
        self._run_keys()                     # first run migrates + consumes LIC-UNUSED
        out = self._run_keys()               # second run must be a clean no-op
        self.assertTrue(out["a111"])
        self.assertFalse(out["k"][0], "key already consumed by the first run")
        self.assertTrue(out["a666"])


class UlpStoreTests(unittest.TestCase):
    """ULP durable storage (owner feature): source ULP files are archived to the
    /data disk when a session finishes, indexed in smartdb, with per-file and
    total caps and FIFO eviction. Runs in a fresh interpreter with KEYS_DB_PATH
    and ULP_STORE_PATH pointed at temp locations."""

    ROOT = os.path.dirname(HERE)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ulp_store_")
        self.db = os.path.join(self.dir, "keys.db")
        self.store = os.path.join(self.dir, "store")
        self.src = os.path.join(self.dir, "ulp.txt")
        with open(self.src, "w") as f:
            f.write("u:p\n" * 1000)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, code, **extra_env):
        env = dict(os.environ)
        env["KEYS_DB_PATH"] = self.db
        env["ULP_STORE_PATH"] = self.store
        env.update(extra_env)
        r = subprocess.run(
            [sys.executable, "-c", code], cwd=self.ROOT, env=env,
            capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            self.fail(f"ulp_store snippet failed:\n{r.stdout}\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_store_and_index(self):
        out = self._run(
            "import json, ulp_store\n"
            f"rec = ulp_store.store_ulp(42, {self.src!r}, 'a.txt')\n"
            "print(json.dumps({'rec': rec, 'rows': ulp_store.list_recent(5),"
            " 'totals': ulp_store.totals()}))\n"
        )
        self.assertTrue(out["rec"]["stored"])
        self.assertTrue(out["rec"]["id"] > 0)
        self.assertTrue(os.path.isfile(out["rec"]["path"]))
        self.assertTrue(os.path.isfile(self.src), "archiving must not delete the source")
        self.assertEqual(out["rows"][0]["user_id"], 42)
        self.assertEqual(out["rows"][0]["name"], "a.txt")
        self.assertEqual(out["totals"], [1, os.path.getsize(self.src)])

    def test_missing_and_over_cap(self):
        out = self._run(
            "import json, ulp_store\n"
            f"print(json.dumps(ulp_store.store_ulp("
            f"1, {os.path.join(self.dir, 'nope.txt')!r}, 'n.txt')))\n"
        )
        self.assertEqual(out, {"stored": False, "reason": "missing"})

        big = os.path.join(self.dir, "big.txt")
        with open(big, "wb") as f:
            f.write(b"x" * (2 * 1024 * 1024))
        out = self._run(
            "import json, ulp_store\n"
            f"print(json.dumps(ulp_store.store_ulp(1, {big!r}, 'big.txt')))\n",
            ULP_STORE_MAX_MB="1",
        )
        self.assertEqual(out["reason"], "over_cap")
        self.assertNotIn("id", out, "skipped files must not be indexed")

    def test_fifo_eviction(self):
        lines = ["import json, ulp_store"]
        for i in range(3):
            p = os.path.join(self.dir, f"f{i}.txt")
            with open(p, "wb") as f:
                f.write(b"y" * (512 * 1024))
            lines.append(f"r{i} = ulp_store.store_ulp(7, {p!r}, 'f{i}.txt')")
        lines.append(
            "print(json.dumps({'n': ulp_store.totals()[0], "
            "'rows': ulp_store.list_recent(10)}))"
        )
        out = self._run("\n".join(lines), ULP_STORE_TOTAL_MAX_MB="1")
        self.assertEqual(out["n"], 2, "oldest file must be FIFO-evicted")
        self.assertEqual([r["name"] for r in out["rows"]], ["f2.txt", "f1.txt"])

    def test_origin_roundtrip_seen_survives_eviction(self):
        lines = ["import json, os, ulp_store"]
        for i in range(3):
            p = os.path.join(self.dir, f"o{i}.txt")
            with open(p, "wb") as f:
                f.write(b"z" * (512 * 1024))
            lines.append(
                f"r{i} = ulp_store.store_ulp(7, {p!r}, 'o{i}.txt', "
                f"origin='tg:9:{i}')\n"
            )
        lines.append(
            "print(json.dumps({'known': sorted(ulp_store.known_origins()),"
            " 'n': ulp_store.totals()[0]}))"
        )
        out = self._run("\n".join(lines), ULP_STORE_TOTAL_MAX_MB="1")
        self.assertEqual(out["n"], 2, "oldest file FIFO-evicted")
        self.assertEqual(out["known"], ["tg:9:0", "tg:9:1", "tg:9:2"],
                         "hunt_seen keeps every origin even after eviction — "
                         "the auto-hunt must not re-download evicted files")

    def test_origin_column_migrates_old_db(self):
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.executescript(
            "CREATE TABLE stored_ulp ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "user_id INTEGER NOT NULL, name TEXT NOT NULL,"
            "size INTEGER NOT NULL, path TEXT NOT NULL,"
            "created_at REAL NOT NULL);"
        )
        conn.commit()
        conn.close()
        out = self._run(
            "import json, smartdb\n"
            "cols = [r[1] for r in smartdb.connect()"
            ".execute('PRAGMA table_info(stored_ulp)').fetchall()]\n"
            "print(json.dumps({'cols': cols}))\n"
        )
        self.assertIn("origin", out["cols"],
                      "a pre-origin production DB gains the column on connect")


class UlpHuntTests(unittest.TestCase):
    """ULP hunt (owner feature): scan the owner's own Telegram account for
    ULP-named documents via a user-session MTProto client, fetch selected
    hits into ULP storage. Runs in-process with a fake client — no network,
    and ulp_hunt must stay pyrogram-free at module import (local CPython
    3.14 test process cannot `import pyrogram` without an event loop)."""

    class _Doc:
        def __init__(self, name, size):
            self.file_name, self.file_size = name, size

    class _Msg:
        def __init__(self, mid, doc, date):
            self.id, self.document, self.date = mid, doc, date

    class _Chat:
        def __init__(self, cid, title):
            self.id, self.title = cid, title

    class _Dlg:
        def __init__(self, chat):
            self.chat = chat

    class _FakeClient:
        def __init__(self, dialogs, docs_by_chat, broken_chats=(),
                     chats=None, broken_refs=()):
            self.dialogs, self.docs = dialogs, docs_by_chat
            self.broken = set(broken_chats)
            self.chats = dict(chats or {})
            self.broken_refs = set(broken_refs)
            self.search_calls, self.downloads = [], {}

        def get_dialogs(self, limit=0):
            ds = self.dialogs[:limit] if limit else self.dialogs
            async def gen():
                for d in ds:
                    yield d
            return gen()

        async def get_chat(self, ref):
            if ref in self.broken_refs:
                raise RuntimeError(f"no such chat {ref} (test)")
            if ref not in self.chats:
                raise KeyError(f"chat {ref} not found (test)")
            return self.chats[ref]

        async def get_chat_history(self, chat_id, limit=0):
            ms = list(reversed(self.docs.get(chat_id, [])))
            return ms[:limit] if limit else ms

        def search_messages(self, chat_id, query="", offset=0,
                           filter=None, limit=0, from_user=None):
            if chat_id in self.broken:
                async def bad():
                    raise RuntimeError("flood (test)")
                    yield      # makes this a generator function
                return bad()
            self.search_calls.append((chat_id, limit))
            ms = self.docs.get(chat_id, [])
            ms = ms[:limit] if limit else ms
            async def gen():
                for m in ms:
                    yield m
            return gen()

        async def get_messages(self, chat_id, message_ids=None):
            for m in self.docs.get(chat_id, []):
                if m.id == message_ids:
                    return m
            raise KeyError(f"no message {message_ids} in chat {chat_id}")

        async def download_media(self, message, file_name="downloads/"):
            with open(file_name, "wb") as f:
                f.write(b"u:p\n" * 10)
            self.downloads[message.id] = file_name
            return file_name

    def test_match_name(self):
        import ulp_hunt
        self.assertTrue(ulp_hunt.match_name("user_77_abc.ulp", "ulp"))
        self.assertTrue(ulp_hunt.match_name("ULP_batch2.ZIP"))
        self.assertTrue(ulp_hunt.match_name("My ULP dump.zip", "ULP"))
        self.assertFalse(ulp_hunt.match_name("notes.txt"))
        self.assertFalse(ulp_hunt.match_name("", "ulp"))

    def test_scan(self):
        import asyncio
        import ulp_hunt
        c1, c2, c3 = self._Chat(1, "Alpha"), self._Chat(2, "Beta"), self._Chat(3, "Gamma")
        docs = {
            1: [self._Msg(11, self._Doc("user_77_abc.ulp", 412 * 1_048_576), 1732300000),
                self._Msg(12, self._Doc("notes.txt", 10), 1732300001),
                self._Msg(13, None, 1732300002)],            # non-document message
            2: [self._Msg(21, self._Doc("ULP_batch2.ZIP", 2 * 1_048_576), 1732200000)],
            3: [self._Msg(31, self._Doc("no_match.bin", 5), 1732100000)],
        }
        client = self._FakeClient([self._Dlg(c1), self._Dlg(c2), self._Dlg(c3)],
                                  docs, broken_chats=(3,))
        seen = []
        async def progress(done, title):
            seen.append((done, title))
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", progress=progress))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(1, 11), (2, 21)])
        self.assertEqual(hits[0]["name"], "user_77_abc.ulp")
        self.assertEqual(hits[0]["size"], 412 * 1_048_576)
        self.assertEqual(hits[0]["date_ts"], 1732300000)
        self.assertEqual(hits[0]["chat_title"], "Alpha")
        # default batch (8) puts all 3 chats in one batch → one progress
        # call; broken chat still counted as scanned
        self.assertEqual(seen, [(3, "Gamma")])
        # batch=1 restores per-chat progress (old contract)
        seen2 = []
        async def progress2(done, title):
            seen2.append((done, title))
        asyncio.run(ulp_hunt.scan(client, "ulp", progress=progress2, batch=1))
        self.assertEqual(seen2, [(1, "Alpha"), (2, "Beta"), (3, "Gamma")])

    def test_scan_caps(self):
        import asyncio
        import ulp_hunt
        dialogs = [self._Dlg(self._Chat(i, f"C{i}")) for i in (1, 2, 3)]
        client = self._FakeClient(dialogs, {})
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", limit_chats=2, limit_docs=1))
        self.assertEqual([cid for cid, _ in client.search_calls], [1, 2],
                         "only the capped number of chats searched")
        self.assertEqual(hits, [])

    def test_fetch(self):
        import asyncio
        import os
        import tempfile
        import ulp_hunt
        c1 = self._Chat(1, "Alpha")
        docs = {1: [self._Msg(11, self._Doc("bad name: x.ulp", 100), 1732300000)]}
        client = self._FakeClient([self._Dlg(c1)], docs)
        hit = {"chat_id": 1, "chat_title": "Alpha", "msg_id": 11,
               "name": "bad name: x.ulp", "size": 100, "date_ts": 1732300000}
        with tempfile.TemporaryDirectory() as d:
            local = asyncio.run(ulp_hunt.fetch(client, hit, d))
            self.assertEqual(os.path.dirname(local), d)
            self.assertTrue(os.path.isfile(local))
            self.assertIn("bad_name_x.ulp", os.path.basename(local),
                          "unfriendly chars sanitized: " + os.path.basename(local))
        bad = dict(hit, msg_id=999)
        with self.assertRaises(RuntimeError):
            asyncio.run(ulp_hunt.fetch(client, bad, tempfile.mkdtemp()))

    def test_datetime_date_normalized(self):
        """Live crash (2026-12-23, /hunt on Render): real pyrogram's
        Message.date is a datetime, not a unix int — the fake-client tests
        above used ints and hid it. Scan must normalize to a unix float and
        format_hits must survive either type (old pickled _hunt_results may
        still hold datetimes)."""
        import asyncio
        import datetime
        import ulp_hunt
        c1 = self._Chat(1, "Alpha")
        dt = datetime.datetime(2026, 12, 21, 10, 0, 0)
        docs = {1: [self._Msg(11, self._Doc("a.ulp", 100), dt)]}
        client = self._FakeClient([self._Dlg(c1)], docs)
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", doc_filter=42))
        self.assertEqual(len(hits), 1)
        self.assertIsInstance(hits[0]["date_ts"], float,
                              "scan must normalize datetime -> unix float")
        line = ulp_hunt.format_hits(hits)[0]
        self.assertIn("12-21", line)
        # format_hits alone must also tolerate a raw datetime (persisted state)
        legacy = dict(hits[0], date_ts=dt)
        self.assertIn("12-21", ulp_hunt.format_hits([legacy])[0])

    def test_format_hits(self):
        import time
        import ulp_hunt
        base_ts = time.mktime((2026, 12, 21, 10, 0, 0, 0, 0, -1))
        hits = [{"chat_id": i, "chat_title": f"C{i}", "msg_id": i,
                 "name": f"f{i}.ulp", "size": 412 * 1_048_576, "date_ts": base_ts}
                for i in range(1, 21)]
        lines = ulp_hunt.format_hits(hits)
        self.assertEqual(len(lines), 15, "display capped at 15")
        self.assertTrue(lines[0].startswith("#1  C1 · f1.ulp · "))
        self.assertIn("412 MB", lines[0])
        self.assertIn("12-21", lines[0])
        self.assertTrue(lines[14].startswith("#15  C15 · f15.ulp · "))

    def test_scan_batch_progress_order(self):
        import asyncio
        import ulp_hunt
        cs = [self._Chat(i, f"C{i}") for i in (1, 2, 3, 4)]
        docs = {i: [self._Msg(100 + i, self._Doc(f"x{i}.ulp", 10), 1732300000)]
                for i in (1, 2, 3, 4)}
        client = self._FakeClient([self._Dlg(c) for c in cs], docs)
        seen = []
        async def progress(done, title):
            seen.append((done, title))
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", progress=progress,
                                          batch=2, doc_filter=42))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(1, 101), (2, 102), (3, 103), (4, 104)],
                         "dialog order preserved across parallel batches")
        self.assertEqual(seen, [(2, "C2"), (4, "C4")],
                         "progress fires per batch, at the batch's last chat")

    def test_scan_batch_failure_isolation(self):
        import asyncio
        import ulp_hunt
        cs = [self._Chat(i, f"C{i}") for i in (1, 2, 3)]
        docs = {1: [self._Msg(11, self._Doc("a.ulp", 10), 1732300000)],
                3: [self._Msg(31, self._Doc("c.ulp", 10), 1732300000)]}
        client = self._FakeClient([self._Dlg(c) for c in cs], docs,
                                   broken_chats=(2,))
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", batch=3, doc_filter=42))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(1, 11), (3, 31)],
                         "a broken chat inside a batch must not abort siblings")

    def test_resolve_chat_arg(self):
        import ulp_hunt
        self.assertEqual(
            ulp_hunt.resolve_chat_arg("https://t.me/c/4363569216"),
            ["-1004363569216", "4363569216"],
            "channel links resolve via the -100 form first")
        self.assertEqual(ulp_hunt.resolve_chat_arg("4363569216"),
                         ["-1004363569216", "4363569216"])
        self.assertEqual(ulp_hunt.resolve_chat_arg("-1004363569216"),
                         ["-1004363569216"])
        self.assertEqual(ulp_hunt.resolve_chat_arg("@someuser"), ["@someuser"])
        self.assertEqual(ulp_hunt.resolve_chat_arg("   "), [])

    def test_scan_chat(self):
        import asyncio
        import ulp_hunt
        ch = self._Chat(-1004363569216, "ULP Channel")
        docs = {-1004363569216:
                [self._Msg(5, self._Doc("fresh.ulp", 100), 1732300000)]}
        client = self._FakeClient([], docs, chats={"-1004363569216": ch})
        hits = asyncio.run(ulp_hunt.scan_chat(client, "4363569216",
                                              doc_filter=42))
        self.assertEqual(
            [(h["chat_id"], h["msg_id"], h["chat_title"]) for h in hits],
            [(-1004363569216, 5, "ULP Channel")],
            "bare channel id resolves via its -100 form")

    def test_scan_chat_not_found(self):
        import asyncio
        import ulp_hunt
        client = self._FakeClient([], {}, broken_refs=("x",))
        with self.assertRaises(RuntimeError):
            asyncio.run(ulp_hunt.scan_chat(client, "x", doc_filter=42))

    def test_scan_extras_isolation(self):
        import asyncio
        import ulp_hunt
        good = self._Chat(-1001, "Good")
        docs = {-1001: [self._Msg(1, self._Doc("g.ulp", 10), 1732300000)]}
        client = self._FakeClient([], docs,
                                   chats={"-1001": good, "999": self._Chat(999, "Ghost")},
                                   broken_refs=("999",))
        hits = asyncio.run(ulp_hunt.scan_extras(
            client, ["1", "999"], doc_filter=42))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(-1001, 1)],
                         "an unresolvable extra ref is skipped, not fatal")

    def test_extra_chats_env(self):
        import ulp_hunt
        old = os.environ.get("HUNT_EXTRA_CHATS")
        try:
            os.environ.pop("HUNT_EXTRA_CHATS", None)
            self.assertEqual(ulp_hunt.extra_chats(), ["4363569216"],
                             "owner's ULP channel is pinned by default")
            os.environ["HUNT_EXTRA_CHATS"] = "a, b , a,, c"
            self.assertEqual(ulp_hunt.extra_chats(), ["a", "b", "c"])
            os.environ["HUNT_EXTRA_CHATS"] = " "
            self.assertEqual(ulp_hunt.extra_chats(), [])
        finally:
            if old is None:
                os.environ.pop("HUNT_EXTRA_CHATS", None)
            else:
                os.environ["HUNT_EXTRA_CHATS"] = old

    def test_merge_hits_dedupe(self):
        import ulp_hunt
        h1 = {"chat_id": 1, "chat_title": "A", "msg_id": 11, "name": "a.ulp",
              "size": 100, "date_ts": 1732300000}
        h1b = dict(h1)          # same origin, different dict
        h2 = dict(h1, chat_id=2, chat_title="B", msg_id=21, name="b.ulp")
        out = ulp_hunt.merge_hits([h1], [h1b, h2])
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in out],
                         [(1, 11), (2, 21)],
                         "duplicate origin kept once, order preserved")
        self.assertIs(out[0], h1, "first occurrence wins")

    def test_origin_of_and_select_new_hits(self):
        import ulp_hunt
        hits = [
            {"chat_id": 1, "msg_id": 11, "name": "a.ulp", "size": 100,
             "date_ts": 1, "chat_title": "A"},
            {"chat_id": 1, "msg_id": 12, "name": "b.ulp", "size": 200,
             "date_ts": 2, "chat_title": "A"},
            {"chat_id": 2, "msg_id": 21, "name": "big.ulp",
             "size": 10 * 1024 * 1024, "date_ts": 3, "chat_title": "B"},
            {"chat_id": 2, "msg_id": 22, "name": "c.ulp", "size": 5,
             "date_ts": 4, "chat_title": "B"},
        ]
        known = {ulp_hunt.origin_of(hits[0])}
        out = ulp_hunt.select_new_hits(hits, known, max_files=2, max_mb=1)
        self.assertEqual([h["msg_id"] for h in out], [12, 22],
                         "known origin dropped, >1MB skipped, cap 2 kept")
        out2 = ulp_hunt.select_new_hits(hits, set(), max_files=99, max_mb=999)
        self.assertEqual([h["msg_id"] for h in out2], [11, 12, 21, 22],
                         "order preserved with no caps")

    def test_select_new_hits_unlimited(self):
        """max_files=0 → no cap: every new hit is selected ('process as
        much as you want'); oversized files are still skipped."""
        import ulp_hunt
        hits = [
            {"chat_id": 1, "msg_id": i, "name": f"f{i}.ulp", "size": 10,
             "date_ts": i, "chat_title": "A"}
            for i in range(1, 7)
        ] + [{"chat_id": 9, "msg_id": 99, "name": "huge.ulp",
              "size": 10 * 1024 * 1024, "date_ts": 9, "chat_title": "H"}]
        out = ulp_hunt.select_new_hits(hits, set(), max_files=0, max_mb=1)
        self.assertEqual([h["msg_id"] for h in out], [1, 2, 3, 4, 5, 6],
                         "unlimited: all new hits kept, oversized skipped")

    def test_is_excluded_chat(self):
        """The bot must not search itself: 1:1 bot chats are excluded by
        default; HUNT_EXCLUDE_BOTS=0 re-enables; HUNT_EXCLUDE_CHATS lists
        ids to skip."""
        import os
        import ulp_hunt
        keys = ("HUNT_EXCLUDE_BOTS", "HUNT_EXCLUDE_CHATS")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)

            class C:
                def __init__(self, cid, ctype=None):
                    self.id = cid
                    if ctype is not None:
                        self.type = ctype

            self.assertTrue(ulp_hunt.is_excluded_chat(C(7, "bot")),
                            "1:1 bot chats excluded by default")
            self.assertFalse(ulp_hunt.is_excluded_chat(C(8, "channel")))
            self.assertFalse(ulp_hunt.is_excluded_chat(C(9, "private")))
            self.assertFalse(ulp_hunt.is_excluded_chat(C(10)),
                             "no type attr (fakes/legacy) → kept")

            class EnumLike:      # pyrogram ChatType enum shape
                def __init__(self, name):
                    self.name = name
            self.assertTrue(
                ulp_hunt.is_excluded_chat(C(71, EnumLike("BOT"))),
                "pyrogram ChatType enum (name=BOT) excluded live")
            self.assertFalse(
                ulp_hunt.is_excluded_chat(C(72, EnumLike("CHANNEL"))))
            os.environ["HUNT_EXCLUDE_BOTS"] = "0"
            self.assertFalse(ulp_hunt.is_excluded_chat(C(7, "bot")))
            os.environ.pop("HUNT_EXCLUDE_BOTS")
            os.environ["HUNT_EXCLUDE_CHATS"] = "11, 12 , 11"
            self.assertTrue(ulp_hunt.is_excluded_chat(C(11)))
            self.assertTrue(ulp_hunt.is_excluded_chat(C(12, "bot")))
            self.assertFalse(ulp_hunt.is_excluded_chat(C(13)))
        finally:
            for k in keys:
                if saved[k] is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = saved[k]

    def test_scan_skips_bot_chats(self):
        import asyncio
        import ulp_hunt
        good = self._Chat(1, "Alpha"); good.type = "private"
        bot = self._Chat(2, "MyBot"); bot.type = "bot"
        docs = {1: [self._Msg(1, self._Doc("g.ulp", 10), 1732300000)],
                2: [self._Msg(2, self._Doc("b.ulp", 10), 1732300001)]}
        client = self._FakeClient([self._Dlg(good), self._Dlg(bot)], docs)
        hits = asyncio.run(ulp_hunt.scan(client, "ulp", limit_chats=10))
        self.assertEqual([h["chat_id"] for h in hits], [1],
                         "bot chat skipped, sibling kept")
        self.assertEqual([c for c, _ in client.search_calls], [1],
                         "bot chat was never document-searched")

    def test_filter_min_size(self):
        import ulp_hunt
        mk = lambda mid, size: {"chat_id": 1, "msg_id": mid, "name": "x.ulp",
                                "size": size, "date_ts": 1, "chat_title": "A"}
        hits = [mk(1, 5), mk(2, 200_000), mk(3, 110_000)]
        out = ulp_hunt.filter_min_size(hits, 0.1)
        self.assertEqual([h["msg_id"] for h in out], [2, 3],
                         "0.1 MB floor (104857.6 B): 5 B stub dropped, 110 KB kept")
        self.assertEqual(ulp_hunt.filter_min_size(hits, 0.0), hits,
                         "min_mb=0 disables the filter")

    def test_select_new_hits_min_and_dedupe(self):
        import ulp_hunt
        MB = 1_048_576
        mk = lambda cid, mid, name, size: {
            "chat_id": cid, "msg_id": mid, "name": name, "size": size,
            "date_ts": mid, "chat_title": "T"}
        hits = [
            mk(1, 1, "a.ulp", 5),                                # stub
            mk(1, 2, "b.ulp", 50 * MB),
            mk(2, 3, "b.ulp", 50 * MB),                           # repost, same name+size
            mk(2, 4, "B.ULP", 60 * MB),                          # different size → kept
        ]
        out = ulp_hunt.select_new_hits(hits, set(), 0, 4096, min_mb=0.1)
        self.assertEqual([h["msg_id"] for h in out], [2, 4],
                         "stub dropped, same-name+size repost deduped, case-insensitive")

    def test_scan_all_merges_extras(self):
        import asyncio
        import ulp_hunt
        dlg = self._Chat(1, "Dlg")
        extra = self._Chat(-1001, "Extra")
        docs = {1: [self._Msg(1, self._Doc("d.ulp", 10), 1732300000)],
                -1001: [self._Msg(2, self._Doc("e.ulp", 10), 1732300001)]}
        client = self._FakeClient([self._Dlg(dlg)], docs,
                                   chats={"-1001": extra})
        hits = asyncio.run(ulp_hunt.scan_all(client, "ulp",
                                              doc_filter=42,
                                              extras=["1"]))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(1, 1), (-1001, 2)],
                         "dialogs first, extras after, deduped by origin")

    def test_scan_recent_last_n_msgs(self):
        """'Lazy' hourly mode: only the LAST N messages of each chat are
        checked (get_chat_history + local filter), never a full doc search."""
        import asyncio
        import ulp_hunt
        c1 = self._Chat(1, "Alpha")
        docs = {1: [
            self._Msg(1, self._Doc("old.ulp", 10), 1732000000),   # outside last 2
            self._Msg(2, self._Doc("notes.txt", 10), 1732100000), # last 2, no match
            self._Msg(3, self._Doc("new.ulp", 10), 1732200000),   # last 2, match
        ]}
        client = self._FakeClient([self._Dlg(c1)], docs)
        hits = asyncio.run(ulp_hunt.scan_recent(client, limit_chats=1,
                                                limit_msgs=2, extras=[]))
        self.assertEqual([h["msg_id"] for h in hits], [3],
                         "only the last N messages are checked")
        self.assertEqual(client.search_calls, [],
                         "recent mode must not run document searches")

    def test_scan_recent_extras(self):
        import asyncio
        import ulp_hunt
        ch = self._Chat(-1001, "Pinned")
        docs = {-1001: [self._Msg(9, self._Doc("p.ulp", 5), 1732300000)]}
        client = self._FakeClient([], docs, chats={"-1001": ch})
        hits = asyncio.run(ulp_hunt.scan_recent(client, limit_chats=1,
                                                limit_msgs=5,
                                                extras=["1"]))
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits],
                         [(-1001, 9)],
                         "pinned extras are scanned in last-N-messages mode too")

    def test_scan_recent_broken_chat_isolated(self):
        import asyncio
        import ulp_hunt
        cs = [self._Chat(1, "A"), self._Chat(2, "B")]
        docs = {1: [self._Msg(1, self._Doc("a.ulp", 10), 1732300000)]}
        client = self._FakeClient([self._Dlg(c) for c in cs], docs,
                                   broken_chats=(2,))
        # broken chat's get_chat_history raises → isolated, sibling kept
        orig = client.get_chat_history

        async def broken_history(chat_id, limit=0):
            if chat_id == 2:
                raise RuntimeError("flood (test)")
            return await orig(chat_id, limit)

        client.get_chat_history = broken_history
        hits = asyncio.run(ulp_hunt.scan_recent(client, limit_chats=2,
                                                limit_msgs=10, extras=[]))
        self.assertEqual([h["msg_id"] for h in hits], [1])

    def test_select_unchecked(self):
        """Rotation picker: the never-checked dialogs come first (in
        dialog/recency order), then the ones checked longest ago."""
        import ulp_hunt
        dlgs = [self._Dlg(self._Chat(i, f"C{i}")) for i in (1, 2, 3, 4, 5)]
        checked = {2: 500.0, 4: 900.0}    # 1, 3, 5 never checked; 2 oldest
        picks = ulp_hunt.select_unchecked(dlgs, checked, 3)
        self.assertEqual([d.chat.id for d in picks], [1, 3, 5],
                         "never-checked first, dialog order kept")
        picks2 = ulp_hunt.select_unchecked(dlgs, checked, 5)
        self.assertEqual([d.chat.id for d in picks2], [1, 3, 5, 2, 4],
                         "then oldest last-checked; recency breaks ties")

    def test_scan_since(self):
        """Watermark scanner: only messages POSTED AFTER the chat's last
        check are considered (since=0 → all of the last-N window).
        datetime dates (real pyrogram) normalize to unix floats."""
        import asyncio
        import datetime
        import ulp_hunt
        c1 = self._Chat(1, "Alpha")
        dt = datetime.datetime(2026, 12, 23, 10, 0, 0)   # ~epoch 1.77e9
        docs = {1: [
            self._Msg(1, self._Doc("old.ulp", 10), 1000),     # <= since → skip
            self._Msg(2, self._Doc("mid.txt", 10), 2000),     # <= since → skip
            self._Msg(3, self._Doc("new.ulp", 10), 3000),     # > since → hit
            self._Msg(4, self._Doc("newer.ulp", 10), dt),     # datetime → hit
        ]}
        client = self._FakeClient([self._Dlg(c1)], docs)
        # first-ever check: since=0 → whole window
        hits0 = asyncio.run(ulp_hunt.scan_since(client, 1, "Alpha", 0.0,
                                                30, "ulp"))
        self.assertEqual([h["msg_id"] for h in hits0], [4, 3, 1])
        self.assertIsInstance(hits0[0]["date_ts"], float)
        # follow-up check: since=2000 → only what posted after
        hits = asyncio.run(ulp_hunt.scan_since(client, 1, "Alpha", 2000.0,
                                               30, "ulp"))
        self.assertEqual([h["msg_id"] for h in hits], [4, 3])

    def test_resolve_ref(self):
        import asyncio
        import ulp_hunt
        ch = self._Chat(-1001, "Pinned")
        client = self._FakeClient([], {}, chats={"-1001": ch})
        got = asyncio.run(ulp_hunt.resolve_ref(client, "1"))
        self.assertEqual(got.id, -1001,
                         "bare id resolves via its -100 channel form")
        client_bad = self._FakeClient([], {}, broken_refs=("x", "-100x"))
        with self.assertRaises(RuntimeError):
            asyncio.run(ulp_hunt.resolve_ref(client_bad, "x"))

    def test_msg_window(self):
        """First check of a chat gets the bigger seed window (200 msgs);
        subsequent checks get the cheap incremental cap (30 msgs)."""
        import ulp_hunt
        self.assertEqual(ulp_hunt.msg_window(since_ts=0.0, cap=30, seed=200),
                         200, "since_ts=0 → seed window for backlog catchup")
        self.assertEqual(ulp_hunt.msg_window(since_ts=1700000.0, cap=30, seed=200),
                         30, "since_ts > 0 → cheap incremental cap")

    def test_smartdb_hunt_passes(self):
        """hunt_pass_add records a pass and caps history at 50 rows;
        hunt_pass_recent returns newest-first data for /huntlog."""
        import smartdb
        for i in range(55):
            smartdb.hunt_pass_add(picked=30, hits=i, archived=1,
                                 names=[f"file_{i}.ulp"])
        recent = smartdb.hunt_pass_recent(5)
        self.assertEqual(len(recent), 5)
        # newest-first in DB output: pass #54 is newest
        self.assertEqual(recent[-1]["hits"], 54, "most recent pass first")
        self.assertEqual(recent[-1]["names"], ["file_54.ulp"])

    def test_smartdb_ulp_store_search(self):
        """ulp_store_search finds stored ULPs by name substring (case-insensitive)."""
        import smartdb
        import time
        # Clean slate
        conn = smartdb.connect()
        conn.execute("DELETE FROM stored_ulp")
        conn.commit()
        # Add some test rows
        smartdb.ulp_store_add(123, "netflix_combo.ulp", 1000, "/data/d/123/a.ulp", time.time(), "tg:1:1")
        smartdb.ulp_store_add(123, "Netflix_dumps.txt", 2000, "/data/d/123/b.ulp", time.time(), "tg:2:2")
        smartdb.ulp_store_add(123, "hulu_stuff.ulp", 3000, "/data/d/123/c.ulp", time.time(), "tg:3:3")
        smartdb.ulp_store_add(456, "amazon.ulp", 4000, "/data/d/456/d.ulp", time.time(), "tg:4:4")
        conn.commit()

        # Search case-insensitive
        rows = smartdb.ulp_store_search("netflix", 10)
        self.assertEqual(len(rows), 2, "netflix matches 2 rows (case-insensitive)")
        self.assertTrue(all("netflix" in r["name"].lower() for r in rows))

        rows = smartdb.ulp_store_search("NETFLIX", 10)
        self.assertEqual(len(rows), 2)

        rows = smartdb.ulp_store_search("hulu", 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "hulu_stuff.ulp")

        rows = smartdb.ulp_store_search("amazon", 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_id"], 456, "different user_id works")

        rows = smartdb.ulp_store_search("nonexistent", 10)
        self.assertEqual(len(rows), 0)

        # "ulp" substring matches 3 of 4 names (Netflix_dumps.txt doesn't have "ulp")
        rows = smartdb.ulp_store_search("ulp", 10)
        self.assertEqual(len(rows), 3)


class LargeFileFollowUpTests(unittest.TestCase):
    """Regression: after a restart, PicklePersistence restores user_data
    (large_file + file_path → /tmp/combo_*/… — the /tmp file is wiped)
    while /tmp is gone. Typing a keyword must NOT crash with
    FileNotFoundError (owner bug report 2026-12, bot.py _process_keywords)."""

    @staticmethod
    def _fakes():
        import types

        msg = types.SimpleNamespace(
            chat=types.SimpleNamespace(id=42),
            replies=[],
        )

        async def _reply_text(text, **kw):
            msg.replies.append(("text", text))

        async def _reply_markdown(text, **kw):
            msg.replies.append(("md", text))

        msg.reply_text = _reply_text
        msg.reply_markdown = _reply_markdown
        update = types.SimpleNamespace(effective_message=msg)

        class _Ctx:
            pass
        ctx = _Ctx()
        ctx.user_data = {}
        ctx.bot = types.SimpleNamespace()

        async def _noop(*a, **k):
            return None
        ctx.bot.send_chat_action = _noop
        return msg, ctx, update

    def test_missing_file_guard_no_crash(self):
        import asyncio
        import shutil
        import bot
        msg, ctx, update = self._fakes()
        tmp = tempfile.mkdtemp(prefix="combo_")
        try:
            fname = "mix 23.12 #1431.txt"
            fpath = os.path.join(tmp, fname)
            with open(fpath, "w", encoding="utf-8") as fh:
                fh.write("a@netflix.com:user:pass\n")
            # simulate restart: /tmp wiped but user_data (pickle) survives
            shutil.rmtree(tmp)
            ctx.user_data.update({
                "large_file": True,
                "file_path": fpath,
                "file_name": fname,
                "tmp_dir": tmp,
                "combo_mode": "combo",
            })
            asyncio.run(bot._process_keywords(update, ctx, "netflix"))
            # stale refs cleared, state back to IDLE, friendly notice sent
            self.assertNotIn("large_file", ctx.user_data)
            self.assertNotIn("file_path", ctx.user_data)
            self.assertEqual(ctx.user_data.get("state"), "IDLE")
            joined = " ".join(t for _, t in msg.replies)
            self.assertIn("no longer on disk", joined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_existing_file_path_still_works(self):
        import asyncio
        import shutil
        import bot
        msg, ctx, update = self._fakes()
        tmp = tempfile.mkdtemp(prefix="combo_")
        fname = "mix 23.12 #1431.txt"
        fpath = os.path.join(tmp, fname)
        with open(fpath, "w", encoding="utf-8") as fh:
            fh.write("a@netflix.com:user:pass\nb@hulu.com:u:p\n")
        ctx.user_data.update({
            "large_file": True,
            "file_path": fpath,
            "file_name": fname,
            "tmp_dir": tmp,
            "combo_mode": "combo",
        })
        captured = {}

        async def _fake_send_results(m, c, results, label, source):
            captured["n"] = len(results)
            captured["label"] = label
        orig = bot._send_results
        bot._send_results = _fake_send_results
        try:
            asyncio.run(bot._process_keywords(update, ctx, "netflix"))
        finally:
            bot._send_results = orig
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(captured.get("n"), 1, "netflix matched one combo")
        self.assertEqual(ctx.user_data.get("state"), "WAIT_KEYWORD")

    def test_multi_keyword_with_specials(self):
        import asyncio
        import shutil
        import bot
        msg, ctx, update = self._fakes()
        tmp = tempfile.mkdtemp(prefix="combo_")
        fname = "mix.txt"
        fpath = os.path.join(tmp, fname)
        with open(fpath, "w", encoding="utf-8") as fh:
            fh.write(
                "https://netflix.com:a@b.com:pw123\n"
                "1.2.3.4:22\n"
                "api_key=abcdef1234567890XYZ\n"
            )
        ctx.user_data.update({
            "large_file": True,
            "file_path": fpath,
            "file_name": fname,
            "tmp_dir": tmp,
            "combo_mode": "combo",
        })
        captured = []

        async def _fake_send_results(m, c, results, label, source):
            captured.append((label, list(results)))
        orig = bot._send_results
        bot._send_results = _fake_send_results
        try:
            asyncio.run(bot._process_keywords(update, ctx, "netflix, ip, ssh, api"))
        finally:
            bot._send_results = orig
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual([lab for lab, _ in captured],
                         ['"netflix"', "IP:PORT", "IP:22", "API Keys"])
        self.assertEqual(captured[0][1], ["a@b.com:pw123"])
        self.assertEqual(captured[1][1], ["1.2.3.4:22"])
        self.assertEqual(captured[2][1], ["1.2.3.4:22"])
        self.assertIn("api_key=abcdef1234567890XYZ", captured[3][1])


def _import_tg_downloader():
    """Import tg_downloader the way the bot process does: pyrogram needs a
    live event loop at import time on Python >= 3.12, and the module reads
    TELEGRAM_BOT_TOKEN eagerly."""
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:test")
    import tg_downloader
    return tg_downloader


class PoolBuildTests(unittest.TestCase):
    """Multi-account download pool: env/file construction + dedupe."""

    def test_env_wins_file_last(self):
        td = _import_tg_downloader()
        self.assertEqual(
            td._build_pool_sessions("A\nB", "B\nC", ["C", "D"]),
            ["A", "B", "C", "D"],
            "order = env main, env extra, file — deduped, first wins")

    def test_blank_lines_dropped(self):
        td = _import_tg_downloader()
        self.assertEqual(td._build_pool_sessions("  \n\nA", "", [""]), ["A"])
        self.assertEqual(td._build_pool_sessions("", "", []), [])


class PoolAcquireTests(unittest.IsolatedAsyncioTestCase):
    """Round-robin pick / in-flight bookkeeping / bad-session skipping."""

    def setUp(self):
        self.td = _import_tg_downloader()
        td = self.td
        self._saved = {
            "sessions": list(td._pool_sessions),
            "rr": td._pool_rr,
            "inflight": dict(td._pool_inflight),
            "bad": set(td._pool_bad),
            "ensure": td._ensure_pool_client,
        }
        td._pool_sessions = ["s1", "s2", "s3"]
        td._pool_rr = 0
        td._pool_bad.clear()
        td._pool_inflight.clear()

        class FakeCl:
            is_connected = True

        async def fake_ensure(session):
            key = td._session_key(session)
            if key in td._pool_bad:
                return None, 0
            return FakeCl(), 9000
        td._ensure_pool_client = fake_ensure

    def tearDown(self):
        td = self.td
        s = self._saved
        td._pool_sessions = s["sessions"]
        td._pool_rr = s["rr"]
        td._pool_inflight.clear()
        td._pool_inflight.update(s["inflight"])
        td._pool_bad.clear()
        td._pool_bad.update(s["bad"])
        td._ensure_pool_client = s["ensure"]

    async def test_empty_pool(self):
        self.td._pool_sessions = []
        cl, uid, key = await self.td._acquire_pool()
        self.assertIsNone(cl)
        self.assertEqual(uid, 0)
        self.assertEqual(key, "")

    async def test_rotation_and_inflight(self):
        td = self.td
        picked = []
        for _ in range(4):
            cl, uid, key = await td._acquire_pool()
            picked.append(key)
            self.assertIsNotNone(cl)
            self.assertEqual(uid, 9000)
        k1, k2, k3 = (td._session_key(s) for s in ["s1", "s2", "s3"])
        self.assertEqual(picked, [k1, k2, k3, k1], "round-robin, wraps")
        self.assertEqual(td._pool_inflight.get(k1), 2)
        self.assertEqual(td._pool_inflight.get(k2), 1)
        self.assertEqual(td._pool_inflight.get(k3), 1)
        td._release_pool(k1)
        self.assertEqual(td._pool_inflight.get(k1), 1)
        td._release_pool(k1)
        self.assertEqual(td._pool_inflight.get(k1), 0)
        # releasing an unknown/empty key is a no-op
        td._release_pool("")
        td._release_pool(k2)
        td._release_pool(k2)
        self.assertEqual(td._pool_inflight.get(k2), 0)

    async def test_skips_bad_sessions(self):
        td = self.td
        bad_key = td._session_key("s2")
        td._pool_bad.add(bad_key)
        picked = []
        for _ in range(4):
            _, _, key = await td._acquire_pool()
            picked.append(key)
        k1, k3 = td._session_key("s1"), td._session_key("s3")
        self.assertEqual(picked, [k1, k3, k1, k3], "bad account skipped")


class PoolPrimaryTests(unittest.IsolatedAsyncioTestCase):
    """Primary pool member shares the single _user_client (auth-key safety)."""

    def setUp(self):
        self.td = _import_tg_downloader()
        self._saved_ensure = self.td._ensure_pool_client
        self._saved_user = self.td._get_user_client
        self._saved_primary = self.td._USER_SESSION
        self._saved_bad = set(self.td._pool_bad)

    def tearDown(self):
        td = self.td
        td._ensure_pool_client = self._saved_ensure
        td._get_user_client = self._saved_user
        td._USER_SESSION = self._saved_primary
        td._pool_bad.clear()
        td._pool_bad.update(self._saved_bad)

    async def test_primary_delegates_to_user_client(self):
        td = self.td

        class FakeCl:
            is_connected = True

        calls = []

        async def fake_get_user_client(session_string=None):
            calls.append(session_string)
            return FakeCl(), 42

        td._get_user_client = fake_get_user_client
        td._USER_SESSION = "P"
        cl, uid = await td._ensure_pool_client("P")
        self.assertIsNotNone(cl)
        self.assertEqual(uid, 42)
        self.assertEqual(calls, [None], "primary uses the shared user client")
        self.assertIsNone(td._pool_clients.get(td._session_key("P")),
                          "no second pool-side client for the same session")


class DownloadFastPathTests(unittest.IsolatedAsyncioTestCase):
    """The ⚡ fast path fetches the bot-forwarded message with the USER client
    (`get_messages`) and downloads it with the user session — no
    forward-to-Saved-Messages step (that extra forward used to fail and drop
    every download to the ~9 MB/s bot-client fallback)."""

    def setUp(self):
        self.td = _import_tg_downloader()
        td = self.td
        self._saved = {
            "acquire": td._acquire_pool,
            "release": td._release_pool,
            "bot": td._get_bot_client,
            "username": td._BOT_USERNAME,
            "id": td._BOT_ID,
            "attempts": td._FAST_FETCH_ATTEMPTS,
            "delay": td._FAST_FETCH_DELAY,
        }
        td._BOT_USERNAME = "TestBot"
        td._BOT_ID = 123456
        td._FAST_FETCH_ATTEMPTS = 2
        td._FAST_FETCH_DELAY = 0.0

    def tearDown(self):
        td = self.td
        td._acquire_pool = self._saved["acquire"]
        td._release_pool = self._saved["release"]
        td._get_bot_client = self._saved["bot"]
        td._BOT_USERNAME = self._saved["username"]
        td._BOT_ID = self._saved["id"]
        td._FAST_FETCH_ATTEMPTS = self._saved["attempts"]
        td._FAST_FETCH_DELAY = self._saved["delay"]

    async def test_fast_path_fetches_bot_chat_message(self):
        td = self.td
        tmp = tempfile.mkdtemp(prefix="fastpath_")
        self.addCleanup(shutil.rmtree, tmp, True)
        dest = os.path.join(tmp, "out.bin")
        seen = {"get": [], "deleted": [], "labels": [], "released": []}

        class FakeMsg:
            empty = False
            id = 777

        class FakeBotCl:
            async def forward_messages(self, chat_id=None, from_chat_id=None,
                                       message_ids=None):
                seen["forward"] = (chat_id, from_chat_id, message_ids)
                return FakeMsg()

        class FakeUserCl:
            async def get_messages(self, peer, msg_id):
                seen["get"].append((peer, msg_id))
                if peer == "TestBot":
                    raise RuntimeError("PeerIdInvalid")
                return FakeMsg()

            async def download_media(self, msg, file_name=None, progress=None):
                with open(file_name, "wb") as f:
                    f.write(b"x" * 4096)
                seen["download"] = (msg.id, file_name)
                return file_name

            async def delete_messages(self, peer, ids):
                seen["deleted"].append((peer, list(ids)))

        async def fake_acquire():
            return FakeUserCl(), 8319534224, "k1"

        def fake_release(key):
            seen["released"].append(key)

        async def fake_bot():
            return FakeBotCl()

        td._acquire_pool = fake_acquire
        td._release_pool = fake_release
        td._get_bot_client = fake_bot

        async def mode_cb(label):
            seen["labels"].append(label)

        result = await td.download_tg_file(
            "FILEID", dest, None, chat_id=42, message_id=55, mode_cb=mode_cb)
        self.assertEqual(result, dest)
        self.assertEqual(os.path.getsize(dest), 4096)
        self.assertEqual(seen["forward"], (8319534224, 42, 55),
                         "bot forwards into the downloader's own chat")
        self.assertEqual(seen["get"], [("TestBot", 777), (123456, 777)],
                         "@username tried first, numeric bot id fallback")
        self.assertEqual(seen["labels"], ["user session ⚡"])
        self.assertEqual(seen["released"], ["k1"])
        self.assertEqual(seen["deleted"], [(123456, [777])],
                         "forwarded copy cleaned up from the user↔bot chat")

    async def test_fast_path_gives_up_then_bot_fallback(self):
        td = self.td
        tmp = tempfile.mkdtemp(prefix="fastpath_")
        self.addCleanup(shutil.rmtree, tmp, True)
        dest = os.path.join(tmp, "out.bin")
        seen = {"labels": [], "bot_download": 0}

        class FakeMsg:
            empty = False
            id = 777

        class FakeBotCl:
            async def forward_messages(self, chat_id=None, from_chat_id=None,
                                       message_ids=None):
                return FakeMsg()

            async def get_messages(self, chat_id, message_id):
                return FakeMsg()

            async def download_media(self, msg, file_name=None, progress=None):
                seen["bot_download"] += 1
                with open(file_name, "wb") as f:
                    f.write(b"x" * 4096)
                return file_name

        class FakeUserCl:
            async def get_messages(self, peer, msg_id):
                raise RuntimeError("PeerIdInvalid")

        async def fake_acquire():
            return FakeUserCl(), 8319534224, "k1"

        async def fake_bot():
            return FakeBotCl()

        td._acquire_pool = fake_acquire
        td._release_pool = lambda key: None
        td._get_bot_client = fake_bot

        async def mode_cb(label):
            seen["labels"].append(label)

        result = await td.download_tg_file(
            "FILEID", dest, None, chat_id=42, message_id=55, mode_cb=mode_cb)
        self.assertEqual(result, dest)
        self.assertEqual(seen["bot_download"], 1, "bot client fallback used")
        self.assertEqual(seen["labels"][-1], "bot client (user fetch failed)")


class SpecialExtractTests(unittest.TestCase):
    """IP:PORT (+ SSH creds) and API key/token special extractors."""

    def test_ip_ports_all_and_ssh_only(self):
        import combo
        lines = [
            "1.2.3.4:22",
            "ssh://root:toor@5.6.7.8:22",
            "admin:hunter2@9.9.9.9:2222",
            "10.0.0.5:3389:Administrator:Pass123",
            "bad 999.1.1.1:22 and 1.2.3.4:99999",
            "proxy [2001:db8::1]:443",
            "same 1.2.3.4:22",
        ]
        all_ips, label = combo.extract_ip_ports(lines)
        self.assertEqual(label, "IP:PORT")
        self.assertEqual(all_ips, [
            "1.2.3.4:22",
            "ssh://root:toor@5.6.7.8:22",
            "admin:hunter2@9.9.9.9:2222",
            "Administrator:Pass123@10.0.0.5:3389",
            "[2001:db8::1]:443",
        ])
        ssh_only, ssh_label = combo.extract_ip_ports(lines, port_filter={22})
        self.assertEqual(ssh_label, "IP:22")
        self.assertEqual(ssh_only, ["1.2.3.4:22", "ssh://root:toor@5.6.7.8:22"])

    def test_api_keys(self):
        import combo
        lines = [
            "openai=sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "telegram 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
            'api_key="abcdef1234567890XYZ"',
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc",
            "api_key=your_api_key_here_123456",
            "duplicate sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        ]
        res, label = combo.extract_api_keys(lines)
        self.assertEqual(label, "API Keys")
        self.assertIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", res)
        self.assertIn("123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", res)
        self.assertIn("api_key=abcdef1234567890XYZ", res)
        self.assertIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc", res)
        self.assertFalse(any("your_api_key" in r for r in res))
        self.assertEqual(res.count("sk-proj-abcdefghijklmnopqrstuvwxyz123456"), 1)

    def test_aliases_and_dispatch(self):
        import combo
        for kw in ("ip", "IP:PORT", "ipport", "ips"):
            self.assertEqual(combo.special_kind(kw), "ip")
        self.assertEqual(combo.special_kind("ssh"), "ssh")
        self.assertEqual(combo.special_kind("api_keys"), "api")
        self.assertIsNone(combo.special_kind("netflix"))
        self.assertIsNone(combo.special_kind("api.example.com"))
        self.assertEqual(combo.extract_special(["1.2.3.4:22"], "ssh")[0], ["1.2.3.4:22"])

    def test_ip_credential_forms_and_invalid_values(self):
        import combo
        lines = [
            "proxy=admin:hunter2@9.9.9.9:2222",
            "http://1.2.3.4:8080/path?x=1",
            "01.2.3.4:80 1.2.3.4.5:80 1.2.3.4:0 [not:ipv6]:22",
        ]
        res, label = combo.extract_ip_ports(lines)
        self.assertEqual(label, "IP:PORT")
        self.assertEqual(res, [
            "proxy=admin:hunter2@9.9.9.9:2222",
            "1.2.3.4:8080",
        ])

    def test_api_keys_known_providers_and_generic_token(self):
        import combo
        # Built at runtime so the fake fixtures never look like real secrets
        # to scanners / push protection.
        gh_tok     = "ghp" + "_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"
        slack_tok  = "xox" + "b-123456789012-" + "abcdefghijklmnop"
        stripe_tok = "sk_" + "live_" + "51Habcdefghijklmnopqrstuvwx"
        lines = [
            "token: abcdefghijklmnop1234",
            "token: short",
            "github " + gh_tok,
            "slack " + slack_tok,
            "stripe " + stripe_tok,
            "anthropic sk-ant-abcdefghijklmnopqrstuvwxyz123456",
            "api_key=your_api_key_here_123456",
        ]
        res, label = combo.extract_api_keys(lines)
        self.assertEqual(label, "API Keys")
        self.assertIn("token=abcdefghijklmnop1234", res)
        self.assertNotIn("token=short", res)
        self.assertIn(gh_tok, res)
        self.assertIn(slack_tok, res)
        self.assertIn(stripe_tok, res)
        self.assertIn("sk-ant-abcdefghijklmnopqrstuvwxyz123456", res)
        self.assertFalse(any("your_api_key" in r for r in res))

    def test_progress_callback_fires_early_and_at_end(self):
        import combo
        calls = []
        lines = ["https://site.com:user@mail.com:pass", "1.2.3.4:22"] * 2500
        combo.extract_ip_ports(
            lines, progress=lambda d, t, h: calls.append((d, t, h)))
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 2000,
                         "first tick must arrive early, not only at 2%")
        self.assertEqual(calls[-1][0], 5000)
        self.assertEqual(calls[-1][1], 5000)


class StatsSamplingTests(unittest.TestCase):
    """Huge dumps must not block the menu on O(N) exact stats."""

    def test_get_stats_samples_huge_inputs(self):
        import combo
        orig = combo._STATS_SAMPLE
        combo._STATS_SAMPLE = 1000
        try:
            lines = [f"https://site{i % 5}.com:user{i}@mail.com:pass{i}"
                     for i in range(5000)]
            big = combo.get_stats(lines)
            small = combo.get_stats(lines[:50])
        finally:
            combo._STATS_SAMPLE = orig
        self.assertEqual(big["total"], 5000)
        self.assertTrue(big["sampled"])
        self.assertEqual(big["combos"], 5000)
        self.assertIn("site0.com", [d for d, _ in big["top_domains"]])
        self.assertFalse(small["sampled"])
        self.assertEqual(small["total"], 50)


class ExtractBoardEtaTests(unittest.IsolatedAsyncioTestCase):
    """Regression: extraction board showed 'ETA 1223861m 53s' after 1 of
    12.8M lines (one-line speed sample + minutes-only formatting)."""

    def test_eta_str_formats_hours_and_days(self):
        import bot
        self.assertEqual(bot._eta_str(45), "45s")
        self.assertEqual(bot._eta_str(193), "3m 13s")
        self.assertEqual(bot._eta_str(3661), "1h 01m")
        self.assertEqual(bot._eta_str(90000), "1d 01h")
        self.assertEqual(bot._eta_str(0), "—")
        self.assertEqual(bot._eta_str(float("nan")), "—")

    def test_initial_board_does_not_fake_speed_or_eta(self):
        import re
        import bot
        text = bot._extract_board(0, 1, 12_814_631, 0, 0.0, 0, "ssh", "combo")
        plain = re.sub(r"<[^>]+>", "", text)
        self.assertIn("Speed  …", plain)
        self.assertIn("ETA  —", plain)
        self.assertNotIn("lines/s", plain)

    async def test_slow_start_never_shows_bogus_eta(self):
        import re
        import types
        import bot
        total = 12_814_631
        edits, sent = [], []

        class FakeStatus:
            async def edit_text(self, text, **kw):
                edits.append(text)
                return self

        class FakeMsg:
            chat = types.SimpleNamespace(id=42)
            from_user = types.SimpleNamespace(id=42)

            async def reply_text(self, text, **kw):
                edits.append(text)
                return FakeStatus()

        class FakeBot:
            async def send_document(self, **kw):
                sent.append(kw)

        ctx = types.SimpleNamespace(
            user_data={"combo_mode": "combo"}, bot=FakeBot())

        def fake_extract(lines, kw, progress=None):
            progress(1, total, 0)          # first line, like the real ticker
            time.sleep(0.7)
            progress(2_000_000, total, 5)
            time.sleep(0.7)
            return ["1.2.3.4:22"], "IP:22"

        orig_extract, orig_edit = bot.extract_special, bot.edit_html

        async def cap_edit(message, text, **kw):
            edits.append(text)
            return message

        bot.extract_special = fake_extract
        bot.edit_html = cap_edit
        try:
            await bot._extract_with_progress(
                FakeMsg(), ctx, ["x"], "ssh", False, "big.txt")
        finally:
            bot.extract_special = orig_extract
            bot.edit_html = orig_edit

        live = [t for t in edits if "EXTRACTING" in t]
        self.assertGreaterEqual(len(live), 3)
        # Initial board + first poll (1 line in): unknown speed/ETA, never years.
        plain0 = re.sub(r"<[^>]+>", "", live[0])
        self.assertIn("Speed  …", plain0)
        self.assertIn("ETA  —", plain0)
        for text in live:
            plain = re.sub(r"<[^>]+>", "", text)
            eta_line = plain.split("ETA", 1)[1].splitlines()[0].strip()
            self.assertRegex(eta_line,
                             r"^(—|\d+s|\d+m \d{2}s|\d+h \d{2}m|\d+d \d{2}h)$")
            if "2,000,000" not in plain:
                self.assertEqual(eta_line, "—",
                                 f"ETA shown without a real sample: {eta_line}")
        self.assertTrue(any("EXTRACTION COMPLETE" in e for e in edits))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["filename"], "big_IP_22.txt")


class KeywordParsingTests(unittest.TestCase):
    """Multi-keyword input + safe output filenames."""

    def test_parse_keywords(self):
        import bot
        self.assertEqual(
            bot.parse_keywords("netflix, spotify؛ gmail.com\nfoo | netflix ; api"),
            ["netflix", "spotify", "gmail.com", "foo", "api"],
        )
        self.assertEqual(bot.parse_keywords(" te.eg "), ["te.eg"])
        self.assertEqual(bot.parse_keywords(", ;; "), [])

    def test_safe_label_name(self):
        import bot
        self.assertEqual(bot._safe_label_name("IP:PORT"), "IP_PORT")
        self.assertEqual(bot._safe_label_name('"@gmail.com"'), "gmail.com")
        self.assertEqual(bot._safe_label_name("API Keys"), "API_Keys")


class EmojiShadowRegressionTests(unittest.TestCase):
    """Regression: a function must not call the premium-emoji helper e() while
    binding `except ... as e` — Python then treats e as local everywhere in the
    function and raises UnboundLocalError (batch /batch crash, 2026-12)."""

    def test_no_shadowed_emoji_helper_in_bot(self):
        import ast
        bot_path = os.path.join(os.path.dirname(HERE), "bot.py")
        with open(bot_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        bad = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls_e = any(
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "e"
                    for sub in ast.walk(node)
                )
                binds_e = any(
                    isinstance(sub, ast.ExceptHandler) and sub.name == "e"
                    for sub in ast.walk(node)
                )
                if calls_e and binds_e:
                    bad.append(node.name)
        self.assertEqual(bad, [], f"functions shadow e(): {bad}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
