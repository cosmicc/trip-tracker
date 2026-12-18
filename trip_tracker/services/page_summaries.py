"""Disposable, version-checked OwnTracks summaries for Dashboard and Work Trips.

Keep only derived segment distances, local dates and row versions between reads.
The automatic processor warms the current month. Web reads can catch up without
waiting for that processor, including after delayed uploads or a backup restore.
"""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
from threading import Lock

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from trip_tracker.config import get_settings
from trip_tracker.models import OwnTracksLocation, OwnTracksMonthlySummary, Site
from trip_tracker.services.diagnostics import CurrentOwnTracksState, owntracks_movement_diagnostics
from trip_tracker.services.mileage import DISTANCE_PRECISION, owntracks_segment_miles, site_indexes
from trip_tracker.services.owntracks_rollups import (
    month_datetime_bounds,
    owntracks_path_locations_for_datetime_range,
)
from trip_tracker.services.timezone import datetime_to_local_date, datetime_to_utc

# Include the predecessor so a segment crossing midnight belongs to its ending day.
# PostgreSQL gives replacements (including restored rows with reused IDs) new xmin
# values. Do not use a high-water ID alone: late commits can fill gaps below it.
_PATH_VERSIONS = text("""
    SELECT
        (SELECT id::text || ':' || xmin::text FROM owntracks_locations
         WHERE captured_at < :start ORDER BY captured_at DESC, id DESC LIMIT 1),
        string_agg(id::text || ':' || xmin::text, ',' ORDER BY captured_at, id)
    FROM owntracks_locations WHERE captured_at >= :start AND captured_at < :end
""")
_STATE_VERSIONS = text("""
    SELECT string_agg(version, ',' ORDER BY id DESC)
    FROM (SELECT id, id::text || ':' || xmin::text AS version
          FROM owntracks_locations ORDER BY id DESC LIMIT 500) latest
""")


@dataclass(frozen=True)
class PageSummary:
    """OwnTracks values only. Always fetch editable work trips and expenses live."""

    total_miles: Decimal
    event_count: int
    daily_miles: dict[date, Decimal]
    state: CurrentOwnTracksState | None


@dataclass(frozen=True)
class _Path:
    """Store each segment by both endpoint versions, never by position in the month."""

    versions: tuple[str | None, str]
    segments: dict[tuple[str, str], tuple[date, Decimal]]
    daily: dict[date, Decimal]
    count: int


# All cache access is serialized so concurrent cold requests share a single build.
# Nothing holds this lock during ingestion, trip generation or a database write.
_lock = Lock()
_paths: OrderedDict[tuple, _Path] = OrderedDict()
_state: tuple[tuple, CurrentOwnTracksState] | None = None


def _versions(db: Session, bounds: tuple[datetime, datetime] | None) -> tuple[str | None, str]:
    """Read ordered path versions, or the exact newest-first state replay window."""
    if db.get_bind().dialect.name == "postgresql":
        if bounds is None:
            return None, db.scalar(_STATE_VERSIONS) or ""
        previous, current = db.execute(_PATH_VERSIONS, {"start": bounds[0], "end": bounds[1]}).one()
        return previous, current or ""

    # In-memory SQLite tests have no MVCC system columns.
    location = OwnTracksLocation
    query = select(
        location.id,
        location.captured_at,
        location.latitude,
        location.longitude,
        location.raw_payload,
    )

    def token(row) -> str:
        return f"{row.id}:" + sha256(repr(tuple(row)).encode()).hexdigest()

    previous = None
    if bounds is None:
        query = query.order_by(location.id.desc()).limit(500)
    else:
        start, end = bounds
        row = db.execute(
            query.where(location.captured_at < start)
            .order_by(location.captured_at.desc(), location.id.desc())
            .limit(1)
        ).first()
        previous = token(row) if row else None
        query = query.where(location.captured_at >= start, location.captured_at < end).order_by(
            location.captured_at, location.id
        )
    return previous, ",".join(token(row) for row in db.execute(query))


