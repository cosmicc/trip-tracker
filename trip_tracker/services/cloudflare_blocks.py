"""Manage exact IPs in a dedicated list used by the Trip Tracker browser WAF rule."""

import ipaddress
import logging
import re
import time
from dataclasses import dataclass

import httpx

from trip_tracker.config import Settings, get_settings

logger = logging.getLogger(__name__)

CLOUDFLARE_API_BASE_URL = "https://api.cloudflare.com/client/v4"
LIST_NAME = "trip_tracker_web_blocks"
ITEM_COMMENT = "Trip Tracker browser block"
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
TIME_BUDGET_SECONDS = 10.0
HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class CloudflareBlockError(RuntimeError):
    """Raised when a Cloudflare block or unblock operation cannot be completed."""


@dataclass(frozen=True)
class CloudflareListItem:
    """A list-scoped identifier for the existing block table and backups."""

    rule_id: str
    ip_address: str


def cloudflare_ip_blocking_configured(settings: Settings | None = None) -> bool:
    """Return whether Cloudflare blocking has all required runtime configuration."""

    active_settings = settings or get_settings()
    return bool(
        active_settings.cloudflare_ip_blocking_enabled
        and active_settings.cloudflare_api_token.strip()
        and active_settings.cloudflare_api_token.strip().isascii()
        and active_settings.cloudflare_api_token.strip().isprintable()
        and IDENTIFIER.fullmatch(active_settings.cloudflare_account_id.strip())
        and IDENTIFIER.fullmatch(active_settings.cloudflare_zone_id.strip())
        and HOSTNAME.fullmatch(active_settings.cloudflare_web_hostname.strip().lower())
        and IDENTIFIER.fullmatch(active_settings.cloudflare_ip_list_id.strip())
    )


def normalize_ip_address(value: str) -> str | None:
    """Return a canonical IPv4/IPv6 address string, or None for invalid input."""

    if "%" in str(value):
        return None
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return None


def _allowlist_entries(settings: Settings) -> tuple[str, ...]:
    """Split the configured allowlist on common env-friendly separators."""

    return tuple(
        item.strip()
        for item in re.split(r"[\s,]+", settings.cloudflare_ip_block_allowlist)
        if item.strip()
    )


def ip_is_allowlisted(ip_address: str, settings: Settings | None = None) -> bool:
    """Return whether an IP is protected from app-managed Cloudflare blocking."""

    active_settings = settings or get_settings()
    normalized_ip = normalize_ip_address(ip_address)
    if normalized_ip is None:
        return False

    ip_value = ipaddress.ip_address(normalized_ip)
    for entry in _allowlist_entries(active_settings):
        try:
            if "/" in entry:
                if ip_value in ipaddress.ip_network(entry, strict=False):
                    return True
            elif ip_value == ipaddress.ip_address(entry):
                return True
        except ValueError:
            logger.warning("Ignoring invalid Cloudflare IP block allowlist entry=%s", entry)
    return False


def _configured(settings: Settings | None) -> Settings:
    """Never fall back to a zone-wide block when list settings are missing."""
    active = settings or get_settings()
    if not cloudflare_ip_blocking_configured(active):
        raise CloudflareBlockError("Cloudflare IP blocking is not fully configured.")
    return active


