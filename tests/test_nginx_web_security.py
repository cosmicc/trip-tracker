"""Exercise the rendered browser policy and isolated OwnTracks routes in real nginx."""

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

import pytest

NGINX = shutil.which("nginx")
pytestmark = pytest.mark.skipif(not NGINX, reason="nginx executable unavailable")
SOURCE = Path("deploy/nginx")
TRUSTED = "127.0.0.1/32"
VISITOR = "203.0.113.25"
ALLOWED = "203.0.113.0/24, 2001:db8::/32"


def _render(tmp_path: Path, trusted: str, allowed: str) -> str:
    """Run the same startup script that the Docker image invokes."""
    output = tmp_path / "web-access.conf"
    subprocess.run(
        ["sh", str(SOURCE / "10-render-web-access.sh")],
        env={
            "PATH": os.environ["PATH"],
            "WEB_ACCESS_CONF_PATH": str(output),
            "WEB_TRUSTED_PROXY_CIDRS": trusted,
            "WEB_ALLOWED_CIDRS": allowed,
        },
        check=True,
        timeout=10,
    )
    return output.read_text()


@pytest.mark.parametrize(
    ("trusted", "allowed"),
    [
        ("all", ""),
        ("0.0.0.0/0", ""),
        ("::/0", ""),
        ("127.0.0.1/24", ""),
        ("127.0.0.1,invalid", ""),
        (TRUSTED, ","),
        (TRUSTED, "203.0.113.0/33"),
        (TRUSTED, "127.0.0.1; allow all"),
    ],
)
def test_bad_web_policy_denies_browser_only(tmp_path: Path, trusted: str, allowed: str) -> None:
    """Invalid settings should not prevent the ingestion proxy from starting."""
    config = _render(tmp_path, trusted, allowed)
    assert "default deny;" in config
    assert "default 0;" in config
    assert "tunnel;" not in config


# A local upstream echoes only synthetic identity headers. It also simulates a
# database outage and a failed WebAuthn verification to check error handling.
TEST_CONF = """
daemon off;
master_process off;
pid nginx.pid;
error_log stderr;
events {}
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    include default.conf;
    server {
        listen unix:upstream.sock;
        location /api/ {
            add_header Retry-After 30 always;
            add_header Cache-Control no-store always;
            return 503 '[]';
        }
        location = /passkeys/login/verify { return 401 '{"error":"rejected"}'; }
        location / {
            set $identity "$http_x_trip_tracker_client_ip|$http_cf_connecting_ip|$http_x_real_ip";
            return 200 "$identity|$http_x_forwarded_for|$http_x_forwarded_proto|$http_host";
        }
    }
}
"""


@contextmanager
def _proxy(tmp_path: Path, trusted: str = TRUSTED, allowed: str = ALLOWED) -> Iterator[int]:
    """Start a disposable loopback-only nginx proxy with production directives."""
    _render(tmp_path, trusted, allowed)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    shutil.copytree(SOURCE / "error-pages", tmp_path / "errors")
    for path in SOURCE.glob("*.conf"):
        config = (
            path.read_text()
            .replace("listen 80;", f"listen 127.0.0.1:{port};")
            .replace("server ttapp:8000 resolve;", "server unix:upstream.sock;")
            .replace("/etc/nginx/includes/", str(tmp_path) + "/")
            .replace("/usr/share/nginx/html", str(tmp_path))
        )
        (tmp_path / path.name).write_text(config)
    (tmp_path / "nginx.conf").write_text(TEST_CONF)
    with subprocess.Popen(
        [NGINX, "-e", "stderr", "-p", f"{tmp_path}/", "-c", "nginx.conf"],
        cwd=tmp_path,
    ) as process:
        try:
            deadline = time.monotonic() + 5
            while not (tmp_path / "upstream.sock").exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("Test proxy did not start")
                time.sleep(0.01)
            yield port
        finally:
            process.terminate()
            process.wait(timeout=5)


