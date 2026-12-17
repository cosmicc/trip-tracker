"""Verify the proxy exposes only ingestion to clients outside the browser policy."""

import re
from pathlib import Path

ERROR_PAGE_STATUSES = (400, 401, 403, 404, 405, 408, 413, 429, 500, 502, 503, 504)
NGINX_CONF = Path("deploy/nginx/default.conf")
NGINX_DOCKERFILE = Path("deploy/nginx/Dockerfile")
NGINX_ERROR_PAGES = Path("deploy/nginx/error-pages")
WEB_PROXY = Path("deploy/nginx/web-proxy.conf")
WEB_AUTH = Path("deploy/nginx/web-auth.conf")
PASSWORD_LOCATION = "~ ^/login/?$"
WEBAUTHN_LOCATION = (
    "~ ^/(?:passkeys/login|diagnostics/passkeys/(?:register|confirm))/(?:options|verify)/?$"
)
ACCOUNT_LOCATION = "~ ^/diagnostics/(?:passkeys|sessions)(?:/|$)"


def _location_block(config: str, location: str) -> str:
    match = re.search(
        rf"location\s+{re.escape(location)}\s+\{{(?P<body>.*?)\n    \}}",
        config,
        flags=re.DOTALL,
    )
    assert match is not None, f"missing nginx location {location}"
    return match.group("body")


def test_public_nginx_only_proxies_owntracks_api_endpoints() -> None:
    config = NGINX_CONF.read_text(encoding="utf-8")

    for location in (
        "= /api/owntracks",
        "= /api/owntracks/",
        "= /api/pub",
        "= /api/pub/",
    ):
        block = _location_block(config, location)
        assert "proxy_pass http://trip_tracker_ttapp;" in block
        assert "limit_except POST" in block
        assert "include " not in block
        assert "limit_req " not in block
        assert "client_max_body_size" not in block
        assert "proxy_set_header X-Real-IP $remote_addr;" in block
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in block
        assert "proxy_set_header X-Forwarded-Proto $trip_tracker_forwarded_proto;" in block
        assert "proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;" in block

    assert "location /api/ {\n        return 404;\n    }" in config
    assert "location = /api {\n        return 404;\n    }" in config
    assert "location = /openapi.json {\n        return 404;\n    }" in config
    assert "location ^~ /docs {\n        return 404;\n    }" in config
    assert "location ^~ /redoc {\n        return 404;\n    }" in config
    assert "upstream trip_tracker_ttapp" in config
    assert "resolver 127.0.0.11 valid=5s ipv6=off;" in config
    assert "zone trip_tracker_ttapp 64k;" in config
    assert "server ttapp:8000 resolve;" in config
    assert "server ttapp:8000;" not in config
    assert "server app:8000;" not in config


def test_nginx_serves_custom_error_pages() -> None:
    config = NGINX_CONF.read_text(encoding="utf-8")
    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")

    assert "COPY deploy/nginx/error-pages/ /usr/share/nginx/html/errors/" in dockerfile
    assert 'add_header X-Robots-Tag "noindex, nofollow" always;' in config

    for status in ERROR_PAGE_STATUSES:
        page = NGINX_ERROR_PAGES / f"{status}.html"
        html = page.read_text(encoding="utf-8")

        assert f"error_page {status} /errors/{status}.html;" in config
        assert 'href="/login"' in html
        assert "Trip Tracker" not in html
        assert ">ML<" not in html
        assert "Nginx" not in html
        assert "nginx" not in html
        assert 'id="primary-action"' in html
        assert "Back to login" in html
        assert "Back to home" in html
        assert 'document.cookie.includes("trip_tracker_session=")' in html
        assert "font-size:clamp(30px, 5.6vw, 42px)" in html
        assert "font-size:clamp(24px, 5vw, 36px)" in html
        assert "background:linear-gradient" in html
        assert "This " in html or "The " in html


def test_nginx_intercepts_proxied_browser_errors_only() -> None:
    config = NGINX_CONF.read_text(encoding="utf-8")

    for location in ("/", PASSWORD_LOCATION, ACCOUNT_LOCATION):
        assert "proxy_intercept_errors on;" in _location_block(config, location)
    assert "proxy_intercept_errors off;" in _location_block(config, WEBAUTHN_LOCATION)

    for location in (
        "= /api/owntracks",
        "= /api/owntracks/",
        "= /api/pub",
        "= /api/pub/",
    ):
        block = _location_block(config, location)
        assert "proxy_intercept_errors off;" in block
        assert "error_page 502 504 = @owntracks_unavailable;" in block

    retry = _location_block(config, "@owntracks_unavailable")
    assert "return 503 " in retry
    assert "add_header Retry-After 30 always;" in retry
    assert "add_header Cache-Control no-store always;" in retry


def test_nginx_keeps_web_routes_available_behind_web_access_rules() -> None:
    config = NGINX_CONF.read_text(encoding="utf-8")

    for location in ("= /api/health", "= /api/locations"):
        assert location not in config

    proxy = WEB_PROXY.read_text(encoding="utf-8")
    auth = WEB_AUTH.read_text(encoding="utf-8")
    assert "include /etc/nginx/includes/web-access.conf;" in config
    assert "include /etc/nginx/includes/web-proxy.conf;" in _location_block(config, "/")
    assert "include /etc/nginx/includes/web-proxy.conf;" in auth
    assert 'if ($trip_tracker_client_ip = "") { return 403; }' in proxy
    assert "if ($trip_tracker_web_allowed = 0) { return 403; }" in proxy
    assert "proxy_pass http://trip_tracker_ttapp;" in proxy
    assert "proxy_set_header Host $http_host;" in proxy
    for name in ("X-Real-IP", "X-Forwarded-For", "CF-Connecting-IP"):
        assert f"proxy_set_header {name} $trip_tracker_cf_ip;" in proxy
    assert "proxy_set_header X-Trip-Tracker-Client-IP $trip_tracker_client_ip;" in proxy
    assert "$proxy_add_x_forwarded_for" not in proxy
    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    assert f"COPY {WEB_PROXY} {WEB_AUTH} /etc/nginx/includes/" in dockerfile


def test_authentication_has_separate_body_and_request_limits() -> None:
    """Authentication caps must not constrain the full-data restore or API routes."""
    config = NGINX_CONF.read_text(encoding="utf-8")
    auth = WEB_AUTH.read_text(encoding="utf-8")
    assert "client_max_body_size 250m;" in config
    assert "limit_req_zone $trip_tracker_cf_ip zone=login_client:" in config
    assert "limit_req zone=login_client" in auth
    assert "limit_req zone=login_service" in auth
    assert "limit_req_status 429;" in auth
    for location, size in (
        (PASSWORD_LOCATION, "16k"),
        (WEBAUTHN_LOCATION, "64k"),
        (ACCOUNT_LOCATION, "64k"),
    ):
        block = _location_block(config, location)
        assert f"client_max_body_size {size};" in block
        assert "include /etc/nginx/includes/web-auth.conf;" in block
    assert "web-auth.conf" not in _location_block(config, "/")
