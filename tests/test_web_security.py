"""Regression tests for browser authentication boundaries, independent of PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from hashlib import sha256

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.types import Receive, Scope, Send

from trip_tracker.config import Settings
from trip_tracker.web.security import BrowserSecurityMiddleware, valid_next_path

_FORM = "application/x-www-form-urlencoded"
_JSON = "application/json"
_ORIGIN = "https://tracker.example"


async def _receiver(scope: Scope, receive: Receive, send: Send) -> None:
    """Report only a digest and the nonce, allowing exact request replay checks."""

    request = Request(scope, receive)
    response = HTMLResponse(
        sha256(await request.body()).hexdigest(),
        headers={"X-Test-Nonce": getattr(request.state, "csp_nonce", "absent")},
    )
    await response(scope, receive, send)


def _request(
    path: str,
    *,
    method: str = "POST",
    production: bool = False,
    headers: dict[str, str] | None = None,
    content: bytes | AsyncIterator[bytes] = b"",
    root_path: str = "",
) -> httpx.Response:
    """Use only the in-process ASGI transport, with the HTTP hop behind the proxy."""

    settings = Settings.model_construct(app_env="production" if production else "local")
    app = BrowserSecurityMiddleware(_receiver, settings=settings)

    async def issue_request() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, root_path=root_path)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://tracker.example"
        ) as client:
            return await client.request(method, path, headers=headers, content=content)

    return asyncio.run(issue_request())


@pytest.mark.parametrize(
    "page",
    [
        "/",
        "/waypoints",
        "/waypoints?page=2",
        "/sites",
        "/trips",
        "/diagnostics",
        "/trips?year=2026&month=6",
        "/trips?month=06&year=2026",
        "/trips?selected_month=2026-02",
        "/diagnostics?login_successes_page=4&login_failures_page=2&cloudflare_blocks_page=1",
    ],
)
def test_local_navigation_survives_sign_in(page: str) -> None:
    assert valid_next_path(page) == page


@pytest.mark.parametrize(
    "destination",
    [
        None,
        "",
        "https://outside.example",
        "//outside.example",
        "/\\outside.example",
        "/%5coutside.example",
        "/trips\n",
        "/login",
        "/logout",
        "/api/health",
        "/diagnostics/backup",
        "/trips?year=2026&month=1&month=2",
        "/trips?selected_month=2026-13",
        "/trips?selected_month=0000-01",
        "/trips?year=2026&month=0",
        "/diagnostics?login_failures_page=-1",
        "/diagnostics?login_failures_page=1&password=private",
        "/waypoints?page=1#fragment",
    ],
)
def test_unsafe_or_invalid_return_paths_fall_back_to_dashboard(destination: str | None) -> None:
    assert valid_next_path(destination) == "/"


@pytest.mark.parametrize(
    ("path", "media_type", "limit"),
    [
        ("/login", _FORM, 16384),
        ("/login/", _FORM, 16384),
        ("/passkeys/login/options", _JSON, 65536),
        ("/passkeys/login/verify", _JSON, 65536),
        ("/diagnostics/passkeys/register/options", _JSON, 65536),
        ("/diagnostics/passkeys/register/verify", _JSON, 65536),
        ("/diagnostics/passkeys/confirm/options", _JSON, 65536),
        ("/diagnostics/passkeys/confirm/verify", _JSON, 65536),
        ("/diagnostics/passkeys/1/delete", _FORM, 65536),
        ("/diagnostics/sessions/sign-out-all", _FORM, 65536),
    ],
)
def test_authentication_stream_limits_before_parsing(
    path: str, media_type: str, limit: int
) -> None:
    """Check length announcements and streamed requests without draining large input."""

    headers = {"Content-Type": media_type}
    payload = b"{}" if media_type == _JSON else b"password="
    body = payload.ljust(limit, b" ")

    async def chunks() -> AsyncIterator[bytes]:
        yield body[:7]
        yield body[7:]

    exact = _request(path, headers=headers, content=chunks())
    assert exact.status_code == 200
    assert exact.text == sha256(body).hexdigest()

    async def excessive() -> AsyncIterator[bytes]:
        yield body
        yield b"!"
        pytest.fail("The middleware read beyond the body limit")

    assert _request(path, headers=headers, content=excessive()).status_code == 413

    async def unread() -> AsyncIterator[bytes]:
        pytest.fail("The middleware read input after rejecting Content-Length")
        yield b""

    declared = {**headers, "Content-Length": str(limit + 1)}
    response = _request(path, headers=declared, content=unread())
    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"
    assert "x-test-nonce" not in response.headers


@pytest.mark.parametrize(
    ("path", "media_type", "body", "status"),
    [
        ("/login", _JSON, b"{}", 415),
        ("/login", "multipart/form-data", b"", 415),
        ("/login", _FORM, b"password=private&password=duplicate", 400),
        ("/login", _FORM, b"password=%FF", 400),
        ("/login", _FORM, b"password=%0", 400),
        ("/passkeys/login/options", _FORM, b"field=1", 415),
        ("/passkeys/login/options", _JSON, b"[]", 400),
        ("/passkeys/login/verify", _JSON, b'{"id":"private","id":"duplicate"}', 400),
        ("/passkeys/login/verify", _JSON, b'{"id":"\\ud800"}', 400),
        ("/passkeys/login/verify", _JSON, b'{"number":NaN}', 400),
        ("/diagnostics/passkeys/register/verify", _JSON, b"{", 400),
        ("/diagnostics/passkeys/1/delete", _JSON, b"{}", 415),
        ("/diagnostics/sessions/revoke-all", "text/plain", b"", 415),
    ],
)
def test_malformed_submissions_are_not_reflected(
    path: str, media_type: str, body: bytes, status: int
) -> None:
    response = _request(path, headers={"Content-Type": media_type}, content=body)
    assert response.status_code == status
    assert response.json() == {"error": "Invalid request."}
    assert "x-test-nonce" not in response.headers


def test_unicode_form_bytes_reach_password_handler_unchanged() -> None:
    body = b"username=Andr%C3%A9&password=+%E2%98%83%2B%25"
    response = _request("/login", headers={"Content-Type": _FORM + "; charset=UTF-8"}, content=body)
    assert response.status_code == 200
    assert response.text == sha256(body).hexdigest()


@pytest.mark.parametrize(
    "path",
    [
        "/login",
        "/logout",
        "/session/activity",
        "/passkeys/login/options",
        "/passkeys/login/verify",
        "/diagnostics/passkeys/register/options",
        "/diagnostics/passkeys/1/delete",
        "/diagnostics/sessions/revoke-all",
        "/diagnostics/restore",
        "/diagnostics/automatic-backups/restore",
    ],
)
def test_production_requires_same_origin_before_parsing(path: str) -> None:
    assert _request(path, production=True).status_code == 403
    for headers in (
        {"Origin": "null"},
        {"Origin": "http://tracker.example"},
        {"Origin": "https://other.example", "X-Forwarded-Host": "other.example"},
        {"Origin": _ORIGIN, "Sec-Fetch-Site": "same-site"},
    ):
        assert _request(path, headers=headers, production=True).status_code == 403


def test_local_requests_cannot_override_supplied_browser_metadata() -> None:
    response = _request("/logout", headers={"Origin": "https://other.example"})
    assert response.status_code == 403
    assert _request("/logout", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert _request("/logout", headers={"Origin": "http://tracker.example"}).status_code == 200
    assert _request("/session/activity").status_code == 200


def test_production_origin_honors_https_boundary_and_nondefault_port() -> None:
    headers = {
        "Origin": _ORIGIN + ":8443",
        "Host": "tracker.example:8443",
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": _FORM,
    }
    assert _request("/login", headers=headers, production=True).status_code == 200
    headers["Origin"] = _ORIGIN
    assert _request("/login", headers=headers, production=True).status_code == 403


def test_mounted_login_keeps_the_same_protections() -> None:
    response = _request("/app/login", production=True, root_path="/app")
    assert response.status_code == 403


@pytest.mark.parametrize("path", ["/diagnostics/restore", "/diagnostics/automatic-backups/restore"])
def test_restores_keep_their_existing_upload_policy(path: str) -> None:
    body = b"x" * 70000
    response = _request(
        path,
        production=True,
        headers={"Origin": _ORIGIN, "Content-Type": "multipart/form-data"},
        content=body,
    )
    assert response.status_code == 200
    assert response.text == sha256(body).hexdigest()


@pytest.mark.parametrize("path", ["/api/owntracks", "/api/owntracks/", "/api/pub", "/api/pub/"])
def test_owntracks_never_enters_browser_controls(path: str) -> None:
    body = b"x" * 70000
    response = _request(path, production=True, content=body)
    assert response.status_code == 200
    assert response.text == sha256(body).hexdigest()
    assert response.headers["x-test-nonce"] == "absent"
    assert "content-security-policy" not in response.headers
    assert "cache-control" not in response.headers


@pytest.mark.parametrize("path", ["/login", "/diagnostics"])
def test_sensitive_pages_use_fresh_nonces_and_security_headers(path: str) -> None:
    response = _request(path, method="GET", production=True)
    headers = response.headers
    nonce = headers["x-test-nonce"]
    assert len(nonce) >= 24
    assert nonce != _request(path, method="GET").headers["x-test-nonce"]
    policy = headers["content-security-policy"]
    for directive in (
        f"script-src 'nonce-{nonce}'",
        f"style-src 'nonce-{nonce}'",
        "default-src 'none'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ):
        assert directive in policy
    assert "unsafe-inline" not in policy
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "same-origin"
    assert headers["strict-transport-security"] == "max-age=31536000"


def test_other_pages_keep_their_existing_script_policy() -> None:
    response = _request("/trips", method="GET")
    policy = response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "script-src" not in policy
    assert "default-src" not in policy
    assert "strict-transport-security" not in response.headers
