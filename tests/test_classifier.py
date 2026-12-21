"""Classifier + offline-validator matrix.  All 36 types, all collision guards."""

from __future__ import annotations

import base64
import json
import time
import unittest

from _util import TempDB  # noqa: F401  (path setup)
import db_dump
import checkers


def b64u(obj) -> str:
    raw = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


A35 = "A" * 33
HEX64 = "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d" + "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d"
HEX40 = "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d0a1b2c3d"

SAMPLE = {
    "anthropic": "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx",
    "openrouter": "sk-or-v1-0a1b2c3d4e5f60718293a4b5c6d7e8f9",
    "deepseek": "sk-" + "0123456789abcdef" * 2,
    "openai": "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "groq": "gsk_a1B2c3D4e5F6g7H8i9J0a1B2c3D4e5F6g7H8i9J0",
    "huggingface": "hf_" + "Ab1" * 11,
    "replicate": "r8_" + "Ab1" * 11,
    "mistral": "0123456789abcdef0123456789abcdef",
    "cohere": "0123456789abcdef0123456789abcdef01234567",
    "postmark": "12345678-1234-1234-1234-123456789abc",
    "notion": "secret_" + "A" * 43,
    "github": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
    "gitlab": "glpat-" + "AbCdEf12345678" + "90GhIj",
    "slack_token": "xoxb-123456789012-abcdefghijkl",
    "discord_bot": "MTk4NjIyNDgzNDcxOTI1MjQ4." + "Cl2FMQ." + "ZnCjm1XVW7vRze4b7Cq4se7kKWs",
    "telegram_bot": "123456789:AA" + "x" * 33,
    "sendgrid": "SG." + "A" * 22 + "." + "B" * 43,
    "mailgun": "key-" + "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d",
    "stripe": "sk_live_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
    "vercel": "vercel_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
    "digitalocean": "doo_v1_" + "0a1b2c3d" * 8,
    "gemini": "AIzaSy" + A35,
    "google_maps": "AIzaSy" + A35,
    "evm_private_key": "0x" + HEX64,
    "eth_address": "0x" + HEX40,
    "tron_wallet": "T" + "A" * 33,
    "bitcoin_wallet": "1" + "A" * 33,
    "solana_wallet": "7" + "A" * 42 + "9",
    "aws_access_key": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": b64u({"alg": "HS256", "typ": "JWT"}) + "." + b64u({"sub": "1", "exp": 9999999999}) +
           ".c2lnbmF0dXJlc2lnbmF0dXJl",
    "ssh_private_key": "-----BEGIN OPENSSH PRIVATE KEY-----",
    "slack_webhook": "https://hooks.slack.com/services/T00000000/B00000000/" + "X" * 24,
    "discord_webhook": "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWx",
    "braintree": "0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d",
    "smtp_password": "smtp.mail.example:25:root:toor123",
    "generic_key": "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0Lm9Nb8Vc7",
}

CONTEXT = {
    "mistral": "mistral api key",
    "cohere": "cohere key",
    "postmark": "postmark server token",
    "braintree": "braintree access token",
    "solana_wallet": "solana wallet",
    "gemini": "gemini api key",
}


class TestClassification(unittest.TestCase):
    def test_exactly_36_types(self):
        self.assertEqual(len(db_dump.KEY_TYPES), 36)
        self.assertEqual(len(set(db_dump.KEY_TYPES)), 36)
        self.assertEqual(len(checkers.LIVE_TYPES), 23)
        self.assertEqual(len(checkers.OFFLINE_TYPES), 13)

    def test_matrix(self):
        self.assertEqual(set(SAMPLE), set(db_dump.KEY_TYPES))
        for kind, value in SAMPLE.items():
            with self.subTest(kind=kind):
                got = checkers.classify(value, CONTEXT.get(kind, ""))
                self.assertEqual(got, kind, f"{kind} -> {got}")

    def test_collision_deepseek_before_openai(self):
        self.assertEqual(checkers.classify("sk-" + "a" * 32), "deepseek")
        self.assertEqual(checkers.classify("sk-" + "a" * 48), "openai")
        self.assertEqual(checkers.classify("sk-proj-" + "a" * 30), "openai")

    def test_collision_google(self):
        v = "AIzaSy" + A35
        self.assertEqual(checkers.classify(v), "google_maps")
        self.assertEqual(checkers.classify(v, "gemini key"), "gemini")

    def test_collision_evm_vs_eth(self):
        self.assertEqual(checkers.classify("0x" + HEX64), "evm_private_key")
        self.assertEqual(checkers.classify("0x" + HEX40), "eth_address")

    def test_generic_is_last(self):
        self.assertEqual(checkers.classify("sk-" + "a" * 32), "deepseek")
        self.assertEqual(checkers.classify("gsk_" + "a" * 44), "groq")
        self.assertEqual(checkers.classify("A" * 20), None)
        self.assertEqual(checkers.classify(""), None)

    def test_ip_port(self):
        self.assertEqual(checkers.classify("1.2.3.4:3389"), "ip_port")
        self.assertEqual(db_dump.extract_ip_ports("x 1.2.3.4:3389 y 5.6.7.8:22", (3389,)),
                         ["1.2.3.4:3389"])


