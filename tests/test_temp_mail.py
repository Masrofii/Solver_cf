from __future__ import annotations

import json
import pathlib

import httpx
import pytest
import respx

from gologin_farm.temp_mail import (
    CommandorForwardProvider,
    GuerrillaMailProvider,
    MailTmProvider,
    TempMailIoProvider,
    TempMailLolProvider,
    TempMailManager,
    get_email_session,
    register_email_session,
)


def test_session_registry():
    register_email_session("alice@example.com", "test-prov", {"token": "123"})
    entry = get_email_session("ALICE@example.com")
    assert entry is not None
    prov, session = entry
    assert prov == "test-prov"
    assert session["token"] == "123"


@respx.mock
def test_temp_mail_io_create_and_fetch():
    respx.post("https://api.internal.temp-mail.io/api/v3/email/new").mock(
        return_value=httpx.Response(200, json={"email": "test@domain.com", "token": "tok123"})
    )
    respx.get("https://api.internal.temp-mail.io/api/v3/email/test@domain.com/messages").mock(
        return_value=httpx.Response(200, json=[{"body_text": "Your code is 123456"}])
    )
    p = TempMailIoProvider()
    email, session = p.create()
    assert email == "test@domain.com"
    assert session["token"] == "tok123"

    emails = p.fetch_emails(email, session)
    assert len(emails) == 1
    assert "123456" in emails[0]


@respx.mock
def test_tempmail_lol_create_and_fetch():
    respx.get("https://api.tempmail.lol/v2/inbox/create").mock(
        return_value=httpx.Response(200, json={"address": "user@lol.com", "token": "lol_tok"})
    )
    respx.get("https://api.tempmail.lol/v2/inbox?token=lol_tok").mock(
        return_value=httpx.Response(200, json={"emails": [{"body": "OTP: 998877"}]})
    )
    p = TempMailLolProvider()
    email, session = p.create()
    assert email == "user@lol.com"
    assert session["token"] == "lol_tok"

    emails = p.fetch_emails(email, session)
    assert len(emails) == 1
    assert "998877" in emails[0]


@respx.mock
def test_guerrillamail_create_and_fetch():
    respx.get("https://api.guerrillamail.com/ajax.php?f=get_email_address").mock(
        return_value=httpx.Response(200, json={"email_addr": "g@guerrillamail.com", "sid_token": "sid123"})
    )
    respx.get("https://api.guerrillamail.com/ajax.php?f=check_email&seq=0&sid_token=sid123").mock(
        return_value=httpx.Response(200, json={"list": [{"mail_id": "m1"}]})
    )
    respx.get("https://api.guerrillamail.com/ajax.php?f=fetch_email&email_id=m1&sid_token=sid123").mock(
        return_value=httpx.Response(200, json={"mail_body": "Verification: 554433"})
    )
    p = GuerrillaMailProvider()
    email, session = p.create()
    assert email == "g@guerrillamail.com"
    assert session["sid_token"] == "sid123"

    emails = p.fetch_emails(email, session)
    assert len(emails) == 1
    assert "554433" in emails[0]


@respx.mock
def test_mail_tm_create_and_fetch():
    respx.get("https://api.mail.tm/domains").mock(
        return_value=httpx.Response(200, json={"hydra:member": [{"domain": "mailtm.org"}]})
    )
    respx.post("https://api.mail.tm/accounts").mock(return_value=httpx.Response(201))
    respx.post("https://api.mail.tm/token").mock(
        return_value=httpx.Response(200, json={"token": "jwt_tok"})
    )
    respx.get("https://api.mail.tm/messages").mock(
        return_value=httpx.Response(200, json={"hydra:member": [{"id": "mid1", "intro": "Code 654321"}]})
    )
    respx.get("https://api.mail.tm/messages/mid1").mock(
        return_value=httpx.Response(200, json={"text": "Your GoLogin code is 654321"})
    )
    p = MailTmProvider()
    email, session = p.create()
    assert email.endswith("@mailtm.org")
    assert session["token"] == "jwt_tok"

    emails = p.fetch_emails(email, session)
    assert len(emails) == 1
    assert "654321" in emails[0]


