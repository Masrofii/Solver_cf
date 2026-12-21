"""Live-engine acceptance: caps, per-domain concurrency, timeout, cache, dead hosts."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import unittest
import urllib.parse

from _util import TempDB  # noqa: F401
import checkers
import db_dump


class FakeTransport:
    """Counts calls, tracks per-host concurrency, never touches the network."""

    def __init__(self, status: int = 200, delay: float = 0.004,
                 boom_host: str = "", boom_status: int = 404):
        self.status = status
        self.delay = delay
        self.boom_host = boom_host
        self.boom_status = boom_status
        self.calls = 0
        self.by_host = {}
        self.live = {}
        self.peak = {}
        self.timeouts = set()
        self._lock = threading.Lock()

    def __call__(self, url, headers, timeout):
        host = urllib.parse.urlparse(url).netloc
        with self._lock:
            self.calls += 1
            self.by_host[host] = self.by_host.get(host, 0) + 1
            self.live[host] = self.live.get(host, 0) + 1
            self.peak[host] = max(self.peak.get(host, 0), self.live[host])
            self.timeouts.add(timeout)
        try:
            time.sleep(self.delay)
            if host == self.boom_host:
                return self.boom_status, ""
            return self.status, '{"ok":true}'
        finally:
            with self._lock:
                self.live[host] -= 1


def openai_keys(n: int) -> list:
    return [("openai", f"sk-{i:048d}") for i in range(n)]


class TestCaps(unittest.TestCase):
    def test_200k_lines_never_exceed_500_calls(self):
        with TempDB():
            transport = FakeTransport(status=401, delay=0.0)
            pairs = openai_keys(200_000)
            started = time.time()
            report = checkers.run_checks(pairs, transport=transport)
            elapsed = time.time() - started

            self.assertEqual(len(report.results), 200_000)
            self.assertLessEqual(transport.calls, 500)
            self.assertLessEqual(report.calls, 500)
            self.assertGreater(report.cap_hits, 0)
            self.assertTrue(all(t == 10.0 for t in transport.timeouts))
            unknowns = [r for r in report.results if r.status == "unknown"]
            self.assertGreater(len(unknowns), 199_000)
            self.assertTrue(any("call cap" in r.detail for r in unknowns))
            self.assertLess(elapsed, 120, "cap must stop the run, not grind through it")

    def test_per_domain_cap_of_8(self):
        with TempDB():
            transport = FakeTransport(status=200, delay=0.02)
            report = checkers.run_checks(openai_keys(120), transport=transport, cap=500)
            self.assertEqual(report.calls, 120)
            self.assertLessEqual(transport.peak["api.openai.com"], 8)
            self.assertGreaterEqual(transport.peak["api.openai.com"], 2)
            self.assertEqual(report.counts["valid"], 120)

    def test_timeout_is_10s(self):
        with TempDB():
            transport = FakeTransport()
            checkers.run_checks([("openai", "sk-" + "1" * 48)], transport=transport)
            self.assertEqual(transport.timeouts, {10.0})

    def test_dead_host_stops_the_run(self):
        with TempDB():
            transport = FakeTransport(boom_host="api.openai.com", boom_status=404)
            report = checkers.run_checks(openai_keys(40), transport=transport,
                                         per_domain=1)
            self.assertEqual(transport.by_host.get("api.openai.com"), 1)
            self.assertIn("api.openai.com", report.dead_hosts)
            unreachable = [r for r in report.results if "provider unreachable" in r.detail]
            self.assertEqual(len(unreachable), 39)

    def test_connection_error_marks_host_dead(self):
        with TempDB():
            def boom(url, headers, timeout):
                boom.calls += 1
                return None, ""
            boom.calls = 0
            report = checkers.run_checks(openai_keys(10), transport=boom, per_domain=1)
            self.assertEqual(boom.calls, 1)
            self.assertIn("api.openai.com", report.dead_hosts)


class TestCache(unittest.TestCase):
    def test_round_trip_and_cached_marker(self):
        with TempDB() as path:
            transport = FakeTransport(status=401)
            pairs = openai_keys(12)
            first = checkers.run_checks(pairs, transport=transport)
            self.assertEqual(first.calls, 12)

            second = checkers.run_checks(pairs, transport=transport)
            self.assertEqual(second.calls, 0)
            self.assertEqual(second.cache_hits, 12)
            self.assertTrue(all(r.cached for r in second.results))
            self.assertTrue(all("(cached)" in r.detail for r in second.results))
            self.assertEqual(second.counts["invalid"], 12)

            # expiry: the entry is gone 24h later
            checkers.run_checks(pairs, transport=transport, now=time.time() + 90000)
            third = checkers.run_checks(pairs, transport=transport)
            self.assertGreaterEqual(third.calls, 1)

    def test_values_stored_hashed(self):
        with TempDB() as path:
            transport = FakeTransport(status=200)
            key = "sk-" + "7" * 48
            checkers.run_checks([("openai", key)], transport=transport)
            raw = sqlite3.connect(path)
            rows = raw.execute("SELECT key,type,value_hash,status FROM check_results").fetchall()
            raw.close()
            self.assertEqual(len(rows), 1)
            cache_key, kind, value_hash, status = rows[0]
            blob = " ".join(str(x) for x in rows[0])
            self.assertNotIn(key, blob)
            self.assertEqual(kind, "openai")
            self.assertEqual(status, "valid")
            self.assertEqual(cache_key, db_dump.cache_key("openai", key))
            self.assertEqual(value_hash, db_dump.value_hash(key))

    def test_stats_tallies(self):
        with TempDB():
            transport = FakeTransport(status=200)
            checkers.run_checks([("openai", "sk-" + "1" * 48),
                                 ("openai", "sk-" + "2" * 48)], transport=transport)
            stats = checkers.check_stats()
            self.assertEqual(stats["live"], 2)
            self.assertEqual(stats["per_type"]["openai"]["valid"], 2)


class TestScopeRules(unittest.TestCase):
    def test_webhooks_and_wallets_never_probed(self):
        with TempDB():
            transport = FakeTransport()
            pairs = [
                ("slack_webhook", "https://hooks.slack.com/services/T/B/XXXXXXXXXXXXXXXXXXXXXX"),
                ("discord_webhook",
                 "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWx"),
                ("evm_private_key", "0x" + "1" * 64),
                ("eth_address", "0x" + "2" * 40),
                ("bitcoin_wallet", "1" + "A" * 33),
                ("tron_wallet", "T" + "A" * 33),
                ("solana_wallet", "7" + "A" * 42 + "9"),
                ("ssh_private_key", "-----BEGIN OPENSSH PRIVATE KEY-----"),
                ("smtp_password", "smtp.mail.example:25:root:toor123"),
                ("generic_key", "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0Lm9Nb8Vc7"),
                ("aws_access_key", "AKIA" + "ABCDEFGHIJKLMNOP"),
                ("braintree", "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d"),
                ("jwt", "eyJ" + "A" * 12 + ".eyJ" + "B" * 12 + "." + "C" * 12),
            ]
            report = checkers.run_checks(pairs, transport=transport)
            self.assertEqual(transport.calls, 0)
            self.assertEqual(report.calls, 0)
            self.assertEqual(len(report.results), len(pairs))

    def test_accept_filter(self):
        with TempDB():
            transport = FakeTransport()
            pairs = [("openai", "sk-" + "1" * 48), ("github", "ghp_" + "a" * 36)]
            report = checkers.run_checks(pairs, accept=["github"], transport=transport)
            self.assertEqual(transport.calls, 1)
            self.assertIn("api.github.com", transport.by_host)
            self.assertEqual(report.skipped_unselected, 1)

    def test_offline_invalid_short_circuits_check_one(self):
        with TempDB():
            transport = FakeTransport()
            res = checkers.check_one("eyJ" + "A" * 12 + ".eyJ" + "B" * 12 + "." + "C" * 12,
                                     "jwt", transport=transport)
            self.assertEqual(res.status, "unknown")   # no exp claim -> unknown
            self.assertEqual(transport.calls, 0)

            bad_eth = checkers.check_one("0x" + "0" * 40, "eth_address", transport=transport)
            self.assertEqual(bad_eth.status, "invalid")
            self.assertEqual(transport.calls, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
