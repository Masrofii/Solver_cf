"""GoLogin EMAIL_REJECTED learning: blocked domains are never reused."""
from __future__ import annotations

import pathlib

from gologin_farm.temp_mail import TempMailManager


def _manager(cfg: dict) -> TempMailManager:
    cfg = dict(cfg)
    cfg["email"] = dict(cfg.get("email", {}))
    cfg["email"]["provider"] = "rotation"
    return TempMailManager(cfg)


def test_rejected_domain_is_skipped_and_persisted(cfg: dict, tmp_path: pathlib.Path) -> None:
    manager = _manager(cfg)
    manager.mark_domain_rejected("first@blocked.example")

    store = tmp_path / "rejected_email_domains.txt"
    assert store.exists()
    assert "blocked.example" in store.read_text(encoding="utf-8")

    # A fresh manager (new process) still knows the domain is burnt.
    reloaded = _manager(cfg)
    assert reloaded._domain_blocked("other@blocked.example")

    # The trusted providers keep returning the blocked domain; the manager must
    # move on to a fallback instead of handing out a doomed address.
    def blocked_create(label: str = "farm"):
        return "again@blocked.example", {}

    def good_create(label: str = "farm"):
        return "fresh@accepted.example", {}

    reloaded._rotation_idx = 0
    for name in ("commandor_forward", "throwawaymail"):
        reloaded._providers[name].create = blocked_create  # type: ignore[assignment]
    reloaded._providers["guerrillamail"].create = good_create  # type: ignore[assignment]

    address = reloaded.create_address("test")
    assert address == "fresh@accepted.example"


def test_rejected_domain_is_shared_between_processes(cfg: dict) -> None:
    """Master and workers each hold a manager; a rejection in one is seen by all."""
    worker_a = _manager(cfg)
    worker_b = _manager(cfg)

    assert not worker_a._domain_blocked("probe@newly-blocked.example")
    worker_b.mark_domain_rejected("probe@newly-blocked.example")
    assert worker_a._domain_blocked("other@newly-blocked.example")


def test_all_blocked_providers_fail_cleanly(cfg: dict) -> None:
    manager = _manager(cfg)
    manager.mark_domain_rejected("a@blocked.example")

    def blocked_create(label: str = "farm"):
        return "again@blocked.example", {}

    for name in manager._fast_rotation:
        manager._providers[name].create = blocked_create  # type: ignore[assignment]

    try:
        manager.create_address("test")
    except RuntimeError as exc:
        assert "All email providers failed" in str(exc)
    else:  # pragma: no cover - defensive
        raise AssertionError("blocked domains must not be handed out")
