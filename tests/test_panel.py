from __future__ import annotations

import base64
import pathlib
import pytest
from starlette.testclient import TestClient

from gologin_farm.panel_app import app
from gologin_farm.panel_service import (
    auto_refresh_all_active_customers,
    format_expiry,
    get_allocated_proxies,
    get_available_proxies,
    get_customer,
    get_inventory_health_summary,
    load_customers,
    load_inventory,
    mark_base_accounts_live,
    mint_inventory_proxies,
    refresh_customer_proxies,
    retire_base_accounts,
    revoke_customer,
    split_proxies,
    sync_inventory_from_extracted,
)
from gologin_farm.storage import append_extracted_proxies


def _admin_headers(cfg: dict) -> dict[str, str]:
    """HTTP Basic credentials the panel accepts (see panel_app._check_admin_auth)."""
    panel = cfg.get("panel", {}) or {}
    user = panel.get("admin_user", "omar")
    password = panel.get("admin_pass", "OmarAdmin2026!")
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_inventory_sync_and_split(cfg):
    # Add proxies to extracted list
    append_extracted_proxies(
        cfg,
        [
            "u1:p1@geo.test.com:10080",
            "u2:p2@geo.test.com:10080",
            "u3:p3@geo.test.com:10080",
        ],
        replenish_pool=False,
    )

    # Sync into inventory
    synced = sync_inventory_from_extracted(cfg)
    assert synced == 3

    avail = get_available_proxies(cfg)
    assert len(avail) == 3

    # Split 2 proxies for Customer Alice
    cust = split_proxies(
        cfg=cfg,
        count=2,
        customer_name="Alice",
        bandwidth_limit_mb=500.0,
        duration_days=5,
    )
    assert cust["name"] == "Alice"
    assert cust["proxy_count"] == 2
    assert cust["status"] == "active"
    assert len(cust["proxies"]) == 2

    # CRITICAL: Verify allocated proxies do NOT show in available stock anymore
    avail_after = get_available_proxies(cfg)
    assert len(avail_after) == 1
    avail_lines = {p["line"] for p in avail_after}
    allocated_lines = {p["line"] for p in cust["proxies"]}
    # No overlap
    assert not avail_lines.intersection(allocated_lines)

    allocated = get_allocated_proxies(cfg)
    assert len(allocated) == 2

    # Lookup customer
    found = get_customer(cfg, cust["key"])
    assert found is not None
    assert found["key"] == cust["key"]

    # Revoke with release to pool
    revoked = revoke_customer(cfg, cust["key"], release_proxies=True)
    assert revoked is True
    avail_released = get_available_proxies(cfg)
    assert len(avail_released) == 3


def test_split_insufficient_stock_raises(cfg):
    with pytest.raises(ValueError, match="Not enough available proxies"):
        split_proxies(cfg, count=999, customer_name="Bob")


