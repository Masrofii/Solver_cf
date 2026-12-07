from __future__ import annotations

from gologin_farm.proxy_pool import ProxyPool, parse_proxy_line


def test_load_and_count(cfg):
    pool = ProxyPool(cfg)
    counts = pool.count()
    assert counts["resi"] == 1
    assert counts["dc"] == 1
    assert counts["total"] == 2


def test_pick_prefers_resi(cfg):
    pool = ProxyPool(cfg)
    # With prefer_resi=True and exactly 1 resi proxy, must always return resi
    for _ in range(10):
        p = pool.pick(prefer_resi=True)
        assert p is not None
        assert p.type == "resi"


def test_pick_any_when_no_resi(cfg, tmp_path):
    empty_resi = tmp_path / "only_dc.txt"
    empty_resi.write_text("dc|dc.example.com|3128|user|pass\n", encoding="utf-8")
    cfg2 = {**cfg, "proxy": {**cfg["proxy"], "file": str(empty_resi)}}
    pool = ProxyPool(cfg2)
    p = pool.pick(prefer_resi=True)
    assert p is not None
    assert p.type == "dc"


def test_pick_no_proxies(cfg, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    cfg2 = {**cfg, "proxy": {**cfg["proxy"], "file": str(empty)}}
    pool = ProxyPool(cfg2)
    assert pool.pick() is None


def test_all_proxies(cfg):
    pool = ProxyPool(cfg)
    labels = pool.all_proxies()
    assert len(labels) == 2


def test_skip_malformed_lines(cfg, tmp_path):
    bad = tmp_path / "bad.txt"
    bad.write_text(
        "resi|good.host|1000|u|p\n"
        "this_is_bad\n"
        "also|bad|line\n",
        encoding="utf-8",
    )
    cfg2 = {**cfg, "proxy": {**cfg["proxy"], "file": str(bad)}}
    pool = ProxyPool(cfg2)
    assert pool.count()["total"] == 1


def test_parse_proxy_line_strips_utf8_bom():
    # PowerShell's `Set-Content -Encoding utf8` prepends a BOM.  It must not
    # corrupt the proxy type of the first line.
    proxy = parse_proxy_line("\ufeffresi|127.0.0.1|18091|user|pass")
    assert proxy is not None
    assert proxy.type == "resi"
    assert proxy.host == "127.0.0.1"


def test_load_standard_user_pass_format(cfg, tmp_path):
    pfile = tmp_path / "custom_proxies.txt"
    pfile.write_text(
        "HVtqqilzN4JK1uiV:t7FUf6k9NoaYVEx0@geo.floppydata.com:10080\n"
        "http://3AQz7VIqUAt4GCBa:IHJYm6NSdPUFQLdR@geo.floppydata.com:10080\n"
        "geo.floppydata.com:10080:myuser:mypass\n",
        encoding="utf-8",
    )
    cfg2 = {**cfg, "proxy": {**cfg["proxy"], "file": str(pfile)}}
    pool = ProxyPool(cfg2)
    assert pool.count()["total"] == 3
    p = pool.pick()
    assert p is not None
    assert p.host == "geo.floppydata.com"
    assert p.port == "10080"


def test_concurrent_pick_thread_safety(cfg):
    import concurrent.futures

    pool = ProxyPool(cfg)
    num_threads = 20
    results = []

    def _worker():
        return pool.pick(prefer_resi=False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(_worker) for _ in range(num_threads)]
        for f in concurrent.futures.as_completed(futures):
            results.append(f.result())

    assert len(results) == num_threads
    assert all(p is not None for p in results)
