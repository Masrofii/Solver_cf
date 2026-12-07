from __future__ import annotations

import asyncio
import unittest.mock as mock

import pytest

from gologin_farm.runner import Runner


@pytest.mark.asyncio
async def test_lock_prevents_double_run(cfg):
    runner = Runner(cfg)
    # Hold the lock externally to simulate an in-progress batch
    async with runner._lock:
        result = await runner.run_batch(1)
    assert "error" in result
    assert "Already running" in result["error"]


@pytest.mark.asyncio
async def test_run_batch_no_proxies(cfg, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    cfg2 = {**cfg, "proxy": {**cfg["proxy"], "file": str(empty)}}
    runner = Runner(cfg2)

    with mock.patch("gologin_farm.runner.signup_one") as mock_signup:
        summary = await runner.run_batch(1)

    # No proxies -> failed without ever calling signup_one
    assert summary["failed"] >= 1
    mock_signup.assert_not_called()


@pytest.mark.asyncio
async def test_health_check_shape(cfg):
    runner = Runner(cfg)
    with mock.patch.object(runner._solver, "health", return_value={"ok": True}):
        with mock.patch.object(runner._pool, "health_check", return_value=False):
            h = await runner.health_check()

    assert "solver" in h
    assert "proxy_pool" in h
    assert "proxy_sample_ok" in h
    assert "accounts_ok" in h
    assert "accounts_failed" in h
    assert "extracted_proxies" in h
    assert "batch_running" in h


@pytest.mark.asyncio
async def test_is_running_flag(cfg):
    runner = Runner(cfg)
    assert runner.is_running is False


@pytest.mark.asyncio
async def test_runner_threads_configuration(cfg):
    runner = Runner(cfg)
    assert runner.threads >= 1
    runner.set_threads(5)
    assert runner.threads == 5
    runner.threads = 10
    assert runner.threads == 10
    # Values < 1 clamped to 1
    runner.threads = 0
    assert runner.threads == 1


@pytest.mark.asyncio
async def test_run_batch_multi_threaded_execution(cfg):
    cfg_multi = {
        **cfg,
        "solver": {**cfg["solver"], "per_run_limit": 10, "batch_cooldown_sec": 0},
    }
    runner = Runner(cfg_multi)

    concurrent_runs = 0
    max_concurrent = 0
    lock = asyncio.Lock()

    async def mock_signup(**kwargs):
        nonlocal concurrent_runs, max_concurrent
        async with lock:
            concurrent_runs += 1
            if concurrent_runs > max_concurrent:
                max_concurrent = concurrent_runs
        await asyncio.sleep(0.05)
        async with lock:
            concurrent_runs -= 1
        return {
            "idx": kwargs.get("idx", 0),
            "email": f"test_{kwargs.get('idx')}@test.com",
            "password": "pass",
            "proxy": "resi|test:1000",
            "status": "ok",
            "extracted_proxies": ["u:p@host:1000"],
        }

    with mock.patch("gologin_farm.runner.signup_one", side_effect=mock_signup):
        summary = await runner.run_batch(count=6, threads=3)

    assert summary["total"] == 6
    assert summary["ok"] == 6
    assert summary["threads_used"] == 3
    # Verifies multiple threads actually executed concurrently (at least > 1 concurrent worker)
    assert max_concurrent >= 2


@pytest.mark.asyncio
async def test_health_check_includes_threads(cfg):
    runner = Runner(cfg)
    runner.set_threads(4)
    with mock.patch.object(runner._solver, "health", return_value={"ok": True}):
        with mock.patch.object(runner._pool, "health_check", return_value=True):
            h = await runner.health_check()

    assert h["threads"] == 4
    assert "active_workers" in h
