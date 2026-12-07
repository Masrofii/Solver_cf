import pytest
from gologin_farm.nexa_core import parse_username, Route, Upstream, parse_import_line
from gologin_farm.gateway import ProxyGateway


def test_parse_username_grammar():
    # 1. Standard Nexa grammar
    user, route = parse_username("cust123-country-FR-session-42-ttl-30-mode-sticky")
    assert user == "cust123"
    assert route.country == "FR"
    assert route.session == "42"
    assert route.ttl == 1800
    assert route.mode == "sticky"
    assert route.sticky_key == "42"

    # 2. Legacy sticky format
    user2, route2 = parse_username("user_abc-sticky-xyz")
    assert user2 == "user_abc"
    assert route2.session == "xyz"
    assert route2.sticky_key == "xyz"

    # 3. Farm node targeting
    user3, route3 = parse_username("user_6c6VKu-1")
    assert user3 == "user_6c6VKu"
    assert route3.node_idx == 0

    # 4. Country suffix
    user4, route4 = parse_username("user_test-us")
    assert user4 == "user_test"
    assert route4.country == "US"


def test_parse_import_line():
    p1 = parse_import_line("direct")
    assert p1["scheme"] == "direct"

    p2 = parse_import_line("socks5://admin:pass123@1.2.3.4:1080|country=DE")
    assert p2["scheme"] == "socks5"
    assert p2["host"] == "1.2.3.4"
    assert p2["port"] == 1080
    assert p2["user"] == "admin"
    assert p2["pass"] == "pass123"
    assert p2["country"] == "DE"

    p3 = parse_import_line("node_fr=http://user:secret@10.0.0.1:8080")
    assert p3["name"] == "node_fr"
    assert p3["scheme"] == "http"
    assert p3["host"] == "10.0.0.1"


def test_gateway_customer_auth(tmp_path):
    # Self-contained fixture: the gateway authenticates against customers.json,
    # so the test must not depend on whatever customers the live farm has.
    import json

    cust_file = tmp_path / "customers.json"
    cust_file.write_text(
        json.dumps(
            [
                {
                    "key": "cust_gw_test",
                    "name": "Gateway Test",
                    "status": "active",
                    "gateway_user": "user_GWTEST",
                    "gateway_pass": "s3cret",
                    "proxies": [],
                    "bandwidth_limit_mb": 0,
                    "bandwidth_used_mb": 0.0,
                    "expires_at": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        ),
        encoding="utf-8",
    )
    cfg = {
        "gateway": {"host": "127.0.0.1", "port": 10000, "socks_port": 1080},
        "paths": {"customers_file": str(cust_file), "storage_dir": str(tmp_path)},
    }
    gw = ProxyGateway(cfg)

    cust = gw.get_customer_by_credentials("user_GWTEST-country-US-session-abc", "s3cret")
    assert cust is not None
    assert cust["key"] == "cust_gw_test"
    route = cust["_route"]
    assert route.country == "US"
    assert route.session == "abc"

    # Wrong secret and unknown user must both fail.
    assert gw.get_customer_by_credentials("user_GWTEST", "wrong") is None
    assert gw.get_customer_by_credentials("user_UNKNOWN", "s3cret") is None

    # Expired customers are rejected even with valid credentials.
    data = json.loads(cust_file.read_text(encoding="utf-8"))
    data[0]["expires_at"] = "2020-01-01T00:00:00+00:00"
    cust_file.write_text(json.dumps(data), encoding="utf-8")
    import os, time

    os.utime(cust_file, (time.time() + 5, time.time() + 5))  # bust the mtime cache
    gw2 = ProxyGateway(cfg)
    assert gw2.get_customer_by_credentials("user_GWTEST", "s3cret") is None
