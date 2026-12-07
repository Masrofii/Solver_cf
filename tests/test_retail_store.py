import os
import shutil
import tempfile
import pytest
from gologin_farm.retail_store import RetailStoreService, load_retail_users, save_retail_users

@pytest.fixture
def temp_cfg():
    td = tempfile.mkdtemp()
    cfg = {
        "paths": {"storage_dir": td},
        "gateway": {
            "domain": "proxy.commandor.my.id",
            "port": 10000,
            "socks_port": 1080
        }
    }
    yield cfg
    shutil.rmtree(td, ignore_errors=True)

def test_retail_user_creation(temp_cfg):
    srv = RetailStoreService(temp_cfg)
    u = srv.get_or_create_user(1234567, "testuser", "Test")
    assert u["telegram_id"] == 1234567
    assert u["username"] == "testuser"
    assert u["wallet_usd"] == 0.0
    assert u["total_data_gb"] == 0.05
    assert u["data_used_gb"] == 0.0
    assert "pgw_" in u["gateway_user"]
    assert len(u["gateway_pass"]) > 0

def test_retail_daily_bonus(temp_cfg):
    srv = RetailStoreService(temp_cfg)
    srv.get_or_create_user(1234567, "testuser", "Test")
    
    # First claim succeeds (+10 MB / 0.01 GB)
    ok, msg, gb = srv.claim_daily_bonus(1234567)
    assert ok is True
    assert gb == 0.01
    assert "Daily Bonus Claimed" in msg

    # Immediate second claim fails with cooldown notice
    ok2, msg2, gb2 = srv.claim_daily_bonus(1234567)
    assert ok2 is False
    assert gb2 == 0.0
    assert "already claimed" in msg2

def test_retail_referrals(temp_cfg):
    srv = RetailStoreService(temp_cfg)
    # Referrer
    ref = srv.get_or_create_user(1000, "referrer", "Ref")
    
    # Add 5 referrals
    for i in range(1, 6):
        srv.get_or_create_user(2000 + i, f"ref_user_{i}", f"Ref{i}", referrer_id=1000)
    
    users = load_retail_users(temp_cfg)
    ref_updated = users[str(1000)]
    assert ref_updated["referrals_count"] == 5
    # Every 5 referrals = +$0.155
    assert ref_updated["wallet_usd"] == 0.155

def test_retail_proxy_endpoint_generator(temp_cfg):
    srv = RetailStoreService(temp_cfg)
    srv.get_or_create_user(1234567, "testuser", "Test")
    
    # Rotating ANY
    ep_rot = srv.build_proxy_endpoint(1234567, proxy_type="rotating", country="ANY")
    assert ep_rot["host"] == "proxy.commandor.my.id"
    assert ep_rot["http_port"] == 10000
    assert "mode-rotating" in ep_rot["username"]
    assert "proxy.commandor.my.id:10000" in ep_rot["formatted_line"]
    
    # Sticky US
    ep_sticky = srv.build_proxy_endpoint(1234567, proxy_type="sticky", country="US", session_id="abc", ttl_minutes=15)
    assert "country-US" in ep_sticky["username"]
    assert "session-abc" in ep_sticky["username"]
    assert "ttl-15" in ep_sticky["username"]
