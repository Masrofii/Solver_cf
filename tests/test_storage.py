from __future__ import annotations

import pathlib

from gologin_farm.storage import (
    append_account,
    append_extracted_proxies,
    count_extracted_proxies,
    count_failed,
    count_ok,
    export_csv,
    load_accounts,
    load_extracted_proxies,
    save_accounts,
)


def test_load_empty(cfg):
    assert load_accounts(cfg) == []


def test_append_and_count(cfg):
    append_account(cfg, {"email": "a@b.com", "status": "ok"})
    append_account(cfg, {"email": "c@d.com", "status": "failed"})
    assert count_ok(cfg) == 1
    assert count_failed(cfg) == 1


def test_corrupt_resets(cfg):
    p = pathlib.Path(cfg["paths"]["accounts_file"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("NOT JSON {{{}}", encoding="utf-8")
    result = load_accounts(cfg)
    assert result == []


def test_save_and_reload(cfg):
    records = [{"email": "x@y.com", "status": "ok"}]
    save_accounts(cfg, records)
    loaded = load_accounts(cfg)
    assert loaded == records


def test_export_csv_empty(cfg):
    csv = export_csv(cfg)
    assert "email" in csv
    assert "password" in csv


def test_export_csv_with_data(cfg):
    append_account(cfg, {
        "email": "test@x.com",
        "password": "Gl_abc",
        "proxy": "resi|host:1000",
        "status": "ok",
        "error": None,
    })
    csv = export_csv(cfg)
    assert "test@x.com" in csv
    assert "ok" in csv


def test_extracted_proxies_append_and_count(cfg):
    assert count_extracted_proxies(cfg) == 0
    added = append_extracted_proxies(
        cfg,
        [
            "u1:p1@geo.example.com:10080",
            "u2:p2@geo.example.com:10080",
        ],
        replenish_pool=True,
    )
    assert added == 2
    assert count_extracted_proxies(cfg) == 2

    # Duplicate should not be added
    added_dup = append_extracted_proxies(
        cfg,
        ["u1:p1@geo.example.com:10080"],
        replenish_pool=True,
    )
    assert added_dup == 0
    assert count_extracted_proxies(cfg) == 2

    # Check pool file got replenished
    pool_file = pathlib.Path(cfg["proxy"]["file"])
    assert pool_file.exists()
    content = pool_file.read_text(encoding="utf-8")
    assert "u1:p1@geo.example.com:10080" in content
    assert "u2:p2@geo.example.com:10080" in content


def test_concurrent_append_accounts(cfg):
    import concurrent.futures

    num_threads = 20

    def _worker(i):
        append_account(cfg, {"email": f"user{i}@test.com", "status": "ok"})

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(_worker, i) for i in range(num_threads)]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    accounts = load_accounts(cfg)
    assert len(accounts) == num_threads
    assert count_ok(cfg) == num_threads
    emails = {a["email"] for a in accounts}
    assert emails == {f"user{i}@test.com" for i in range(num_threads)}


def test_concurrent_append_extracted_proxies(cfg):
    import concurrent.futures

    num_threads = 10

    def _worker(i):
        append_extracted_proxies(
            cfg,
            [f"u{i}:p{i}@geo.example.com:10080", "duplicate@geo.example.com:10080"],
            replenish_pool=True,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(_worker, i) for i in range(num_threads)]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    proxies = load_extracted_proxies(cfg)
    assert len(proxies) == num_threads + 1
