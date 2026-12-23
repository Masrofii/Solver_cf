"""Offline test suite: smartdb, sniper (against a local mock login server), emojis."""

import asyncio
import json
import os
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
