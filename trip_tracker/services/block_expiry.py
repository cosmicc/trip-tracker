"""Expire browser-only Cloudflare blocks outside the request and ingestion paths."""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from trip_tracker.config import Settings
from trip_tracker.database import create_configured_engine
from trip_tracker.models import CloudflareIPBlock, utc_now
from trip_tracker.services.cloudflare_blocks import (
    IDENTIFIER,
    CloudflareBlockError,
    cloudflare_ip_blocking_configured,
    delete_cloudflare_ip_block,
)
from trip_tracker.services.timezone import datetime_to_utc

logger = logging.getLogger(__name__)
POLL_SECONDS = 60
# Bound API traffic on recovery. Keep advancing past entries that need operator review.
MAX_ITEMS_PER_PASS = 10


def automatic_block_deadline(block: CloudflareIPBlock, settings: Settings) -> datetime | None:
    """Return a UTC deadline only for automatic items on the configured browser list."""
    prefix = f"waf:{settings.cloudflare_ip_list_id.strip()}:"
    if (
        block.source != "automatic"
        or not cloudflare_ip_blocking_configured(settings)
        or not block.cloudflare_rule_id.startswith(prefix)
        or not IDENTIFIER.fullmatch(block.cloudflare_rule_id.removeprefix(prefix))
    ):
        return None
    return datetime_to_utc(block.created_at) + timedelta(hours=settings.cloudflare_auto_block_hours)


def expire_next_block(
    sessions: sessionmaker[Session], settings: Settings, after_id: int, now: datetime
) -> int | None:
    """Lock one due row through confirmed removal. Return its ID even on a retryable failure."""
    if not cloudflare_ip_blocking_configured(settings):
        return None
    cutoff = datetime_to_utc(now) - timedelta(hours=settings.cloudflare_auto_block_hours)
    with sessions() as db:
        # Diagnostics takes the same row lock when promoting an automatic block to manual.
        block = db.scalar(
            select(CloudflareIPBlock)
            .where(
                CloudflareIPBlock.id > after_id,
                CloudflareIPBlock.source == "automatic",
                CloudflareIPBlock.created_at <= cutoff,
                CloudflareIPBlock.cloudflare_rule_id.startswith(
                    f"waf:{settings.cloudflare_ip_list_id.strip()}:"
                ),
            )
            .order_by(CloudflareIPBlock.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if block is None:
            return None
        block_id = block.id
        if automatic_block_deadline(block, settings) is None:
            logger.warning("Skipping invalid automatic block reference id=%s", block_id)
            return block_id
        try:
            delete_cloudflare_ip_block(
                block.cloudflare_rule_id, ip_address=block.ip_address, settings=settings
            )
        except CloudflareBlockError as exc:
            logger.warning("Automatic block removal pending id=%s error=%s", block_id, exc)
            return block_id
        # A failed commit is safe to retry. The client also confirms an already absent item.
        db.delete(block)
        db.commit()
        logger.info("Expired automatic Cloudflare browser block id=%s", block_id)
        return block_id


async def block_expiry_scheduler(settings: Settings) -> None:
    """Check immediately and periodically using a separate connection from device uploads."""
    if not cloudflare_ip_blocking_configured(settings):
        return
    engine = create_configured_engine(settings)
    sessions = sessionmaker(bind=engine)
    cursor = 0
    try:
        while True:
            try:
                now = utc_now()
                for _ in range(MAX_ITEMS_PER_PASS):
                    next_id = await asyncio.to_thread(
                        expire_next_block, sessions, settings, cursor, now
                    )
                    if next_id is None:
                        cursor = 0
                        break
                    cursor = next_id
            except Exception as exc:
                # Keep the worker alive through outages without logging database credentials.
                logger.error("Browser block expiry will retry after %s", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)
    finally:
        engine.dispose()