def _request(
    port: int,
    path: str,
    visitor: str = VISITOR,
    size: int = 0,
) -> tuple[int, bytes, dict[str, str]]:
    """Send a browser or ingestion request with untrusted forwarding metadata."""
    headers = {
        "Host": "example.test:9443",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "192.0.2.4",
        "X-Real-IP": "192.0.2.4",
        "X-Trip-Tracker-Client-IP": "192.0.2.4",
    }
    if visitor:
        headers["CF-Connecting-IP"] = visitor
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, b"x" * size, headers)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


def test_tunnel_filters_visitors_and_replaces_forwarded_metadata(tmp_path: Path) -> None:
    """Trusted connector IPs and authorized visitor IPs play distinct roles."""
    with _proxy(tmp_path) as port:
        for visitor in (VISITOR, "2001:db8::15"):
            status, body, _ = _request(port, "/login", visitor)
            assert status == 200
            assert body.decode() == "|".join([visitor] * 4 + ["https", "example.test:9443"])
        for visitor in ("", "192.0.2.4", "127.0.0.1", "invalid", f"{VISITOR}, 192.0.2.4"):
            assert _request(port, "/login", visitor)[0] == 403
        assert _request(port, "/static/styles.css", "192.0.2.4")[0] == 403
        assert _request(port, "/passkeys/login/verify")[:2] == (401, b'{"error":"rejected"}')


def test_no_trust_ignores_ip_headers_and_preserves_login(tmp_path: Path) -> None:
    """A shared peer cannot become the address to block or rate limit."""
    with _proxy(tmp_path, trusted="") as port:
        for _ in range(18):
            status, body, _ = _request(port, "/login", "192.0.2.4")
            assert status == 200
            assert body == b"unverified||||http|example.test:9443"
        assert 429 in [_request(port, "/login")[0] for _ in range(60)]
        assert _request(port, "/api/owntracks")[0] == 503


def test_trusted_tunnel_requires_one_valid_ip_even_without_an_allowlist(tmp_path: Path) -> None:
    """A missing or invalid visitor address cannot become a shared login identity."""
    with _proxy(tmp_path, allowed="") as port:
        for visitor in ("", "invalid", "192.0.2.4:80", "255.255.255.255", f"{VISITOR}, {VISITOR}"):
            assert _request(port, "/login", visitor)[0] == 403
        assert _request(port, "/login", "192.0.2.4")[0] == 200


@pytest.mark.parametrize("trusted", ["192.0.2.0/24", "bad-config"])
def test_untrusted_peer_cannot_claim_visitor_but_owntracks_still_gets_outage(
    tmp_path: Path,
    trusted: str,
) -> None:
    """All four API aliases must preserve the retry contract regardless of web policy."""
    with _proxy(tmp_path, trusted=trusted) as port:
        assert _request(port, "/login")[0] == 403
        for path in ("/api/owntracks", "/api/owntracks/", "/api/pub", "/api/pub/"):
            status, body, headers = _request(port, path, visitor="", size=70_000)
            assert (status, body) == (503, b"[]")
            assert headers["Retry-After"] == "30"
            assert headers["Cache-Control"] == "no-store"


def test_login_budgets_are_limited_to_authentication(tmp_path: Path) -> None:
    """The web limits cover trailing slashes without affecting restore or ingestion."""
    with _proxy(tmp_path) as port:
        for path in ("/login", "/login/"):
            assert _request(port, path, size=16_385)[0] == 413
        for path in (
            "/passkeys/login/verify/",
            "/passkeys/login/options",
            "/diagnostics/passkeys/register/options",
            "/diagnostics/passkeys/confirm/options",
            "/diagnostics/passkeys/1/delete",
            "/diagnostics/sessions/revoke-all",
            "/logout",
            "/session/activity",
        ):
            assert _request(port, path, size=65_537)[0] == 413
        assert _request(port, "/diagnostics/restore", size=70_000)[0] == 200
        assert 429 in [_request(port, "/login")[0] for _ in range(22)]
        assert _request(port, "/logout")[0] == 200
        assert _request(port, "/login", visitor="203.0.113.26")[0] == 200
        assert _request(port, "/api/pub")[0] == 503
