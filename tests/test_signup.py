from __future__ import annotations

import asyncio
import json
import re

from gologin_farm.signup import (
    _gen_password,
    _rand_delay,
    _register_retryable,
    _register_succeeded,
    _session_from_register,
)


def test_register_retryable_only_for_tunnel_failures():
    assert _register_retryable({"failure": "net::ERR_FAILED"})
    assert _register_retryable({"failure": "net::ERR_TUNNEL_CONNECTION_FAILED"})
    # A real HTTP answer (even a 429) is authoritative; do not double-post.
    assert not _register_retryable({"failure": "net::ERR_FAILED", "status": 429})
    assert not _register_retryable({"status": 400})
    assert not _register_retryable({"cdp_status": 201})
    assert not _register_retryable({})


def test_gen_password_prefix():
    pwd = _gen_password()
    assert pwd.startswith("Gl_")


def test_gen_password_length():
    pwd = _gen_password()
    # Gl_ (3) + token_urlsafe(16) which is ~22 base64url chars
    assert len(pwd) >= 20


def test_gen_password_unique():
    passwords = {_gen_password() for _ in range(100)}
    assert len(passwords) == 100  # collision would be astronomically unlikely


def test_gen_password_charset():
    pwd = _gen_password()
    # token_urlsafe uses base64url: A-Z a-z 0-9 - _
    body = pwd[3:]  # strip Gl_
    assert re.fullmatch(r"[A-Za-z0-9_\-]+", body)


def test_rand_delay_zero(cfg):
    # human_delay set to 0ms in fixture — must complete near-instantly
    asyncio.run(_rand_delay(cfg))


def test_register_succeeded_accepts_cdp_string():
    assert _register_succeeded({"cdp_status": "201"})
    assert _register_succeeded({"status": 200})
    assert not _register_succeeded({"status": 400})
    assert not _register_succeeded({})


def test_register_succeeded_ignores_later_duplicate_failure():
    # Widget auto-submit created the account (201); the button click re-sent
    # the same single-use token and the SPA showed "Invalid captcha code".
    status = {
        "status": 400,
        "body": '{"message":"Invalid captcha code"}',
        "events": [
            {"status": 201, "body": '{"access_token":"a","refresh_token":"r"}'},
            {"status": 400, "body": '{"message":"Invalid captcha code"}'},
        ],
    }
    assert _register_succeeded(status)
    assert _session_from_register(status)["access_token"] == "a"


def test_session_from_body_recovers_tokens():
    body = json.dumps(
        {
            "_id": "user123",
            "access_token": "access-abc",
            "refresh_token": "refresh-def",
            "token": "legacy-token",
        }
    )
    session = _session_from_register({"status": 201, "body": body})
    assert session["access_token"] == "access-abc"
    assert session["refresh_token"] == "refresh-def"
    assert session["user_id"] == "user123"


def test_session_from_body_tolerates_truncated_json():
    # Even if the 201 body was cut mid-token, captured fields still win.
    session = _session_from_register(
        {"status": 201, "body": '{"access_token":"a"', "access_token": "a"}
    )
    assert session["access_token"] == "a"