def test_panel_api_endpoints(cfg):
    app.state.cfg = cfg
    # Prepare some stock
    append_extracted_proxies(
        cfg,
        ["client_u1:p1@geo.test.com:10080", "client_u2:p2@geo.test.com:10080"],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    client = TestClient(app)
    auth = _admin_headers(cfg)

    # Admin APIs must reject anonymous callers (they expose stock/customers).
    for path in ("/api/admin/stats", "/api/admin/inventory"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/admin/split", json={"count": 1}).status_code == 401
    assert client.post("/api/admin/auto-refresh").status_code == 401
    assert client.delete("/api/admin/customer/whatever").status_code == 401

    # 1. Admin stats
    res = client.get("/api/admin/stats", headers=auth)
    assert res.status_code == 200
    data = res.json()
    assert "available_stock" in data
    assert "total_mined" in data

    # 2. Split API
    split_res = client.post(
        "/api/admin/split",
        headers=auth,
        json={"count": 1, "customer_name": "API_Client", "bandwidth_limit_mb": 200, "duration_days": 3},
    )
    assert split_res.status_code == 200
    cust_data = split_res.json()
    key = cust_data["key"]
    assert key.startswith("cust_")
    assert cust_data["proxy_count"] == 1

    # 3. Customer Web Portal HTML
    portal_res = client.get(f"/portal/{key}")
    assert portal_res.status_code == 200
    assert "API_Client" in portal_res.text
    assert key in portal_res.text

    # 4. Customer JSON API
    cust_api_res = client.get(f"/api/customer/{key}")
    assert cust_api_res.status_code == 200
    assert cust_api_res.json()["name"] == "API_Client"
    assert "bandwidth_percentage_used" in cust_api_res.json()

    # 5. Customer txt export (strictly branded gateway endpoints, NO carrier leaks)
    txt_res = client.get(f"/api/customer/{key}/proxies.txt")
    assert txt_res.status_code == 200
    assert "proxy.commandor.my.id:10000" in txt_res.text
    assert "geo.test.com" not in txt_res.text

    # 6. Admin Dashboard HTML (Protected by Auth)
    admin_unauth = client.get("/omar")
    assert admin_unauth.status_code == 401

    admin_res = client.get("/omar", auth=("omar", "OmarAdmin2026!"))
    assert admin_res.status_code == 200
    assert "Seller &amp; Inventory Panel" in admin_res.text or "Seller & Inventory Panel" in admin_res.text


def test_split_flexible_duration_and_unlimited(cfg):
    append_extracted_proxies(
        cfg,
        [
            "pkg1:p1@geo.test.com:10080",
            "pkg2:p2@geo.test.com:10080",
            "pkg3:p3@geo.test.com:10080",
        ],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    # 1. Split package with 30-day default duration
    pkg_30d = split_proxies(
        cfg=cfg,
        count=1,
        customer_name="Monthly_Buyer",
        duration_days=30,
    )
    assert pkg_30d["duration_days"] == 30
    assert pkg_30d["expires_at"] is not None
    assert "left" in format_expiry(pkg_30d["expires_at"])

    # 2. Split package with Unlimited duration (duration_days=0)
    pkg_unlimited = split_proxies(
        cfg=cfg,
        count=1,
        customer_name="Lifetime_VIP",
        duration_days=0,
    )
    assert pkg_unlimited["duration_days"] == 0
    assert pkg_unlimited["expires_at"] is None
    assert format_expiry(pkg_unlimited["expires_at"]) == "Unlimited"

    # Verify get_customer does not expire unlimited package
    found = get_customer(cfg, pkg_unlimited["key"])
    assert found is not None
    assert found["status"] == "active"


def test_inventory_health_summary_longevity(cfg):
    append_extracted_proxies(
        cfg,
        [
            "aged_u1:p1@geo.test.com:10080",
            "aged_u2:p2@geo.test.com:10080",
        ],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    summary = get_inventory_health_summary(cfg)
    assert "total_mined" in summary
    assert "available_stock" in summary
    assert "allocated_sold" in summary
    assert "oldest_proxy_days" in summary
    assert "proxies_ge_7_days" in summary
    assert summary["available_stock"] >= 2


def test_default_bandwidth_calculation_per_proxy(cfg):
    append_extracted_proxies(
        cfg,
        [
            "bw1:p1@geo.test.com:10080",
            "bw2:p2@geo.test.com:10080",
            "bw3:p3@geo.test.com:10080",
        ],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    # Split 3 proxies without specifying bandwidth -> should default to 3 * 100 MB = 300.0 MB (0.30 GB)
    cust = split_proxies(
        cfg=cfg,
        count=3,
        customer_name="BW_Tester",
    )
    assert cust["bandwidth_limit_mb"] == 300.0
    assert cust["proxy_count"] == 3


@pytest.mark.asyncio
async def test_auto_refresh_warranty_replacement(cfg):
    # Stock: 2 proxies allocated to customer, 2 fresh proxies in reserve
    append_extracted_proxies(
        cfg,
        [
            "user_px1:pwd1@geo.test.com:10080",
            "user_px2:pwd2@geo.test.com:10080",
            "reserve_px1:rpwd1@geo.test.com:10080",
            "reserve_px2:rpwd2@geo.test.com:10080",
        ],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    cust = split_proxies(
        cfg=cfg,
        count=2,
        customer_name="Warranty_Buyer",
        bandwidth_limit_mb=200.0,  # 0.20 GB
    )
    key = cust["key"]
    initial_lines = [p["line"] for p in cust["proxies"]]
    dead_line = initial_lines[0]

    # Mock test function: px1 fails/dies, px2 is alive
    async def mock_test(p_dict):
        if p_dict["line"] == dead_line:
            return {"ok": False, "error": "Connection reset by peer"}
        return {"ok": True, "ip": "1.2.3.4", "latency_ms": 120.0}

    # Buyer has 200 MB quota (used 0) -> qualifies for auto-refresh
    result = await refresh_customer_proxies(cfg, key, test_fn=mock_test)
    assert result["ok"] is True
    assert result["tested_dead"] == 1
    assert result["tested_ok"] == 1
    assert result["replaced"] == 1
    assert len(result["replacements"]) == 1
    assert result["replacements"][0]["old_proxy"] == dead_line

    # Verify customer's package has been updated
    updated_cust = get_customer(cfg, key)
    updated_lines = [p["line"] for p in updated_cust["proxies"]]
    assert dead_line not in updated_lines
    assert updated_cust["replacements_count"] == 1

    # Verify dead proxy is marked as dead in inventory
    inv = load_inventory(cfg)
    dead_records = [p for p in inv if p.get("line") == dead_line]
    assert len(dead_records) == 1
    assert dead_records[0]["status"] == "dead"


@pytest.mark.asyncio
async def test_auto_refresh_bandwidth_depleted_rejects(cfg):
    append_extracted_proxies(
        cfg,
        ["depleted_px1:p1@geo.test.com:10080", "reserve_px:rp@geo.test.com:10080"],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    cust = split_proxies(
        cfg=cfg,
        count=1,
        customer_name="Exhausted_Buyer",
        bandwidth_limit_mb=100.0,
    )
    # Simulate buyer having exhausted their bandwidth
    customers = load_customers(cfg)
    for c in customers:
        if c["key"] == cust["key"]:
            c["bandwidth_used_mb"] = 100.0  # 0 remaining
    from gologin_farm.panel_service import save_customers
    save_customers(cfg, customers)

    async def mock_fail(p):
        return {"ok": False, "error": "offline"}

    result = await refresh_customer_proxies(cfg, cust["key"], test_fn=mock_fail)
    assert result["ok"] is False
    assert "depleted" in result["error"].lower()


@pytest.mark.asyncio
async def test_auto_refresh_api_endpoints(cfg):
    app.state.cfg = cfg
    append_extracted_proxies(
        cfg,
        ["api_px1:p1@geo.test.com:10080", "api_px2:p2@geo.test.com:10080"],
        replenish_pool=False,
    )
    sync_inventory_from_extracted(cfg)

    client = TestClient(app)
    auth = _admin_headers(cfg)
    split_res = client.post(
        "/api/admin/split",
        headers=auth,
        json={"count": 1, "customer_name": "API_Refresh_Buyer"},
    )
    assert split_res.status_code == 200
    key = split_res.json()["key"]

    # Customer refresh API endpoint
    ref_res = client.post(f"/api/customer/{key}/refresh")
    assert ref_res.status_code == 200
    data = ref_res.json()
    assert "total_proxies" in data
    assert "tested_ok" in data

    # Admin fleet refresh API endpoint
    admin_ref_res = client.post("/api/admin/auto-refresh", headers=auth)
    assert admin_ref_res.status_code == 200
    assert isinstance(admin_ref_res.json(), list)


def test_docs_page(cfg):
    app.state.cfg = cfg
    client = TestClient(app)
    res = client.get("/docs")
    assert res.status_code == 200
    assert "Residential Proxy Fleet Documentation" in res.text
    assert "Connection Endpoints" in res.text
    assert "Geo-Targeting" in res.text
    assert "GoLogin" in res.text


def _a_shape_cfg(cfg: dict) -> dict:
    storage = pathlib.Path(cfg["paths"]["storage_dir"])
    cfg["proxy"]["a_shape"] = {
        "enabled": True,
        "store_file": str(storage / "base_accounts.txt"),
        "dead_store_file": str(storage / "dead_bases.txt"),
        "live_store_file": str(storage / "live_bases.txt"),
        "host": "geo.example.com",
        "port": "10080",
        "countries": ["US"],
    }
    (storage / "base_accounts.txt").write_text(
        "base-live:pass1\nbase-dead:pass2\nbase-other:pass3\n",
        encoding="utf-8",
    )
    return cfg


def test_retire_base_accounts_moves_live_to_dead(cfg):
    cfg = _a_shape_cfg(cfg)
    storage = pathlib.Path(cfg["paths"]["storage_dir"])
    (storage / "live_bases.txt").write_text(
        "base-live:pass1\nbase-dead:pass2\n", encoding="utf-8"
    )

    retired = retire_base_accounts(cfg, {("base-dead", "pass2")})
    assert retired == 1
    live = (storage / "live_bases.txt").read_text(encoding="utf-8")
    assert "base-dead" not in live
    assert "base-live" in live
    dead = (storage / "dead_bases.txt").read_text(encoding="utf-8")
    assert "base-dead:pass2" in dead
    # Retiring twice must not duplicate the row.
    assert retire_base_accounts(cfg, {("base-dead", "pass2")}) == 0


def test_mint_prefers_live_bases_and_skips_dead(cfg):
    cfg = _a_shape_cfg(cfg)
    storage = pathlib.Path(cfg["paths"]["storage_dir"])
    (storage / "live_bases.txt").write_text("base-live:pass1\n", encoding="utf-8")
    (storage / "dead_bases.txt").write_text("base-dead:pass2\n", encoding="utf-8")

    minted = mint_inventory_proxies(cfg, 3, "US")
    assert len(minted) == 3
    assert {item["base"] for item in minted} == {"base-live"}


def test_mark_base_accounts_live_skips_retired(cfg):
    cfg = _a_shape_cfg(cfg)
    storage = pathlib.Path(cfg["paths"]["storage_dir"])
    (storage / "dead_bases.txt").write_text("base-dead:pass2\n", encoding="utf-8")

    assert mark_base_accounts_live(
        cfg, {("base-live", "pass1"), ("base-dead", "pass2")}
    ) == 1
    live = (storage / "live_bases.txt").read_text(encoding="utf-8")
    assert "base-live:pass1" in live
    assert "base-dead" not in live
    # Already cached -> no duplicate append.
    assert mark_base_accounts_live(cfg, {("base-live", "pass1")}) == 0
