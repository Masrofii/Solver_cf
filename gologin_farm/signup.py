"""
GoLogin signup flow via patchright (stealth Playwright fork).
One async function: signup_one() -> result dict.
Never raises — all exceptions captured to result["err"].
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import random
import secrets
import string
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from loguru import logger

from gologin_farm.proxy_pool import Proxy

_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]
_VIEWPORTS = [(1366, 768), (1440, 900), (1536, 864), (1920, 1080)]
_PWD_ALPHABET = string.ascii_letters + string.digits + "-_"


def _gen_password() -> str:
    """Gl_ + 18 mixed chars, guaranteed upper/lower/digit/symbol."""
    body = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("-_"),
    ]
    body.extend(secrets.choice(_PWD_ALPHABET) for _ in range(14))
    secrets.SystemRandom().shuffle(body)
    return "Gl_" + "".join(body)


async def _rand_delay(cfg: dict, multiplier: float = 1.0) -> None:
    solver_cfg = cfg.get("solver", {})
    lo = solver_cfg.get("human_delay_min_ms", 1500) / 1000
    hi = solver_cfg.get("human_delay_max_ms", 4000) / 1000
    await asyncio.sleep(random.uniform(lo, hi) * multiplier)


def _storage_dir(cfg: dict) -> pathlib.Path:
    return pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))


async def _wait_visible(page: Any, selector: str, timeout_ms: int):
    """Return the first visible locator for a (possibly comma-joined) selector."""
    try:
        loc = page.locator(selector).first
        await loc.wait_for(state="visible", timeout=timeout_ms)
        return loc
    except Exception:
        return None


async def _type_react_input(page: Any, locator: Any, value: str) -> None:
    """Type with real key events, then force the native setter as a safety net."""
    try:
        await locator.scroll_into_view_if_needed(timeout=3_000)
    except Exception:
        pass
    try:
        await locator.click(timeout=5_000)
        await locator.fill("")
        await locator.type(value, delay=random.randint(25, 60))
    except Exception:
        await locator.fill(value)

    try:
        await locator.evaluate(
            """(el, value) => {
                const proto = el instanceof HTMLTextAreaElement
                    ? HTMLTextAreaElement.prototype
                    : HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter && el.value !== value) setter.call(el, value);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }""",
            value,
        )
    except Exception:
        pass


async def _ensure_terms_checked(page: Any, terms_sel: str) -> bool:
    """Actually check the ToS checkbox (React controlled, custom labels)."""
    try:
        locators = page.locator(terms_sel)
        count = await locators.count()
    except Exception:
        count = 0

    for i in range(count):
        cb = locators.nth(i)
        try:
            if not await cb.is_visible():
                continue
            if await cb.is_checked():
                return True

            # 1. Real click on the checkbox itself.
            try:
                await cb.click(timeout=4_000)
            except Exception:
                pass
            if await cb.is_checked():
                return True

            # 2. Click the wrapping label near its left edge (avoids ToS links).
            try:
                label = page.locator("label", has=cb).first
                if await label.count() > 0:
                    box = await label.bounding_box()
                    if box:
                        await label.click(
                            position={"x": 8, "y": max(1.0, box["height"] / 2)},
                            timeout=4_000,
                        )
            except Exception:
                pass
            if await cb.is_checked():
                return True

            # 3. Force check + JS click (React listens to click on checkboxes).
            try:
                await cb.check(force=True, timeout=3_000)
            except Exception:
                pass
            if await cb.is_checked():
                return True
            try:
                await cb.evaluate(
                    """(el) => {
                        el.click();
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }"""
                )
            except Exception:
                pass
            if await cb.is_checked():
                return True
        except Exception:
            continue

    # Custom role=checkbox fallback.
    try:
        roles = page.locator("[role='checkbox']")
        for i in range(await roles.count()):
            role = roles.nth(i)
            try:
                if not await role.is_visible():
                    continue
                if (await role.get_attribute("aria-checked")) in ("true", "mixed"):
                    return True
                await role.click(timeout=4_000)
                if (await role.get_attribute("aria-checked")) in ("true", "mixed"):
                    return True
            except Exception:
                continue
    except Exception:
        pass

    return False


async def _dump_debug(
    page: Any,
    cfg: dict,
    idx: int,
    tag: str,
    extra: dict[str, Any] | None = None,
) -> str:
    """Save screenshot + DOM snapshot so failures are diagnosable."""
    try:
        debug_dir = _storage_dir(cfg) / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        stem = f"signup_{idx}_{int(time.time())}_{tag}"
        shot = debug_dir / f"{stem}.png"
        dump = debug_dir / f"{stem}.json"

        data: dict[str, Any] = {
            "url": page.url,
            "title": "",
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            data["title"] = await page.title()
            data["dom"] = await page.evaluate(
                """() => {
                    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 400);
                    const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    return {
                        text: clean(document.body.innerText).slice(0, 1500),
                        inputs: Array.from(document.querySelectorAll('input')).map((e) => ({
                            type: e.type, name: e.name, placeholder: e.placeholder,
                            checked: e.checked, disabled: e.disabled, visible: vis(e),
                            value_len: (e.value || '').length,
                        })),
                        buttons: Array.from(document.querySelectorAll('button')).map((e) => ({
                            id: e.id, type: e.type, text: clean(e.innerText),
                            disabled: e.disabled, visible: vis(e),
                        })),
                        checkboxes: Array.from(document.querySelectorAll('[type=checkbox], [role=checkbox]')).map((e) => ({
                            tag: e.tagName, checked: e.checked,
                            aria_checked: e.getAttribute('aria-checked'), visible: vis(e),
                        })),
                        frames: Array.from(document.querySelectorAll('iframe')).map((e) => e.src),
                        errors: Array.from(document.querySelectorAll('.error, [class*=error], [role=alert], [class*=alert]'))
                            .map((e) => clean(e.innerText)).filter(Boolean).slice(0, 10),
                    };
                }"""
            )
        except Exception as exc:
            data["dom_error"] = str(exc)[:200]
        data.update(extra or {})

        dump.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            await page.screenshot(path=str(shot), full_page=False, timeout=10_000)
        except Exception:
            pass
        return str(dump)
    except Exception as exc:
        logger.debug(f"Debug dump failed for idx={idx}: {exc}")
        return ""


async def _signed_in(page: Any, success_contains: str) -> bool:
    cur = page.url
    if (
        "sign_up" not in cur
        and "createUser" not in cur
        and (success_contains in cur or "quiz" in cur or "new-profile" in cur or "quick-check" in cur)
    ):
        return True
    try:
        token = await page.evaluate(
            "() => localStorage.getItem('@gologin:access_token')"
        )
        if token:
            return True
    except Exception:
        pass
    return False


async def _click_submit(page: Any, submit_sel: str) -> dict[str, Any]:
    """Click the real submit button, fall back to submitting the form."""
    info: dict[str, Any] = {}
    btn = page.locator(submit_sel).first
    try:
        if await btn.count() > 0:
            info["text"] = (await btn.inner_text())[:80].strip()
            info["visible"] = await btn.is_visible()
            info["disabled"] = await btn.is_disabled()
            if info["visible"] and not info["disabled"]:
                await btn.click(timeout=8_000)
                info["method"] = "click"
                return info
    except Exception as exc:
        info["click_error"] = str(exc)[:160]

    try:
        submitted = await page.evaluate(
            """() => {
                const f = document.querySelector('form');
                if (!f) return false;
                if (typeof f.requestSubmit === 'function') {
                    f.requestSubmit();
                } else {
                    f.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                }
                return true;
            }"""
        )
        info["method"] = "requestSubmit" if submitted else "none"
    except Exception as exc:
        info["fallback_error"] = str(exc)[:160]
        info["method"] = "none"
    return info


async def _inject_token(page: Any, token: str, ts_sel: str) -> None:
    """Deliver one Turnstile token to the page's React state and hidden input."""
    payload = (
        """(payload) => {
            const [token, tsSel] = payload;
            window.postMessage(
                { type: 'captcha-result', message: { captchaToken: token } },
                '*'
            );
            document.querySelectorAll(tsSel).forEach((el) => {
                el.value = token;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            });
            document.querySelectorAll('textarea[name="cf-turnstile-response"]')
                .forEach((el) => { el.value = token; });
        }"""
    )
    try:
        await page.evaluate(payload, [token, ts_sel])
    except Exception as exc:
        logger.debug(f"Parent token inject failed: {exc}")

    for frame in page.frames:
        if "captcha.gologin.com" not in frame.url:
            continue
        try:
            await frame.evaluate(
                """(token) => {
                    const el = document.querySelector('[name="cf-turnstile-response"]');
                    if (el) {
                        el.value = token;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    window.parent.postMessage(
                        { type: 'captcha-result', message: { captchaToken: token } },
                        '*'
                    );
                }""",
                token,
            )
        except Exception as exc:
            logger.debug(f"Captcha frame inject failed: {exc}")

    await asyncio.sleep(0.35)


