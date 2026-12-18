"""Check PostgreSQL row locking inside check_startup.py's disposable application."""

from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select

from trip_tracker.config import get_settings
from trip_tracker.database import SessionLocal
from trip_tracker.models import CloudflareIPBlock, utc_now
from trip_tracker.services.block_expiry import expire_next_block
from trip_tracker.web.routes import _cloudflare_block_for_ip


def check_expiry() -> None:
    """Skip an operator's locked row and expire only the other automatic entry."""
    settings = get_settings().model_copy(
        update={
            "cloudflare_ip_blocking_enabled": True,
            "cloudflare_account_id": "a" * 32,
            "cloudflare_ip_list_id": "b" * 32,
            "cloudflare_zone_id": "e" * 32,
            "cloudflare_api_token": "synthetic",
            "cloudflare_web_hostname": "trips.example.com",
        }
    )
    now = utc_now()
    with SessionLocal.begin() as db:
        for index in (1, 2):
            db.add(
                CloudflareIPBlock(
                    ip_address=f"192.0.2.{index}",
                    cloudflare_rule_id=f"waf:{'b' * 32}:{str(index) * 32}",
                    source="automatic",
                    created_at=now - timedelta(hours=24),
                )
            )
    with patch("trip_tracker.services.block_expiry.delete_cloudflare_ip_block") as remove:
        with SessionLocal.begin() as editor:
            protected = _cloudflare_block_for_ip(editor, "192.0.2.1")
            assert protected is not None
            assert expire_next_block(SessionLocal, settings, 0, now) is not None
            protected.source = "manual"
        assert expire_next_block(SessionLocal, settings, 0, now) is None
        remove.assert_called_once_with(
            f"waf:{'b' * 32}:{'2' * 32}", ip_address="192.0.2.2", settings=settings
        )
    with SessionLocal() as db:
        assert db.scalars(select(CloudflareIPBlock.ip_address)).all() == ["192.0.2.1"]
    print("PostgreSQL expiry skipped a locked row and preserved the manual block.")


if __name__ == "__main__":
    check_expiry()
