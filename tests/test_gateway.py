import pytest
import asyncio
from unittest.mock import MagicMock
from gologin_farm.gateway import ProxyGateway


@pytest.fixture
def gw_cfg(tmp_path):
    cust_file = tmp_path / "customers.json"
    inv_file = tmp_path / "inventory.json"
    cust_file.write_text("[]")
    inv_file.write_text("[]")
    return {
        "paths": {
            "storage_dir": str(tmp_path),
            "customers_file": str(cust_file),
            "inventory_file": str(inv_file),
        },
        "gateway": {
            "host": "127.0.0.1",
            "port": 19999,
            "domain": "proxy.testdomain.com"
        }
    }


def test_gateway_auth_lookup(gw_cfg):
    gw = ProxyGateway(gw_cfg)
    
    # Save test customer
    from gologin_farm.panel_service import save_customers
    save_customers(gw_cfg, [{
        "key": "cust_test123",
        "name": "Test User",
        "status": "active",
        "gateway_user": "user_buyer1",
        "gateway_pass": "pass1234",
        "bandwidth_limit_mb": 100.0,
        "bandwidth_used_mb": 10.0,
        "proxies": []
    }])

    # Valid auth
    c = gw.get_customer_by_credentials("user_buyer1", "pass1234")
    assert c is not None
    assert c["key"] == "cust_test123"

    # Wrong pass
    assert gw.get_customer_by_credentials("user_buyer1", "wrongpass") is None

    # Quota exceeded customer
    save_customers(gw_cfg, [{
        "key": "cust_test123",
        "name": "Test User",
        "status": "active",
        "gateway_user": "user_buyer1",
        "gateway_pass": "pass1234",
        "bandwidth_limit_mb": 100.0,
        "bandwidth_used_mb": 100.1,  # Exceeded
        "proxies": []
    }])
    assert gw.get_customer_by_credentials("user_buyer1", "pass1234") is None


@pytest.mark.asyncio
async def test_bandwidth_accumulation(gw_cfg):
    gw = ProxyGateway(gw_cfg)
    from gologin_farm.panel_service import save_customers, load_customers

    save_customers(gw_cfg, [{
        "key": "cust_bw",
        "status": "active",
        "gateway_user": "u",
        "gateway_pass": "p",
        "bandwidth_limit_mb": 500.0,
        "bandwidth_used_mb": 0.0,
        "proxies": []
    }])

    # Record 10 MB (10 * 1024 * 1024 bytes)
    gw.record_bandwidth("cust_bw", 10 * 1024 * 1024)
    await gw._flush_bandwidth()

    updated = load_customers(gw_cfg)
    assert round(updated[0]["bandwidth_used_mb"], 1) == 10.0