def _email_rejected(
    register_status: dict[str, Any], page_text: str = ""
) -> bool:
    """GoLogin rejects disposable domains with 403 EMAIL_REJECTED.

    That is not a proxy problem: the exit is fine, the address is burnt. The
    caller rotates the email instead of banning the proxy.
    """
    body = str(register_status.get("body") or "")
    if "EMAIL_REJECTED" in body or "register this email" in body.lower():
        return True
    text = (page_text or "").lower()
    return "register this email" in text or "email_rejected" in text


def _register_retryable(register_status: dict[str, Any]) -> bool:
    """True when the register POST died in the tunnel, not at GoLogin.

    A rotating/flaky exit routinely kills one CONNECT while the page itself
    loaded fine (console shows ERR_TUNNEL_CONNECTION_FAILED / ERR_FAILED).
    There is no HTTP status in that case, so the account state is unknown and
    the request must be retried instead of aborting the whole signup.
    """
    if register_status.get("status") or register_status.get("cdp_status"):
        return False
    return bool(register_status.get("failure"))


def _successful_event(
    register_status: dict[str, Any]
) -> dict[str, Any] | None:
    """First 200/201 seen for POST /user, even if a later duplicate failed."""
    for event in register_status.get("events") or []:
        try:
            if int(str(event.get("status"))) in (200, 201):
                return event
        except (TypeError, ValueError):
            continue
    return None