class TestOffline(unittest.TestCase):
    def test_jwt_expiry(self):
        expired = (b64u({"alg": "none"}) + "." +
                   b64u({"sub": "x", "exp": int(time.time()) - 60}) + ".sig0000000")
        st, detail = checkers.validate_offline("jwt", expired)
        self.assertEqual(st, "invalid")
        self.assertIn("expired", detail)

        valid = (b64u({"alg": "none"}) + "." +
                 b64u({"sub": "x", "exp": int(time.time()) + 3600}) + ".sig0000000")
        st, detail = checkers.validate_offline("jwt", valid)
        self.assertEqual(st, "valid")
        self.assertIn("expires", detail)

        no_exp = b64u({"alg": "none"}) + "." + b64u({"sub": "x"}) + ".sig0000000"
        self.assertEqual(checkers.validate_offline("jwt", no_exp)[0], "unknown")
        self.assertEqual(checkers.validate_offline("jwt", "a.b")[0], "invalid")

    def test_discord_uid(self):
        uid = 198622483471925248
        tok = base64.urlsafe_b64encode(str(uid).encode()).decode().rstrip("=")
        st, detail = checkers.validate_offline("discord_bot",
                                              f"{tok}.Cl2FMQ.ZnCjm1XVW7vRze4b7Cq4se7kKWs")
        self.assertEqual(st, "unknown")
        self.assertIn(str(uid), detail)

        bad = base64.urlsafe_b64encode(b"12").decode().rstrip("=")
        self.assertEqual(checkers.validate_offline("discord_bot", f"{bad}.x.y")[0], "invalid")
        self.assertEqual(checkers.validate_offline("discord_bot", "mfa.abc")[0], "unknown")

    def test_wallets(self):
        self.assertEqual(checkers.validate_offline("eth_address", "0x" + "0" * 40)[0],
                         "invalid")
        st, detail = checkers.validate_offline("eth_address", "0x" + HEX40)
        self.assertEqual(st, "unknown")
        self.assertIn("format ok", detail)
        self.assertEqual(checkers.validate_offline("bitcoin_wallet", "1" + "A" * 33)[0],
                         "unknown")
        self.assertEqual(checkers.validate_offline("bitcoin_wallet", "bc1q" + "z" * 38)[0],
                         "unknown")
        self.assertEqual(checkers.validate_offline("tron_wallet", "T" + "A" * 32)[0],
                         "invalid")
        self.assertEqual(checkers.validate_offline("solana_wallet", "7" + "A" * 42 + "9")[0],
                         "unknown")

    def test_telegram(self):
        ok = "123456789:AA" + "x" * 33
        self.assertEqual(checkers.validate_offline("telegram_bot", ok)[0], "unknown")
        self.assertEqual(checkers.validate_offline("telegram_bot", "123456789:AA")[0],
                         "invalid")

    def test_never_probed_types_are_unknown(self):
        for kind in ("slack_webhook", "discord_webhook", "evm_private_key", "ssh_private_key",
                     "smtp_password", "solana_wallet"):
            st, _ = checkers.validate_offline(kind, SAMPLE[kind])
            self.assertNotEqual(st, "valid", kind)


if __name__ == "__main__":
    unittest.main(verbosity=2)
