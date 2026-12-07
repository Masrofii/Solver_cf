import pytest
from gologin_farm.node_manager import (
    parse_ssh_credentials,
    load_nodes,
    save_nodes,
    upsert_node,
    delete_node,
    get_node_by_id,
)

def test_parse_ssh_credentials():
    # host:port:user:pass
    res = parse_ssh_credentials("1.2.3.4:2222:root:secret123")
    assert res is not None
    assert res["host"] == "1.2.3.4"
    assert res["port"] == 2222
    assert res["user"] == "root"
    assert res["pass"] == "secret123"
    assert res["id"] == "1.2.3.4:2222"

    # host:user:pass (default 22)
    res2 = parse_ssh_credentials("5.6.7.8:ubuntu:mypass")
    assert res2 is not None
    assert res2["host"] == "5.6.7.8"
    assert res2["port"] == 22
    assert res2["user"] == "ubuntu"
    assert res2["pass"] == "mypass"

    # user:pass@host:port
    res3 = parse_ssh_credentials("admin:pass99@10.0.0.1:2200")
    assert res3 is not None
    assert res3["host"] == "10.0.0.1"
    assert res3["port"] == 2200
    assert res3["user"] == "admin"
    assert res3["pass"] == "pass99"

    # user:pass@host
    res4 = parse_ssh_credentials("admin:pass99@10.0.0.1")
    assert res4 is not None
    assert res4["host"] == "10.0.0.1"
    assert res4["port"] == 22

    # invalid
    assert parse_ssh_credentials("") is None


def test_node_storage_lifecycle(tmp_path):
    cfg = {"paths": {"storage_dir": str(tmp_path)}}
    nodes = load_nodes(cfg)
    assert nodes == []

    node_data = {
        "id": "1.2.3.4:22",
        "host": "1.2.3.4",
        "port": 22,
        "user": "root",
        "status": "online",
    }
    upsert_node(cfg, node_data)
    loaded = load_nodes(cfg)
    assert len(loaded) == 1
    assert loaded[0]["host"] == "1.2.3.4"

    found = get_node_by_id(cfg, "1.2.3.4:22")
    assert found is not None
    assert found["user"] == "root"

    # Update node
    upsert_node(cfg, {"id": "1.2.3.4:22", "status": "stopped"})
    found_updated = get_node_by_id(cfg, "1.2.3.4:22")
    assert found_updated["status"] == "stopped"

    # Delete
    deleted = delete_node(cfg, "1.2.3.4:22")
    assert deleted is True
    assert len(load_nodes(cfg)) == 0