def _register_succeeded(register_status: dict[str, Any]) -> bool:
    """True when GoLogin accepted the account (HTTP 200/201 on POST /user)."""
    for key in ("status", "cdp_status"):
        value = register_status.get(key)
        try:
            if int(str(value)) in (200, 201):
                return True
        except (TypeError, ValueError):
            continue
    return _successful_event(register_status) is not None


def _session_from_register(register_status: dict[str, Any]) -> dict[str, str]:
    """Pull the session tokens out of the register response body."""
    def _body_dict(raw: Any) -> dict[str, Any] | None:
        try:
            value = json.loads(str(raw or ""))
        except Exception:
            return None
        return value if isinstance(value, dict) else None

    session = {
        "access_token": str(register_status.get("access_token") or ""),
        "refresh_token": str(register_status.get("refresh_token") or ""),
        "token": str(register_status.get("token") or ""),
        "user_id": str(register_status.get("user_id") or ""),
    }
    if session["access_token"] and session["refresh_token"]:
        return session

    data = _body_dict(register_status.get("body"))
    winning = _successful_event(register_status)
    winner_data = _body_dict(winning.get("body")) if winning else None
    # A duplicate submit can overwrite ``body`` with the second POST's
    # "Invalid captcha code" response.  The 201 response still holds the
    # session tokens and is authoritative.
    if winner_data and any(
        winner_data.get(key)
        for key in ("access_token", "refresh_token", "token", "_id")
    ):
        data = winner_data
    if not isinstance(data, dict):
        return session
    for key in ("access_token", "refresh_token", "token"):
        if not session[key] and data.get(key):
            session[key] = str(data[key])
    if not session["user_id"] and data.get("_id"):
        session["user_id"] = str(data["_id"])
    return session


async def _restore_session(page: Any, register_status: dict[str, Any]) -> bool:
    """Adopt the 201 response's tokens into localStorage.

    GoLogin's SPA sometimes fails to read its own successful response and shows
    "Registration error. Please try again." even though the account exists.
    The account is real; restore the session so extraction can continue.
    """
    session = _session_from_register(register_status)
    # The response body is captured by an asyncio task; give it a moment.
    for _ in range(10):
        if session["access_token"] or session["token"]:
            break
        await asyncio.sleep(0.2)
        session = _session_from_register(register_status)
    access = session["access_token"] or session["token"]
    if not access:
        return False
    try:
        await page.evaluate(
            """(s) => {
                localStorage.setItem('@gologin:access_token', s.access);
                if (s.refresh) localStorage.setItem('@gologin:refresh_token', s.refresh);
                if (s.userId) localStorage.setItem('@gologin:user_id', s.userId);
            }""",
            {
                "access": access,
                "refresh": session["refresh_token"],
                "userId": session["user_id"],
            },
        )
    except Exception as exc:
        logger.debug(f"Register session restore failed: {exc}")
        return False
    try:
        stored = await page.evaluate(
            "() => localStorage.getItem('@gologin:access_token')"
        )
        return stored == access
    except Exception:
        return False