@respx.mock
def test_temp_mail_manager_rotation(cfg):
    # Real-domain aliases on commandor.my.id are the only domains GoLogin still
    # accepts, so every normal rotation lands there through the forwarder.
    respx.post("https://throwawaymail.app/api/mailboxes").mock(
        return_value=httpx.Response(200, json={"address": "tw@throwawaymail.app", "mailbox_id": "m1"})
    )
    respx.get("https://api.guerrillamail.com/ajax.php?f=get_email_address").mock(
        return_value=httpx.Response(200, json={"email_addr": "g@gm.com", "sid_token": "s3"})
    )
    respx.post("https://api.internal.temp-mail.io/api/v3/email/new").mock(
        return_value=httpx.Response(200, json={"email": "io@tanpony.com", "token": "t1"})
    )
    respx.get("https://api.tempmail.lol/v2/inbox/create").mock(
        return_value=httpx.Response(200, json={"address": "lol@rooms.com", "token": "t2"})
    )

    mgr = TempMailManager({**cfg, "email": {**cfg["email"], "provider": "rotation"}})
    addresses = [mgr.create_address(f"run{i}") for i in range(4)]

    assert len(addresses) == 4
    assert all(a.endswith("@commandor.my.id") for a in addresses)
    assert len(set(addresses)) == 4

    # If the forwarder itself breaks, the next trusted provider takes over.
    def broken_create(label: str = "farm"):
        raise RuntimeError("forwarder down")

    mgr._providers["commandor_forward"].create = broken_create  # type: ignore[assignment]
    assert mgr.create_address("failover") == "tw@throwawaymail.app"

@respx.mock
def test_commandor_forward_routes_only_matching_recipient(cfg):
    """One shared inbox serves many signups; only the matching mail is returned."""
    fwd_cfg = {
        **cfg,
        "email": {
            **cfg["email"],
            "forward": {
                "domain": "commandor.my.id",
                "api_base": "https://api.mail.tm",
                "inbox": "inbox@example.com",
                "password": "secret",
            },
        },
    }
    respx.post("https://api.mail.tm/token").mock(
        return_value=httpx.Response(200, json={"token": "jwt"})
    )
    respx.get("https://api.mail.tm/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "hydra:member": [
                    {"id": "m1", "text": "Your GoLogin code is 123456"},
                    {"id": "m2", "text": "Your GoLogin code is 999999"},
                ]
            },
        )
    )
    respx.get("https://api.mail.tm/messages/m1/download").mock(
        return_value=httpx.Response(
            200,
            text=(
                "Delivered-To: alice@commandor.my.id\n"
                "Subject: Please confirm your Gologin email\n\n"
                "Your GoLogin code is 123456\n"
            ),
        )
    )
    respx.get("https://api.mail.tm/messages/m2/download").mock(
        return_value=httpx.Response(
            200,
            text=(
                "Delivered-To: bob@commandor.my.id\n"
                "Subject: Please confirm your Gologin email\n\n"
                "Your GoLogin code is 999999\n"
            ),
        )
    )

    provider = CommandorForwardProvider(fwd_cfg)
    bodies = provider.fetch_emails("alice@commandor.my.id", {})
    assert bodies == ["Your GoLogin code is 123456"]

def _forward_cfg(cfg: dict) -> dict:
    return {
        **cfg,
        "email": {
            **cfg["email"],
            "forward": {
                "domain": "commandor.my.id",
                "api_base": "https://api.mail.tm",
                "inbox": "inbox@example.com",
                "password": "secret",
            },
        },
    }


def test_forward_aliases_are_unique(cfg):
    """Random suffixes prevent duplicate registrations under concurrency."""
    provider = CommandorForwardProvider(_forward_cfg(cfg))
    addresses = [provider.create()[0] for _ in range(3000)]
    assert len(set(addresses)) == len(addresses)
    assert all(a.endswith("@commandor.my.id") for a in addresses)


def test_duplicate_address_does_not_block_owned_domain(cfg):
    """A re-registered address is an address collision, not a domain block."""
    cfg = _forward_cfg(cfg)
    accounts = pathlib.Path(cfg["paths"]["accounts_file"])
    accounts.write_text(
        json.dumps([{"email": "dup@commandor.my.id", "status": "ok"}]),
        encoding="utf-8",
    )
    manager = TempMailManager(cfg)

    manager.mark_domain_rejected("dup@commandor.my.id")

    assert not manager._domain_blocked("fresh@commandor.my.id")
    assert not manager._is_cooling("commandor_forward")
    assert (
        not manager._rejected_file.exists()
        or "commandor.my.id" not in manager._rejected_file.read_text(encoding="utf-8")
    )


def test_repeated_owned_rejections_pause_provider_without_blacklisting(cfg):
    """Three genuinely fresh refusals pause the forwarder but keep the domain."""
    manager = TempMailManager(_forward_cfg(cfg))
    for local in ("a", "b", "c"):
        manager.mark_domain_rejected(f"{local}@commandor.my.id")

    assert manager._is_cooling("commandor_forward")
    assert not manager._domain_blocked("fresh@commandor.my.id")
    rejected = (
        manager._rejected_file.read_text(encoding="utf-8")
        if manager._rejected_file.exists()
        else ""
    )
    assert "commandor.my.id" not in rejected

