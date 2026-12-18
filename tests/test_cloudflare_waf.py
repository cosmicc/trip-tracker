"""Exercise the Cloudflare API boundary without contacting a live account."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from trip_tracker.config import Settings
from trip_tracker.models import CloudflareIPBlock
from trip_tracker.services import block_expiry as expiry
from trip_tracker.services import cloudflare_blocks as blocks
from trip_tracker.web.routes import _create_app_cloudflare_block

ACCOUNT = "a" * 32
LIST = "b" * 32
ITEM = "c" * 32
OPERATION = "d" * 32
ROOT = f"/client/v4/accounts/{ACCOUNT}/rules/lists"
ITEMS = f"{ROOT}/{LIST}/items"
STATUS = f"{ROOT}/bulk_operations/{OPERATION}"
REFERENCE = f"waf:{LIST}:{ITEM}"
IP = "203.0.113.10"
WAF_PATH = f"/client/v4/zones/{'e' * 32}/rulesets/phases/http_request_firewall_custom/entrypoint"
EXPRESSION = (
    '(http.host eq "trips.example.com" and ip.src in $trip_tracker_web_blocks '
    'and not (http.request.uri.path in {"/api/owntracks" "/api/owntracks/" '
    '"/api/pub" "/api/pub/"}))'
)
RULE = {"enabled": True, "action": "block", "expression": EXPRESSION}


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        database_url="sqlite://",
        cloudflare_account_id=ACCOUNT,
        cloudflare_zone_id="e" * 32,
        cloudflare_web_hostname="trips.example.com",
        cloudflare_ip_list_id=LIST,
        cloudflare_ip_blocking_enabled=True,
        cloudflare_api_token="test-token",
        cloudflare_ip_block_allowlist="192.0.2.0/24",
    )


@pytest.fixture
def api(monkeypatch):
    """Script the exact expected API sequence, including item-level writes."""
    calls = []
    replies = []

    def handle(request):
        assert request.url.host == "api.cloudflare.com"
        assert request.headers["authorization"] == "Bearer test-token"
        if request.url.path == WAF_PATH:
            assert request.method == "GET"
            if replies and replies[0][1] == WAF_PATH:
                _, _, rules = replies.pop(0)
            else:
                rules = [RULE]
            return httpx.Response(200, json={"success": True, "result": {"rules": rules}})
        method, path, result = replies.pop(0)
        assert (request.method, request.url.path) == (method, path)
        calls.append(request)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json={"success": True, "result": result})

    client = httpx.Client
    monkeypatch.setattr(
        blocks.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setattr(blocks.time, "sleep", lambda _: None)
    yield replies, calls
    assert not replies


def metadata(**overrides):
    info = {
        "kind": "ip",
        "name": "trip_tracker_web_blocks",
        "id": LIST,
        "num_referencing_filters": 0,
    }
    return "GET", ROOT, [info | overrides]


def entry(**overrides):
    return {"ip": IP, "id": ITEM, "comment": "Trip Tracker browser block"} | overrides


@pytest.mark.parametrize("address", [IP, "2001:db8::1"])
def test_single_address_add_and_remove(api, settings, address):
    replies, calls = api
    found = ("GET", ITEMS, [entry(ip=address)])
    empty = ("GET", ITEMS, [])
    done = ("GET", STATUS, {"status": "completed"})
    replies.extend(
        [
            metadata(),
            empty,
            ("POST", ITEMS, {"operation_id": OPERATION}),
            ("GET", STATUS, {"status": "pending"}),
            done,
            found,
            metadata(),
            found,
            ("DELETE", ITEMS, {"operation_id": OPERATION}),
            done,
            empty,
        ]
    )
    item = blocks.create_cloudflare_ip_block(address, settings=settings)
    assert item.rule_id == REFERENCE
    assert item.ip_address == address
    assert calls[1].url.params["search"] == address
    assert json.loads(calls[2].content) == [
        {"ip": address, "comment": "Trip Tracker browser block"}
    ]
    blocks.delete_cloudflare_ip_block(item.rule_id, ip_address=address, settings=settings)
    assert json.loads(calls[8].content) == {"items": [{"id": ITEM}]}


def test_prefix_search_and_recovery_after_interrupted_write(api, settings):
    replies, _ = api
    replies.extend([metadata(), ("GET", ITEMS, [entry(ip=IP + "1", id="e" * 32), entry()])])
    assert blocks.create_cloudflare_ip_block(IP, settings=settings).rule_id == REFERENCE


@pytest.mark.parametrize(
    "change",
    [
        {"name": "another_list"},
        {"kind": "hostname"},
        {"id": "e" * 32},
        {"num_referencing_filters": None},
        {"num_referencing_filters": 2},
    ],
)
def test_refuse_wrong_or_shared_list(api, settings, change):
    replies, _ = api
    replies.append(metadata(**change))
    with pytest.raises(blocks.CloudflareBlockError, match="dedicated"):
        blocks.create_cloudflare_ip_block(IP, settings=settings)


@pytest.mark.parametrize("ip", ["192.0.2.1", "203.0.113.0/24", "fe80::1%eth0", "bad"])
def test_no_calls_for_protected_or_invalid_addresses(api, settings, ip):
    with pytest.raises(blocks.CloudflareBlockError):
        blocks.create_cloudflare_ip_block(ip, settings=settings)


def test_no_legacy_fallback(api, settings):
    for reference in (ITEM, "waf:" + "e" * 32 + ":" + ITEM, REFERENCE + "/.."):
        with pytest.raises(blocks.CloudflareBlockError, match="legacy"):
            blocks.delete_cloudflare_ip_block(reference, ip_address=IP, settings=settings)
    for missing in (
        "cloudflare_account_id",
        "cloudflare_ip_list_id",
        "cloudflare_api_token",
        "cloudflare_zone_id",
        "cloudflare_web_hostname",
    ):
        with pytest.raises(blocks.CloudflareBlockError, match="configured"):
            blocks.create_cloudflare_ip_block(
                IP, settings=settings.model_copy(update={missing: ""})
            )


@pytest.mark.parametrize("change", [{"comment": "foreign"}, {"id": "f" * 32}])
def test_no_delete_of_unowned_or_replaced_item(api, settings, change):
    replies, _ = api
    replies.extend([metadata(), ("GET", ITEMS, [entry(**change)])])
    with pytest.raises(blocks.CloudflareBlockError):
        blocks.delete_cloudflare_ip_block(REFERENCE, ip_address=IP, settings=settings)


def test_no_adoption_of_unowned_item(api, settings):
    replies, _ = api
    replies.extend([metadata(), ("GET", ITEMS, [entry(comment="foreign")])])
    with pytest.raises(blocks.CloudflareBlockError):
        blocks.create_cloudflare_ip_block(IP, settings=settings)


def test_auth_error_does_not_echo_remote_message(api, settings):
    replies, _ = api
    error = {"success": False, "errors": [{"code": 10000, "message": "sensitive value"}]}
    replies.append(("GET", ROOT, httpx.Response(403, json=error)))
    with pytest.raises(blocks.CloudflareBlockError) as exc:
        blocks.create_cloudflare_ip_block(IP, settings=settings)
    message = str(exc.value)
    assert "sensitive value" not in message
    assert "CLOUDFLARE_API_TOKEN" in message
    assert "Account Filter Lists Edit" in message
    assert "CLOUDFLARED_TUNNEL_TOKEN" in message


@pytest.mark.parametrize("state", ["failed", "running"])
def test_unsuccessful_bulk_operation_never_reports_success(api, settings, state):
    replies, _ = api
    replies.extend([metadata(), ("GET", ITEMS, []), ("POST", ITEMS, {"operation_id": OPERATION})])
    replies.extend([("GET", STATUS, {"status": state})] * (10 if state == "running" else 1))
    with pytest.raises(blocks.CloudflareBlockError):
        blocks.create_cloudflare_ip_block(IP, settings=settings)


def test_waf_rule_matches_only_app_host_and_excludes_every_public_ingestion_alias():
    """Bind the documented Cloudflare expression to the exact nginx upload routes."""
    nginx = Path("deploy/nginx/default.conf").read_text()
    paths = re.findall(r"location = (/api/[^ ]+) \{\s+limit_except POST", nginx)
    assert set(paths) == {"/api/owntracks", "/api/owntracks/", "/api/pub", "/api/pub/"}
    expression = (
        '(http.host eq "trips.example.com" and ip.src in $trip_tracker_web_blocks '
        "and not (http.request.uri.path in {" + " ".join(f'"{p}"' for p in paths) + "}))"
    )
    assert expression == EXPRESSION
    assert f"\n{expression}\n" in Path("INSTALL.md").read_text()


def test_missing_list_item_after_delete_can_be_reconciled(api, settings):
    replies, _ = api
    replies.extend([metadata(), ("GET", ITEMS, [])])
    blocks.delete_cloudflare_ip_block(REFERENCE, ip_address=IP, settings=settings)


@pytest.mark.parametrize("status", [429, 500])
def test_rejected_write_does_not_replace_list_or_fall_back(api, settings, status):
    replies, _ = api
    replies.extend(
        [
            metadata(),
            ("GET", ITEMS, []),
            ("POST", ITEMS, httpx.Response(status, json={"success": False})),
        ]
    )
    with pytest.raises(blocks.CloudflareBlockError):
        blocks.create_cloudflare_ip_block(IP, settings=settings)


def test_cursor_pagination_never_adopts_a_prefix_match(api, settings):
    replies, calls = api
    page = httpx.Response(
        200,
        json={
            "success": True,
            "result": [entry(ip=IP + "1", id="e" * 32)],
            "result_info": {"cursors": {"after": "another-page"}},
        },
    )
    replies.extend([metadata(), ("GET", ITEMS, page), ("GET", ITEMS, [entry()])])
    assert blocks.create_cloudflare_ip_block(IP, settings=settings).rule_id == REFERENCE
    assert calls[-1].url.params["cursor"] == "another-page"


@pytest.mark.parametrize(
    "rules",
    [
        [],
        [RULE | {"enabled": False}],
        [RULE | {"action": "skip"}],
        [RULE | {"expression": EXPRESSION.replace("trips.example", "other.example")}],
        [RULE | {"expression": EXPRESSION.replace('"/api/pub/"', "")}],
        [RULE | {"expression": EXPRESSION.replace("not (", "(")}],
        [RULE, RULE | {"expression": "ip.src in $trip_tracker_web_blocks"}],
    ],
)
def test_rule_drift_stops_additions_before_any_write(api, settings, rules):
    replies, _ = api
    replies.extend([metadata(), ("GET", WAF_PATH, rules)])
    with pytest.raises(blocks.CloudflareBlockError, match="WAF rule"):
        blocks.create_cloudflare_ip_block(IP, settings=settings)


@pytest.fixture
def sessions(tmp_path):
    """Use a fresh database that survives reopening the worker connection."""
    engine = create_engine(f"sqlite:///{tmp_path / 'browser.db'}")
    CloudflareIPBlock.__table__.create(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


CREATED = datetime(2026, 11, 1, 4, 30, tzinfo=UTC)


def saved_block(address=IP, reference=REFERENCE, source="automatic"):
    return CloudflareIPBlock(
        ip_address=address, cloudflare_rule_id=reference, source=source, created_at=CREATED
    )


@pytest.mark.parametrize("hours", [1, 24, 72])
def test_expire_only_due_automatic_browser_blocks(api, settings, sessions, hours):
    """Use elapsed UTC hours across a DST change and remove only the matching item."""
    assert settings.cloudflare_auto_block_hours == 24
    settings.cloudflare_auto_block_hours = hours
    deadline = CREATED + timedelta(hours=hours)
    with sessions.begin() as db:
        db.add_all(
            [
                saved_block(),
                saved_block("203.0.113.11", f"waf:{LIST}:{'1' * 32}", "manual"),
                saved_block("203.0.113.12", "legacy"),
                saved_block("203.0.113.13", f"waf:{'2' * 32}:{ITEM}"),
                saved_block("203.0.113.14", f"waf:{LIST}:{'3' * 32}", "unknown"),
            ]
        )
    with sessions() as db:
        assert expiry.automatic_block_deadline(db.get(CloudflareIPBlock, 1), settings) == deadline
    replies, calls = api
    assert expiry.expire_next_block(sessions, settings, 0, deadline - timedelta(seconds=1)) is None
    assert not calls
    replies.extend(
        [
            metadata(),
            ("GET", ITEMS, [entry()]),
            ("DELETE", ITEMS, {"operation_id": OPERATION}),
            ("GET", STATUS, {"status": "completed"}),
            ("GET", ITEMS, []),
        ]
    )
    assert expiry.expire_next_block(sessions, settings, 0, deadline) == 1
    assert json.loads(calls[2].content) == {"items": [{"id": ITEM}]}
    assert expiry.expire_next_block(sessions, settings, 0, deadline + timedelta(days=365)) is None
    with sessions() as db:
        assert set(db.scalars(select(CloudflareIPBlock.id))) == {2, 3, 4, 5}


@pytest.mark.parametrize("problem", ["foreign", "replaced", "denied", "still_present"])
def test_failed_expiry_retains_row_and_retries(api, settings, sessions, problem):
    replies, calls = api
    with sessions.begin() as db:
        db.add(saved_block())
    due = CREATED + timedelta(days=2)
    if problem == "denied":
        replies.append(("GET", ROOT, httpx.Response(403, json={"success": False})))
    elif problem == "still_present":
        replies.extend(
            [
                metadata(),
                ("GET", ITEMS, [entry()]),
                ("DELETE", ITEMS, {"operation_id": OPERATION}),
                ("GET", STATUS, {"status": "completed"}),
                ("GET", ITEMS, [entry()]),
            ]
        )
    else:
        changed = entry(comment="foreign") if problem == "foreign" else entry(id="1" * 32)
        replies.extend([metadata(), ("GET", ITEMS, [changed])])
    assert expiry.expire_next_block(sessions, settings, 0, due) == 1
    assert expiry.expire_next_block(sessions, settings, 1, due) is None
    with sessions() as db:
        assert db.get(CloudflareIPBlock, 1) is not None
    if problem != "still_present":
        assert all(request.method == "GET" for request in calls)
    # A subsequent confirmed absence reconciles an interrupted operation.
    replies.extend([metadata(), ("GET", ITEMS, [])])
    assert expiry.expire_next_block(sessions, settings, 0, due) == 1
    with sessions() as db:
        assert db.get(CloudflareIPBlock, 1) is None


def test_manual_decision_survives_automatic_requests(api, settings, sessions):
    replies, _ = api
    with sessions.begin() as db:
        db.add(saved_block())
    for source in ("manual", "automatic"):
        replies.extend([metadata(), ("GET", ITEMS, [entry()])])
        with sessions() as db:
            block = _create_app_cloudflare_block(
                db, IP, source=source, reason=f"{source} reason", settings=settings
            )
            assert block.source == "manual"
            assert block.reason == "manual reason"
            assert expiry.automatic_block_deadline(block, settings) is None
    assert expiry.expire_next_block(sessions, settings, 0, CREATED + timedelta(days=365)) is None


def test_duplicate_does_not_extend_lifetime_but_new_item_restarts_it(api, settings, sessions):
    replies, _ = api
    with sessions.begin() as db:
        db.add(saved_block())
    for item_id in (ITEM, "f" * 32):
        replies.extend([metadata(), ("GET", ITEMS, [entry(id=item_id)])])
        with sessions() as db:
            block = _create_app_cloudflare_block(
                db, IP, source="automatic", reason="test", settings=settings
            )
            deadline = expiry.automatic_block_deadline(block, settings)
            if item_id == ITEM:
                assert deadline == CREATED + timedelta(days=1)
            else:
                assert deadline > datetime.now(UTC) + timedelta(hours=23)


def test_scheduler_recovers_and_catches_up_on_startup(monkeypatch, settings, sessions):
    settings.database_url = str(sessions.kw["bind"].url)
    with sessions.begin() as db:
        db.add(saved_block())
    monkeypatch.setattr(expiry, "utc_now", lambda: CREATED + timedelta(days=3))
    attempts = []

    def remove(rule_id, **kwargs):
        attempts.append(rule_id)
        if len(attempts) == 1:
            raise blocks.CloudflareBlockError("busy")

    async def tick(seconds):
        assert seconds == 60
        if len(attempts) >= 2:
            raise asyncio.CancelledError
        assert attempts

    monkeypatch.setattr(expiry, "delete_cloudflare_ip_block", remove)
    monkeypatch.setattr(expiry.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(expiry.block_expiry_scheduler(settings))
    assert attempts == [REFERENCE, REFERENCE]
    with sessions() as db:
        assert db.get(CloudflareIPBlock, 1) is None


def test_invalid_expiry_setting_preserves_ingestion(monkeypatch):
    for value in ("0", "-1", "invalid", "8761"):
        monkeypatch.setenv("CLOUDFLARE_AUTO_BLOCK_HOURS", value)
        assert Settings(_env_file=None).cloudflare_auto_block_hours == 24
    monkeypatch.setenv("CLOUDFLARE_AUTO_BLOCK_HOURS", "48")
    assert Settings(_env_file=None).cloudflare_auto_block_hours == 48


def test_disabled_cleanup_never_opens_a_connection(monkeypatch, settings):
    def unexpected_connection(*args):
        pytest.fail("Disabled browser blocking must not start an expiry worker")

    monkeypatch.setattr(expiry, "create_configured_engine", unexpected_connection)
    settings.cloudflare_ip_blocking_enabled = False
    asyncio.run(expiry.block_expiry_scheduler(settings))
    settings.cloudflare_ip_blocking_enabled = True
    settings.cloudflare_api_token = ""
    asyncio.run(expiry.block_expiry_scheduler(settings))