def _classify_failure(
    page_text: str,
    register_status: dict[str, Any],
    console_errors: list[str],
) -> str:
    if _email_rejected(register_status, page_text):
        return "EMAIL_REJECTED"
    cdp_status = register_status.get("cdp_status")
    if cdp_status == 429:
        return "IP_RATE_LIMITED"
    if cdp_status in (200, 201):
        # The account was accepted even if the SPA could not read the response.
        return "REGISTER_SUCCEEDED_NO_REDIRECT"
    if "not a robot" in page_text.lower():
        return "CAPTCHA_NOT_ACCEPTED"
    if register_status.get("failure"):
        return "SIGNUP_API_BLOCKED"
    if cdp_status in (401, 403):
        return "SIGNUP_API_BLOCKED"
    if any("CORS" in e or "Access to fetch" in e for e in console_errors):
        return "SIGNUP_API_BLOCKED"
    if register_status.get("status"):
        return "SIGNUP_API_REJECTED"
    return "FORM_NOT_COMMITTED"


async def signup_one(
    cfg: dict[str, Any],
    proxy: Proxy,
    email_gen: Any,
    code_fetcher: Any,
    turnstile_solver: Any,
    idx: int,
    notifier: Callable | None = None,
    browser: Any | None = None,
) -> dict[str, Any]:
    proxy_label = proxy.label() if proxy else "direct"
    result: dict[str, Any] = {
        "idx": idx,
        "email": "",
        "password": "",
        "proxy": proxy_label,
        "status": "failed",
        "err": None,
        "error_code": None,
        "extracted_proxies": [],
        "extracted_count": 0,
    }

    try:
        from patchright.async_api import async_playwright  # type: ignore[import]
    except ImportError:
        result["err"] = "patchright not installed — run: pip install patchright && patchright install chromium"
        result["error_code"] = "PATCHRIGHT_MISSING"
        if notifier:
            await notifier(result)
        return result

    go_cfg = cfg.get("gologin", {})
    signup_url: str = go_cfg.get("signup_url", "https://app.gologin.com/sign_up")
    success_contains: str = go_cfg.get("success_url_contains", "app.gologin.com")
    headless: bool = cfg.get("solver", {}).get("headless", True)
    captcha_url: str = go_cfg.get("captcha_url", "https://captcha.gologin.com/")
    sitekey: str = go_cfg.get("turnstile_sitekey", "0x4AAAAAAAQn-wN8S1gi-nJa")

    email = ""
    password = _gen_password()
    result["password"] = password
    register_status: dict[str, Any] = {}

    browser_obj = browser
    owned_browser = False
    ctx = None
    pw_instance = None
    bytes_transferred = 0
    quota_exceeded = False
    debug_path = ""
    try:
        email = await asyncio.to_thread(email_gen.create_alias, f"farm-{idx}")
        result["email"] = email

        context_kwargs: dict[str, Any] = {
            "user_agent": random.choice(_UA_POOL),
            "viewport": {
                "width": random.choice(_VIEWPORTS)[0],
                "height": random.choice(_VIEWPORTS)[1],
            },
            "locale": "en-US",
            "timezone_id": "America/New_York",
        }
        if proxy and getattr(proxy, "host", None) and getattr(proxy, "port", None) and getattr(proxy, "type", "") != "direct":
            context_kwargs["proxy"] = proxy.playwright_dict()

        if browser_obj is None:
            pw_instance = await async_playwright().start()
            browser_obj = await pw_instance.chromium.launch(
                headless=headless,
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
            owned_browser = True

        ctx = await browser_obj.new_context(**context_kwargs)
        page = await ctx.new_page()

        # High-speed optimizations: block heavy assets & telemetry trackers
        async def _block_unnecessary(route):
            req = route.request
            rtype = req.resource_type
            rurl = req.url.lower()
            if rtype in ("image", "media", "font") or any(
                t in rurl
                for t in (
                    "google-analytics",
                    "analytics.twitter",
                    "facebook.net",
                    "mc.yandex",
                    "ads.linkedin",
                    "q.quora.com",
                    "hotjar",
                    "sentry",
                )
            ):
                try:
                    await route.abort()
                except Exception:
                    pass
            else:
                try:
                    await route.continue_()
                except Exception:
                    pass

        await page.route("**/*", _block_unnecessary)

        # Track proxy bandwidth usage and stop early if 0.095 GB threshold reached
        max_bytes = int(cfg.get("proxy", {}).get("max_proxy_bytes", int(0.095 * 1024 * 1024 * 1024)))

        def _on_request(req):
            nonlocal bytes_transferred
            try:
                if req.post_data:
                    bytes_transferred += len(req.post_data.encode("utf-8", errors="ignore"))
                bytes_transferred += sum(len(k) + len(v) for k, v in req.headers.items())
            except Exception:
                pass

        async def _on_response(res):
            nonlocal bytes_transferred, quota_exceeded
            try:
                cl = res.headers.get("content-length")
                if cl and cl.isdigit():
                    bytes_transferred += int(cl)
                else:
                    b = await res.body()
                    bytes_transferred += len(b)
                bytes_transferred += sum(len(k) + len(v) for k, v in res.headers.items())
                if max_bytes > 0 and bytes_transferred >= max_bytes and not quota_exceeded:
                    quota_exceeded = True
                    logger.warning(
                        f"Proxy {proxy.label()} reached {bytes_transferred / (1024*1024):.2f} MB (>= {max_bytes / (1024*1024):.2f} MB / 0.095 GB cap). Stopping early to spare remaining 0.005 GB."
                    )
            except Exception:
                pass

        page.on("request", _on_request)
        page.on("response", _on_response)

        # Capture the real registration call and browser-side CORS/Cloudflare errors.
        console_errors: list[str] = []

        # CDP sees the raw HTTP status even when CORS hides the response from JS.
        try:
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("Network.enable")
            post_request_ids: set[str] = set()

            def _on_cdp_request(params):
                try:
                    request = params.get("request", {})
                    if (
                        request.get("method") == "POST"
                        and urlparse(request.get("url", "")).path.rstrip("/") == "/user"
                    ):
                        post_request_ids.add(params.get("requestId"))
                        register_status["post_data"] = (request.get("postData") or "")[:4000]
                except Exception:
                    pass

            def _on_cdp_response(params):
                try:
                    if params.get("requestId") not in post_request_ids:
                        return
                    resp = params.get("response", {})
                    if urlparse(resp.get("url", "")).path.rstrip("/") != "/user":
                        return
                    register_status["cdp_status"] = resp.get("status")
                    headers = resp.get("headers") or {}
                    retry_after = headers.get("retry-after") or headers.get("Retry-After")
                    if retry_after:
                        register_status["retry_after"] = retry_after
                    acao = (
                        headers.get("access-control-allow-origin")
                        or headers.get("Access-Control-Allow-Origin")
                    )
                    if acao:
                        register_status["acao"] = acao
                except Exception:
                    pass

            cdp.on("Network.requestWillBeSent", _on_cdp_request)
            cdp.on("Network.responseReceived", _on_cdp_response)
        except Exception as exc:
            logger.debug(f"[{idx}] CDP network capture unavailable: {exc}")

        def _on_response_event(res):
            if res.request.method != "POST":
                return
            try:
                path = urlparse(res.url).path.rstrip("/")
            except Exception:
                path = ""
            # Exact register endpoint only. Do not confuse it with
            # /user-stats/update-common-events or other /user* routes.
            if path != "/user":
                return

            async def _capture():
                try:
                    status = res.status
                    # Keep every /user response for diagnosis. React can submit
                    # twice (widget auto-submit + button click) and the second
                    # POST reuses a single-use token, returning "Invalid
                    # captcha code" after the account was already created.
                    event: dict[str, Any] = {"status": status, "url": res.url}
                    try:
                        raw = await res.text()
                    except Exception as exc:
                        raw = ""
                        event["body_error"] = str(exc)[:160]
                    if raw:
                        event["body"] = raw[:1200]
                        try:
                            payload = json.loads(raw)
                        except Exception:
                            payload = None
                        if isinstance(payload, dict):
                            event["error"] = payload.get("error")
                            event["message"] = payload.get("message")
                    register_status.setdefault("events", []).append(event)

                    previous = int(register_status.get("status") or 0)
                    if previous in (200, 201) and status >= 400:
                        # A 2xx already created the account; ignore the
                        # duplicate submit's captcha/token error.
                        return

                    # A real HTTP response supersedes a failed earlier attempt.
                    register_status.pop("failure", None)
                    register_status["status"] = status
                    register_status["url"] = res.url
                    body = raw
                    register_status["body"] = body[:8000]
                    # GoLogin returns the freshly-created session in the 201
                    # body. The SPA may still render "Registration error"
                    # (CORS/React state), so keep the tokens ourselves and
                    # restore the session instead of throwing the account away.
                    try:
                        data = json.loads(body)
                    except Exception:
                        data = None
                    if isinstance(data, dict):
                        for key in ("access_token", "refresh_token", "token"):
                            value = data.get(key)
                            if value:
                                register_status[key] = str(value)
                        if data.get("_id"):
                            register_status["user_id"] = str(data["_id"])
                except Exception as exc:
                    register_status["status"] = res.status
                    register_status["body_error"] = str(exc)[:160]

            asyncio.create_task(_capture())

        def _on_request_failed(req):
            if req.method != "POST":
                return
            try:
                path = urlparse(req.url).path.rstrip("/")
            except Exception:
                path = ""
            if path != "/user":
                return
            failure = req.failure
            register_status["failure"] = (
                str(failure) if failure else "request failed"
            )[:300]

        def _on_console(msg):
            if msg.type != "error":
                return
            text = msg.text
            if any(
                token in text
                for token in ("CORS", "Access to fetch", "api.gologin.com/user", "Failed to load resource")
            ):
                console_errors.append(text[:300])

        page.on("response", _on_response_event)
        page.on("requestfailed", _on_request_failed)
        page.on("console", _on_console)

        # ── Step 1: email ────────────────────────────────────────────────
        await page.goto(signup_url, wait_until="domcontentloaded", timeout=45_000)
        await _rand_delay(cfg)

        email_sel = go_cfg.get(
            "email_selector", "input[name='email'], input[type='email']"
        )
        email_input = await _wait_visible(page, email_sel, 45_000)
        if email_input is None:
            raise RuntimeError("EMAIL_STEP_MISSING: email input did not render")
        await _type_react_input(page, email_input, email)
        await _rand_delay(cfg)

        terms_sel = go_cfg.get("terms_checkbox_selector", "input[type='checkbox']")
        terms_ok = await _ensure_terms_checked(page, terms_sel)
        if not terms_ok:
            logger.warning(f"[{idx}] ToS checkbox did not verify before first submit")

        submit_sel = go_cfg.get(
            "submit_selector", "#btn-submit, button[type='submit']"
        )
        submit_info = await _click_submit(page, submit_sel)
        logger.debug(f"[{idx}] First submit: {submit_info}")
        await _rand_delay(cfg)

        # ── Step 2: password ─────────────────────────────────────────────
        pwd_sel = go_cfg.get(
            "password_selector", "input[name='password'], input[type='password']"
        )
        pwd_input = await _wait_visible(page, pwd_sel, 30_000)
        if pwd_input is None:
            page_text = ""
            try:
                page_text = await page.evaluate("() => document.body.innerText.slice(0, 400)")
            except Exception:
                pass
            debug_path = await _dump_debug(
                page, cfg, idx, "password_step_missing",
                {"first_submit": submit_info, "terms_ok": terms_ok, "page_text": page_text[:300]},
            )
            raise RuntimeError(
                f"PASSWORD_STEP_MISSING: email step did not advance (terms_ok={terms_ok}, "
                f"submit={submit_info.get('method')}) | debug={debug_path}"
            )

        await _type_react_input(page, pwd_input, password)

        confirm_sel = go_cfg.get(
            "confirm_password_selector", "input[name='confirmPassword']"
        )
        confirm_input = await _wait_visible(page, confirm_sel, 5_000)
        if confirm_input is not None:
            await _type_react_input(page, confirm_input, password)
        await _rand_delay(cfg)

        # Re-verify Terms on the password step (React may re-render the checkbox).
        terms_ok = await _ensure_terms_checked(page, terms_sel)
        if not terms_ok:
            logger.warning(f"[{idx}] ToS checkbox did not verify before final submit")

        # ── Step 3: Turnstile + submit ───────────────────────────────────
        async def _solve_token() -> str:
            token_timeout = float(
                cfg.get("turnstile", {}).get("solve_timeout", 90)
            ) + 15.0
            # Solve through the signup exit so the Turnstile token is bound to
            # the same IP GoLogin sees on the register POST.  Can be disabled
            # when the exit is a datacenter IP that Turnstile refuses to trust.
            solver_proxy = None
            if proxy is not None and bool(
                cfg.get("turnstile", {}).get("solve_via_proxy", True)
            ):
                solver_proxy = proxy.url()
            if hasattr(turnstile_solver, "solve_async"):
                return await asyncio.wait_for(
                    turnstile_solver.solve_async(
                        captcha_url, sitekey, proxy=solver_proxy
                    ),
                    timeout=token_timeout,
                )
            return await asyncio.wait_for(
                asyncio.to_thread(
                    turnstile_solver.solve, captcha_url, sitekey, proxy=solver_proxy
                ),
                timeout=token_timeout,
            )

        ts_sel = go_cfg.get(
            "turnstile_response_selector", "input[name='cf-turnstile-response']"
        )
        otp_sel = go_cfg.get(
            "otp_selector",
            "input[name='otp'], input[placeholder*='code'], input[placeholder*='OTP']",
        )

        # Wait for the captcha frame (widget lives on captcha.gologin.com).
        for _ in range(20):
            if any("captcha.gologin.com" in f.url for f in page.frames):
                break
            await asyncio.sleep(0.5)

        token = ""
        last_submit: dict[str, Any] = {}
        otp_visible = False
        signed_in = False

        for attempt in range(3):
            try:
                token = await _solve_token()
            except Exception as exc:
                raise RuntimeError(f"SOLVER_FAILED: {str(exc)[:240]}") from exc

            await _inject_token(page, token, ts_sel)
            last_submit = await _click_submit(page, submit_sel)
            logger.debug(
                f"[{idx}] Submit attempt {attempt + 1}: {last_submit} "
                f"(token_len={len(token)}, terms_ok={terms_ok})"
            )

            # Give the app a moment; posts token → React auto-submits when loading.
            await asyncio.sleep(0.8)
            await _inject_token(page, token, ts_sel)

            for tick in range(12):
                await asyncio.sleep(1)
                if await _signed_in(page, success_contains):
                    signed_in = True
                    break
                if (
                    await page.locator(otp_sel).count() > 0
                    and await page.locator(otp_sel).first.is_visible()
                ):
                    otp_visible = True
                    break
                if register_status.get("failure") or (
                    register_status.get("status") and register_status["status"] >= 400
                ):
                    break
                if tick in (4, 8) and not register_status:
                    # Form never committed — refresh token and try again.
                    break
            if signed_in or otp_visible:
                break
            if register_status.get("failure") or (
                register_status.get("status") and register_status["status"] >= 400
            ):
                # A tunnel drop is transient: re-solve, re-inject and POST
                # again instead of wasting the account on one bad CONNECT.
                if _register_retryable(register_status) and attempt < 2:
                    logger.warning(
                        f"[{idx}] Register POST failed in the tunnel "
                        f"({register_status.get('failure')}); retrying "
                        f"({attempt + 1}/3)"
                    )
                    register_status.clear()
                    await _rand_delay(cfg)
                    continue
                break

        # ── Step 4: OTP verification if requested ────────────────────────
        if not signed_in and otp_visible:
            try:
                otp = await code_fetcher.wait_for_otp(email)
                await _rand_delay(cfg)
                await page.locator(otp_sel).first.fill(otp, timeout=10_000)
                await _click_submit(page, submit_sel)
                for _ in range(20):
                    await asyncio.sleep(1)
                    if await _signed_in(page, success_contains):
                        signed_in = True
                        break
            except Exception as exc:
                raise RuntimeError(f"OTP_FAILED: {str(exc)[:240]}") from exc

        # A 201 means the account was created even if the SPA showed an error.
        # Adopt the session tokens from the response and continue extraction.
        if not signed_in and _register_succeeded(register_status):
            if await _restore_session(page, register_status):
                signed_in = True
                result["session_restored"] = True
                logger.info(
                    f"[{idx}] Register returned "
                    f"{register_status.get('status') or register_status.get('cdp_status')} "
                    f"but the SPA did not redirect — restored the session from "
                    f"the response tokens"
                )
            else:
                logger.warning(
                    f"[{idx}] Account was created (register 201) but the session "
                    f"tokens could not be restored; keeping the credentials and "
                    f"skipping proxy extraction"
                )

        if not signed_in and not _register_succeeded(register_status):
            page_text = ""
            try:
                page_text = await page.evaluate("() => document.body.innerText.slice(0, 800)")
            except Exception:
                pass
            code = _classify_failure(page_text, register_status, console_errors)
            debug_path = await _dump_debug(
                page, cfg, idx, code.lower(),
                {
                    "page_text": page_text[:500],
                    "password_len": len(password),
                    "terms_ok": terms_ok,
                    "token_len": len(token),
                    "last_submit": last_submit,
                    "register": register_status,
                    "console_errors": console_errors[-5:],
                },
            )
            hint = ""
            if code == "EMAIL_REJECTED":
                hint = (
                    " - GoLogin refuses this disposable email domain. The proxy is"
                    " fine; rotating to a different address."
                )
                try:
                    email_gen.mark_domain_rejected(email)
                except Exception as exc:
                    logger.debug(f"Could not mark rejected domain: {exc}")
            elif code == "SIGNUP_API_BLOCKED":
                hint = " — register POST was blocked (CORS/Cloudflare/IP rate limit). Rotate proxy or wait out the limit."
            elif code == "IP_RATE_LIMITED":
                hint = " — this exit IP is rate-limited by GoLogin/Cloudflare (HTTP 429). Rotate to a fresh residential proxy or wait."
            raise RuntimeError(
                f"{code}: registration did not complete on {page.url}{hint} "
                f"(password_len={len(password)}, terms_ok={terms_ok}, token_len={len(token)}, "
                f"register={register_status.get('status') or register_status.get('failure') or 'no-call'}) "
                f"| debug={debug_path}"
            )

        # Account exists but there is no usable browser session: keep the
        # credentials rather than reporting a false failure.
        account_created_only = not signed_in

        # Wait for the access token to land before extracting proxies.
        if signed_in:
            for _ in range(10):
                try:
                    has_token = await page.evaluate(
                        "() => !!localStorage.getItem('@gologin:access_token')"
                    )
                except Exception:
                    has_token = False
                if has_token:
                    break
                await asyncio.sleep(1)

        # Extract provisioned residential proxies from GoLogin
        extracted_proxies: list[dict[str, str]] = []
        try:
            proxy_data = await page.evaluate(
                """async () => {
                    const token = localStorage.getItem('@gologin:access_token');
                    if (!token) return [];
                    const headers = {
                        'Authorization': 'Bearer ' + token,
                        'Content-Type': 'application/json'
                    };
                    
                    let lastCount = 0;
                    let stableRounds = 0;
                    let lastList = [];
                    
                    // Poll up to 6 times (12 seconds) or until proxy count reaches >= 5 and stabilizes
                    for (let attempt = 0; attempt < 6; attempt++) {
                        try {
                            const res = await fetch('https://api.gologin.com/proxy/v2?page=1', { headers });
                            if (res.ok) {
                                const data = await res.json();
                                const list = data.proxies || (data.data && data.data.proxies) || [];
                                if (list.length > 0) {
                                    lastList = list;
                                    if (list.length >= 5) return list;
                                    if (list.length === lastCount) {
                                        stableRounds++;
                                        if (stableRounds >= 2) return list;
                                    } else {
                                        stableRounds = 0;
                                        lastCount = list.length;
                                    }
                                }
                            }
                        } catch (e) {}
                        await new Promise(r => setTimeout(r, 2000));
                    }
                    return lastList;
                }"""
            )
            for px in proxy_data:
                host = px.get("host")
                port = str(px.get("port", ""))
                user = px.get("username", "")
                pwd = px.get("password", "")
                conn_type = px.get("connectionType", "resident")
                ptype = "resi" if conn_type == "resident" else "dc"
                country = px.get("country", "")
                if host and port and user and pwd:
                    proxy_line = f"{user}:{pwd}@{host}:{port}"
                    extracted_proxies.append({
                        "type": ptype,
                        "host": host,
                        "port": port,
                        "user": user,
                        "password": pwd,
                        "country": country,
                        "line": proxy_line,
                        "pipe_line": f"{ptype}|{host}|{port}|{user}|{pwd}",
                        "url": f"http://{user}:{pwd}@{host}:{port}",
                    })
        except Exception as exc:
            logger.warning(f"[{idx}] Failed to extract proxies: {exc}")

        result["status"] = "ok"
        result["extracted_proxies"] = [p["line"] for p in extracted_proxies]
        result["extracted_proxies_details"] = extracted_proxies
        result["extracted_count"] = len(extracted_proxies)
        result["bytes_transferred"] = bytes_transferred
        result["mb_transferred"] = round(bytes_transferred / (1024 * 1024), 3)
        result["proxy_quota_exceeded"] = quota_exceeded
        if account_created_only:
            result["account_created"] = True
            result["session_restored"] = False
            result["note"] = (
                "account created (register 201) but the browser session could "
                "not be restored; credentials saved, no proxies extracted"
            )

        mb_str = f"{result['mb_transferred']} MB"
        p_lbl = proxy.label() if proxy else "DIRECT"
        if account_created_only:
            logger.success(
                f"[{idx}] Account CREATED — {email} | Traffic: {mb_str} | "
                f"session not restored, extracted 0 proxies via {p_lbl}"
            )
        else:
            logger.success(
                f"[{idx}] Signup OK — {email} | Traffic: {mb_str} | "
                f"Extracted {len(extracted_proxies)} proxies via {p_lbl}"
            )

    except Exception as exc:
        result["err"] = str(exc)
        result["status"] = "failed"
        result["error_code"] = str(exc).split(":", 1)[0].strip()[:48] or "UNKNOWN"
        result["bytes_transferred"] = bytes_transferred
        result["mb_transferred"] = round(bytes_transferred / (1024 * 1024), 3)
        result["proxy_quota_exceeded"] = quota_exceeded
        if register_status.get("cdp_status"):
            result["register_status"] = register_status.get("cdp_status")
        if register_status.get("retry_after"):
            result["retry_after"] = register_status["retry_after"]
        if debug_path:
            result["debug_artifact"] = debug_path
        logger.error(f"[{idx}] Signup FAILED — {email or '?'}: {exc}")
    finally:
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass
        if owned_browser and browser_obj:
            try:
                await browser_obj.close()
            except Exception:
                pass
        if pw_instance:
            try:
                await pw_instance.stop()
            except Exception:
                pass

    if notifier:
        try:
            await notifier(result)
        except Exception as exc:
            logger.warning(f"Notifier error for idx={idx}: {exc}")

    return result
