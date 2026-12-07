from __future__ import annotations

import httpx
import pytest
import respx

from gologin_farm.turnstile import TurnstileSolver


@respx.mock
def test_solve_success_token_field(cfg):
    respx.get("https://turnstile.commandor.my.id/solve").mock(
        return_value=httpx.Response(200, json={"success": True, "token": "abc123"})
    )
    solver = TurnstileSolver(cfg)
    token = solver.solve("https://app.gologin.com/createUser", "sitekey_xyz")
    assert token == "abc123"


@respx.mock
def test_solve_success_solution_field(cfg):
    respx.get("https://turnstile.commandor.my.id/solve").mock(
        return_value=httpx.Response(200, json={"success": True, "solution": "tok999"})
    )
    solver = TurnstileSolver(cfg)
    token = solver.solve("https://app.gologin.com/createUser", "sitekey_xyz")
    assert token == "tok999"


@respx.mock
def test_solve_failure_raises(cfg):
    respx.get("https://turnstile.commandor.my.id/solve").mock(
        return_value=httpx.Response(200, json={"success": False, "error": "timeout"})
    )
    solver = TurnstileSolver(cfg)
    with pytest.raises(RuntimeError, match="failure"):
        solver.solve("https://app.gologin.com/createUser", "sitekey_xyz")


@respx.mock
def test_solve_http_error_raises(cfg):
    respx.get("https://turnstile.commandor.my.id/solve").mock(
        return_value=httpx.Response(503)
    )
    solver = TurnstileSolver(cfg)
    with pytest.raises(RuntimeError, match="HTTP error"):
        solver.solve("https://app.gologin.com/createUser", "key")


@respx.mock
def test_health_ok(cfg):
    respx.get("https://turnstile.commandor.my.id/health").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    solver = TurnstileSolver(cfg)
    h = solver.health()
    assert h.get("ok") is True


@respx.mock
def test_health_down(cfg):
    respx.get("https://turnstile.commandor.my.id/health").mock(
        side_effect=httpx.ConnectError("refused")
    )
    solver = TurnstileSolver(cfg)
    h = solver.health()
    assert h.get("ok") is False


def _keyed_cfg(cfg: dict, key: str) -> dict:
    """Copy of the fixture config with a single, retry-free demo endpoint."""
    turnstile = {
        "solver_base": "https://solver.example.com",
        "solve_timeout": 10,
        "pass_origin": True,
        "primary_retries": 1,
        "fallback_endpoints": [],
        "solver_api_key": key,
    }
    return {**cfg, "turnstile": turnstile}


@respx.mock
def test_api_key_sent_as_header(cfg):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "secret-key"
        return httpx.Response(200, json={"success": True, "token": "tok1"})

    respx.get("https://solver.example.com/solve").mock(side_effect=handler)
    token = TurnstileSolver(_keyed_cfg(cfg, "secret-key")).solve(
        "https://captcha.gologin.com/", "sitekey"
    )
    assert token == "tok1"


@respx.mock
def test_no_api_key_header_without_secret(cfg):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "x-api-key" not in request.headers
        return httpx.Response(200, json={"success": True, "token": "tok2"})

    respx.get("https://solver.example.com/solve").mock(side_effect=handler)
    token = TurnstileSolver(_keyed_cfg(cfg, "")).solve(
        "https://captcha.gologin.com/", "sitekey"
    )
    assert token == "tok2"


@respx.mock
async def test_api_key_sent_async(cfg):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "secret-key"
        return httpx.Response(200, json={"success": True, "token": "tok3"})

    respx.get("https://solver.example.com/solve").mock(side_effect=handler)
    token = await TurnstileSolver(_keyed_cfg(cfg, "secret-key")).solve_async(
        "https://captcha.gologin.com/", "sitekey"
    )
    assert token == "tok3"