class _BrowserBlockList:
    """Limit each request to one account list and its asynchronous operations."""

    def __init__(self, client: httpx.Client, settings: Settings) -> None:
        self.client = client
        self.list_id = settings.cloudflare_ip_list_id.strip()
        self.endpoint = f"/accounts/{settings.cloudflare_account_id.strip()}/rules/lists"
        self.items = f"{self.list_id}/items"
        self.deadline = time.monotonic() + TIME_BUDGET_SECONDS
        lists = self._request("GET", "").get("result")
        if not isinstance(lists, list) or not any(
            isinstance(info, dict)
            and info.get("id") == self.list_id
            and info.get("name") == LIST_NAME
            and info.get("kind") == "ip"
            # Cloudflare can report zero legacy filter references for a live custom rule.
            and info.get("num_referencing_filters") in (0, 1)
            for info in lists
        ):
            raise CloudflareBlockError(
                f"Check the dedicated {LIST_NAME} IP list and its references."
            )

    def verify_rule(self, settings: Settings) -> None:
        """Decline additions if any zone custom rule uses this list outside the exact scope."""
        host = settings.cloudflare_web_hostname.strip().lower()
        expected = (
            f'(http.host eq "{host}" and ip.src in ${LIST_NAME} '
            'and not (http.request.uri.path in {"/api/owntracks" "/api/owntracks/" '
            '"/api/pub" "/api/pub/"}))'
        )
        zone = settings.cloudflare_zone_id.strip()
        path = f"/zones/{zone}/rulesets/phases/http_request_firewall_custom/entrypoint"
        result = self._request("GET", path).get("result")
        rules = result.get("rules") if isinstance(result, dict) else None
        if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
            raise CloudflareBlockError("Could not verify the browser WAF ruleset.")
        matches = [rule for rule in rules if f"${LIST_NAME}" in str(rule.get("expression"))]
        if (
            len(matches) != 1
            or matches[0].get("action") != "block"
            or matches[0].get("enabled") is not True
            or matches[0].get("expression") != expected
        ):
            raise CloudflareBlockError(
                "Verify the dedicated browser WAF rule, hostname and OwnTracks exclusions."
            )

    def _request(self, method: str, path: str, **kwargs) -> dict:
        """Return only successful API envelopes. Never relay remote error text."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CloudflareBlockError("Cloudflare list update timed out. Verify and retry.")
        if path.startswith("/zones/"):
            url = CLOUDFLARE_API_BASE_URL + path
        else:
            url = CLOUDFLARE_API_BASE_URL + self.endpoint
            if path:
                url += f"/{path}"
        try:
            response = self.client.request(method, url, timeout=remaining, **kwargs)
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CloudflareBlockError("Could not verify the Cloudflare list response.") from exc
        if not isinstance(payload, dict):
            raise CloudflareBlockError("Invalid Cloudflare response.")
        errors = payload.get("errors")
        if response.status_code in {401, 403} or any(
            isinstance(error, dict) and str(error.get("code")) == "10000"
            for error in (errors if isinstance(errors, list) else [])
        ):
            raise CloudflareBlockError(
                "Cloudflare rejected the API credentials. Use CLOUDFLARE_API_TOKEN with "
                "Account Filter Lists Edit and Zone WAF Read. Avoid CLOUDFLARED_TUNNEL_TOKEN "
                "and Global API Keys."
            )
        if response.status_code == 429:
            raise CloudflareBlockError("Cloudflare list is busy or rate limited. Retry later.")
        if not response.is_success or payload.get("success") is not True:
            raise CloudflareBlockError("Cloudflare list request was unsuccessful.")
        return payload

    def item_id(self, address: str) -> str | None:
        """Search is a prefix match. Only accept an exact, app-owned host address."""
        params = {"search": address, "per_page": "500"}
        while True:
            page = self._request("GET", self.items, params=params)
            entries = page.get("result")
            if not isinstance(entries, list):
                raise CloudflareBlockError("Invalid Cloudflare list response.")
            for entry in entries:
                if not isinstance(entry, dict) or "ip" not in entry:
                    raise CloudflareBlockError("Invalid Cloudflare list entry.")
                if normalize_ip_address(entry["ip"]) != address:
                    continue
                item_id = entry.get("id")
                if entry.get("comment") != ITEM_COMMENT or not IDENTIFIER.fullmatch(str(item_id)):
                    raise CloudflareBlockError("Refusing to manage an unrecognized IP list entry.")
                return item_id
            info = page.get("result_info") or {}
            if not isinstance(info, dict):
                raise CloudflareBlockError("Invalid Cloudflare list pagination.")
            cursors = info.get("cursors") or {}
            if not isinstance(cursors, dict):
                raise CloudflareBlockError("Invalid Cloudflare list cursors.")
            after = cursors.get("after")
            if not after:
                return None
            if not isinstance(after, str) or after == params.get("cursor"):
                raise CloudflareBlockError("Invalid Cloudflare list cursor.")
            params["cursor"] = after

    def update(self, method: str, body: list | dict) -> None:
        """Wait for completion before changing the local block record."""
        result = self._request(method, self.items, json=body).get("result")
        operation = result.get("operation_id") if isinstance(result, dict) else None
        if not IDENTIFIER.fullmatch(str(operation)):
            raise CloudflareBlockError("Cloudflare did not identify the list operation.")
        for delay in (0, 0.2, 0.4, 0.8, 1, 1, 1, 1, 1, 1):
            time.sleep(delay)
            result = self._request("GET", f"bulk_operations/{operation}").get("result")
            status = result.get("status") if isinstance(result, dict) else None
            if status == "completed":
                return
            if status not in ("pending", "running"):
                raise CloudflareBlockError("Cloudflare list operation failed.")
        raise CloudflareBlockError("Cloudflare list update pending. Verify and retry.")


def _client(settings: Settings) -> httpx.Client:
    """Keep the token on the Cloudflare API connection."""
    return httpx.Client(
        headers={"Authorization": f"Bearer {settings.cloudflare_api_token.strip()}"},
        trust_env=False,
    )


def create_cloudflare_ip_block(
    ip_address: str, *, settings: Settings | None = None
) -> CloudflareListItem:
    """Add one IP or recover a previous successful write after an interrupted request."""
    active = _configured(settings)
    address = normalize_ip_address(ip_address)
    if address is None:
        raise CloudflareBlockError("Cannot block an invalid IP address.")
    if ip_is_allowlisted(address, active):
        raise CloudflareBlockError("IP address is on the Cloudflare block allowlist.")
    with _client(active) as client:
        blocks = _BrowserBlockList(client, active)
        blocks.verify_rule(active)
        item_id = blocks.item_id(address)
        if item_id is None:
            blocks.update("POST", [{"ip": address, "comment": ITEM_COMMENT}])
            item_id = blocks.item_id(address)
        if item_id is None:
            raise CloudflareBlockError("Could not confirm the new Cloudflare list item.")
        return CloudflareListItem(f"waf:{blocks.list_id}:{item_id}", address)


def delete_cloudflare_ip_block(
    rule_id: str, *, ip_address: str, settings: Settings | None = None
) -> None:
    """Only remove the recorded item if its list, address and ownership still match."""
    active = _configured(settings)
    address = normalize_ip_address(ip_address)
    prefix = f"waf:{active.cloudflare_ip_list_id.strip()}:"
    if (
        not address
        or not rule_id.startswith(prefix)
        or not IDENTIFIER.fullmatch(rule_id.removeprefix(prefix))
    ):
        raise CloudflareBlockError("Review the legacy or mismatched block in Cloudflare.")
    with _client(active) as client:
        blocks = _BrowserBlockList(client, active)
        item_id = blocks.item_id(address)
        if item_id is None:
            return
        if rule_id != prefix + item_id:
            raise CloudflareBlockError("Cloudflare list item changed. Review before removing.")
        blocks.update("DELETE", {"items": [{"id": item_id}]})
        if blocks.item_id(address) is not None:
            raise CloudflareBlockError("Could not confirm Cloudflare list item removal.")