def _update_path(
    db: Session,
    sites: list[Site],
    versions: tuple[str | None, str],
    old: _Path | None,
    bounds: tuple[datetime, datetime],
) -> _Path | None:
    """Subtract displaced segments and calculate only newly adjacent point pairs."""
    previous, current = versions
    points = current.split(",") if current else []
    count = len(points)
    if previous:
        points.insert(0, previous)
    edges = set(pairwise(points))
    segments = old.segments.copy() if old else {}
    daily = old.daily.copy() if old else {}
    for edge in segments.keys() - edges:
        day, miles = segments.pop(edge)
        daily[day] -= miles

    added = edges - segments.keys()
    ids = {int(token.partition(":")[0]) for edge in added for token in edge}
    locations = {}
    # Bound SQL parameters during a large rebuild. Read fresh objects even if an
    # earlier query in this session loaded the same IDs before a restore.
    pending = list(ids)
    for offset in range(0, len(pending), 2000):
        rows = db.scalars(
            select(OwnTracksLocation)
            .where(OwnTracksLocation.id.in_(pending[offset : offset + 2000]))
            .execution_options(populate_existing=True)
        )
        locations.update((row.id, row) for row in rows)
    if len(locations) != len(ids) or versions != _versions(db, bounds):
        return None  # Concurrent purge or restore. Retry with fresh versions.

    by_name, by_region = site_indexes(sites)
    for edge in added:
        first, last = (locations[int(token.partition(":")[0])] for token in edge)
        day = datetime_to_local_date(last.captured_at)
        miles = owntracks_segment_miles(first, last, sites, by_name, by_region)
        segments[edge] = day, miles
        daily[day] = daily.get(day, Decimal("0.0")) + miles
    return _Path(versions, segments, daily, count)


def _monthly_path(
    db: Session, sites: list[Site], key: tuple, bounds: tuple[datetime, datetime]
) -> _Path:
    """Recheck a rebuild before publication so a concurrent change cannot poison it."""
    old = _paths.get(key)
    for _ in range(3):
        versions = _versions(db, bounds)
        if old is not None and versions == old.versions:
            _paths.move_to_end(key)
            return old
        path = _update_path(db, sites, versions, old, bounds)
        if path is not None:
            _paths[key] = path
            _paths.move_to_end(key)
            while len(_paths) > 4:
                _paths.popitem(last=False)
            return path
    # A busy upload queue can race every attempt. Serve an uncached full
    # calculation instead of delaying ingestion or publishing a mixed snapshot.
    rows = owntracks_path_locations_for_datetime_range(db, *bounds)
    count = len(rows) - int(bool(rows) and datetime_to_utc(rows[0].captured_at) < bounds[0])
    daily: dict[date, Decimal] = {}
    by_name, by_region = site_indexes(sites)
    for first, last in pairwise(rows):
        day = datetime_to_local_date(last.captured_at)
        miles = owntracks_segment_miles(first, last, sites, by_name, by_region)
        daily[day] = daily.get(day, Decimal("0.0")) + miles
    return _Path((None, ""), {}, daily, count)


def _movement(db: Session, key: tuple, sites: list[Site]) -> CurrentOwnTracksState:
    """Cache only the Dashboard state. Diagnostics and odometer checks stay live."""
    global _state
    versions = _versions(db, None)
    state_key = (key, get_settings().owntracks_travel_distance_m, versions)
    if _state is not None and _state[0] == state_key:
        return _state[1]
    current = owntracks_movement_diagnostics(db, active_sites=sites).current_state
    if versions == _versions(db, None):
        _state = state_key, current
    return current


def page_summary(db: Session, year: int, month: int, *, include_state: bool = False) -> PageSummary:
    """Refresh the selected local month and preserve historical retention floors."""
    bounds = month_datetime_bounds(year, month)
    with _lock:
        sites = list(
            db.scalars(
                select(Site)
                .where(Site.active.is_(True))
                .order_by(Site.name)
                .execution_options(populate_existing=True)
            )
        )
        # Ignore last_visited_at, which changes without altering waypoint matching.
        matching = tuple(
            (s.id, s.name, s.owntracks_region_id, s.latitude, s.longitude, s.radius_m)
            for s in sites
        )
        key = (db.get_bind(), get_settings().local_timezone, matching)
        path = _monthly_path(db, sites, (key, year, month), bounds)
        state = _movement(db, key, sites) if include_state else None

    retained = db.execute(
        select(OwnTracksMonthlySummary.total_miles, OwnTracksMonthlySummary.event_count).where(
            OwnTracksMonthlySummary.year == year, OwnTracksMonthlySummary.month == month
        )
    ).first()
    total = sum(path.daily.values(), Decimal("0.0")).quantize(DISTANCE_PRECISION)
    return PageSummary(
        max(total, retained.total_miles) if retained else total,
        max(path.count, retained.event_count) if retained else path.count,
        path.daily.copy(),
        state,
    )
