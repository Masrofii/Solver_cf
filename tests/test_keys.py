"""keys.db acceptance: one handle per thread, atomic redeem, single gate chain."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import keys  # noqa: E402


class KeyDB:
    """Point keys.py at a throwaway keys.db for one test."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="ulp-keys-")
        keys.KEYS_DB_PATH = os.path.join(self.dir, "keys.db")
        keys.reset()
        keys.connect()  # create schema
        return self

    def __exit__(self, *exc):
        keys.reset()
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


def run_all(fn, args_list):
    out = [None] * len(args_list)
    errors = []
    barrier = threading.Barrier(len(args_list))

    def worker(i, args):
        try:
            barrier.wait()
            out[i] = fn(*args)
        except Exception as exc:            # surfaced by the assertions below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, a))
               for i, a in enumerate(args_list)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return out


class TestBedrock(unittest.TestCase):
    def test_one_handle_per_thread(self):
        with KeyDB():
            conns = []

            def grab():
                conns.append(keys.db())

            ts = [threading.Thread(target=grab) for _ in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            # a handle is reused inside a thread, but never shared between them
            self.assertEqual(len({id(c) for c in conns}), 6)
            self.assertEqual(keys.db(), keys.db())


class TestRedeem(unittest.TestCase):
    def test_concurrent_distinct_codes_all_apply(self):
        with KeyDB():
            uid = 4242
            keys.ensure_user(uid)
            codes = [keys.issue("vip", 30, count=1)[0] for _ in range(40)]
            started = time.time()
            res = run_all(keys.redeem, [(uid, c) for c in codes])
            self.assertTrue(all(r["ok"] for r in res))
            # every 30-day credit landed: serialised, not lost
            exp = keys.get_user(uid)["expires_at"]
            self.assertGreaterEqual(exp, started + 40 * 30 * 86400 - 5)
            self.assertLessEqual(exp, time.time() + 40 * 30 * 86400 + 5)
            self.assertTrue(keys.is_authorised(uid))

    def test_same_code_twice_only_one_wins(self):
        with KeyDB():
            uid = 777
            keys.ensure_user(uid)
            code = keys.issue("vip", 30, count=1)[0]
            res = run_all(keys.redeem, [(uid, code)] * 20)
            winners = [r for r in res if r["ok"]]
            self.assertEqual(len(winners), 1)
            losers = [r for r in res if not r["ok"]]
            self.assertTrue(all(r["reason"] == "already used" for r in losers))
            # 20 attempts but exactly one 30-day credit
            exp = keys.get_user(uid)["expires_at"]
            self.assertLess(exp - time.time(), 31 * 86400)

    def test_unknown_code(self):
        with KeyDB():
            keys.ensure_user(1)
            self.assertFalse(keys.redeem(1, "NOPE-NOPE-NOPE")["ok"])


class TestGate(unittest.TestCase):
    def test_free_user_is_not_authorised(self):
        with KeyDB():
            keys.ensure_user(9)
            self.assertFalse(keys.is_authorised(9))

    def test_redeem_opens_the_gate(self):
        with KeyDB():
            uid = 10
            keys.ensure_user(uid)
            code = keys.issue("vip", 1, count=1)[0]
            self.assertTrue(keys.redeem(uid, code)["ok"])
            self.assertTrue(keys.is_authorised(uid))

    def test_ban_and_lock_close_the_gate(self):
        with KeyDB():
            uid = 11
            keys.ensure_user(uid)
            keys.redeem(uid, keys.issue("vip", 5, count=1)[0])
            self.assertTrue(keys.is_authorised(uid))
            keys.ban(uid)
            self.assertFalse(keys.is_authorised(uid))
            keys.unban(uid)
            self.assertTrue(keys.is_authorised(uid))
            keys.lock(uid)
            self.assertFalse(keys.is_authorised(uid))


if __name__ == "__main__":
    unittest.main(verbosity=2)
