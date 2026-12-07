"""Shared fixtures: minimal config + temp proxies file."""
from __future__ import annotations

import pathlib
import pytest


@pytest.fixture
def cfg(tmp_path: pathlib.Path) -> dict:
    proxies_file = tmp_path / "proxies.txt"
    proxies_file.write_text(
        "resi|resi.example.com|10000|user1|pass1\n"
        "dc|dc.example.com|3128|user2|pass2\n",
        encoding="utf-8",
    )
    accounts_file = tmp_path / "accounts.json"
    return {
        "gologin": {
            "signup_url": "https://app.gologin.com/sign_up",
            "success_url_contains": "app.gologin.com",
            "captcha_url": "https://captcha.gologin.com/",
            "turnstile_sitekey": "0x4AAAAAAAQn-wN8S1gi-nJa",
            "sitekey_selector": ".cf-turnstile[data-sitekey]",
            "email_selector": "input[name='email'], input[type='email']",
            "password_selector": "input[name='password'], input[type='password']",
            "confirm_password_selector": "input[name='confirmPassword']",
            "terms_checkbox_selector": "input[type='checkbox']",
            "otp_selector": "input[placeholder*='code']",
            "submit_selector": "#btn-submit, button[type='submit']",
            "turnstile_response_selector": "input[name='cf-turnstile-response']",
        },
        "turnstile": {
            "solver_base": "https://turnstile.commandor.my.id",
            "solve_timeout": 90,
            "pass_origin": True,
        },
        "email": {
            "api_base": "https://commandor.my.id",
            "api_key": "tmk_test",
            "domain": "commandor.my.id",
            "alias_type": "random",
            "otp_wait_timeout": 10,
            "otp_poll_interval": 1,
        },
        "proxy": {
            "file": str(proxies_file),
            "prefer_resi_for_signup": True,
            "health_check_url": "https://api.ipify.org?format=json",
            "health_check_timeout": 10,
        },
        "telegram": {
            "bot_token": "TEST_TOKEN",
            "allowed_user_ids": [12345],
            "notification_chat_id": 0,
        },
        "solver": {
            "headless": True,
            "concurrency": 1,
            "per_run_limit": 2,
            "human_delay_min_ms": 0,
            "human_delay_max_ms": 0,
            "batch_cooldown_sec": 0,
        },
        "paths": {
            "storage_dir": str(tmp_path),
            "accounts_file": str(accounts_file),
            "extracted_proxies_file": str(tmp_path / "extracted_proxies.txt"),
            "log_file": str(tmp_path / "farm.log"),
        },
        "logging": {
            "level": "DEBUG",
            "rotation": "10 MB",
            "retention": "7 days",
        },
    }


@pytest.fixture
def proxies_file(cfg: dict) -> pathlib.Path:
    return pathlib.Path(cfg["proxy"]["file"])
