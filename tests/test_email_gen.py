from __future__ import annotations

import httpx
import pytest
import respx

from gologin_farm.email_gen import EmailGen


@respx.mock
def test_create_alias_address_field(cfg):
    respx.post("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(200, json={"address": "test@commandor.my.id"})
    )
    gen = EmailGen(cfg)
    addr = gen.create_alias()
    assert addr == "test@commandor.my.id"


@respx.mock
def test_create_alias_email_field(cfg):
    respx.post("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(200, json={"email": "x@commandor.my.id"})
    )
    gen = EmailGen(cfg)
    addr = gen.create_alias()
    assert addr == "x@commandor.my.id"


@respx.mock
def test_create_alias_nested_data(cfg):
    respx.post("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(200, json={"data": {"email": "nested@commandor.my.id"}})
    )
    gen = EmailGen(cfg)
    addr = gen.create_alias()
    assert addr == "nested@commandor.my.id"


@respx.mock
def test_create_alias_falls_back_on_http_error(cfg):
    """A dead Commandor API must fall back to the configured temp-mail pool."""
    respx.post("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(500)
    )
    gen = EmailGen(cfg)
    address = gen.create_alias()
    assert address.endswith("@commandor.my.id")
    assert address != "test@commandor.my.id"


@respx.mock
def test_create_alias_commandor_mode_still_raises(cfg):
    """Explicit `provider: commandor` keeps surfacing API failures."""
    cfg = {**cfg, "email": {**cfg["email"], "provider": "commandor"}}
    respx.post("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(500)
    )
    gen = EmailGen(cfg)
    with pytest.raises(Exception):
        gen.create_alias()


@respx.mock
def test_list_aliases_returns_list(cfg):
    respx.get("https://commandor.my.id/api/aliases").mock(
        return_value=httpx.Response(200, json=[{"id": "1", "address": "a@b.com"}])
    )
    gen = EmailGen(cfg)
    result = gen.list_aliases()
    assert isinstance(result, list)
    assert result[0]["address"] == "a@b.com"
