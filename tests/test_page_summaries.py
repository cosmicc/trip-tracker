"""Check incremental page reads against the authoritative raw OwnTracks calculations."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session, sessionmaker

from trip_tracker.models import Base, OwnTracksLocation, OwnTracksMonthlySummary, Site
from trip_tracker.services import page_summaries as summaries
from trip_tracker.services import trip_processor
from trip_tracker.services.diagnostics import owntracks_movement_diagnostics
from trip_tracker.services.mileage import distance_meters, nearest_site
from trip_tracker.services.owntracks_rollups import (
    owntracks_monthly_event_count,
    owntracks_monthly_total_miles,
    owntracks_total_miles_for_datetime_range,
)
from trip_tracker.services.timezone import local_day_bounds
from trip_tracker.web import routes

DAY = date(2026, 3, 8)  # Spring daylight-saving change in Detroit.


@pytest.fixture
def db():
    """Use a fresh database and the same non-expiring sessions as the processor."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def point(when: datetime, longitude: str) -> OwnTracksLocation:
    """Build a synthetic unlabelled GPS fix."""
    return OwnTracksLocation(
        captured_at=when,
        latitude=Decimal("42"),
        longitude=Decimal(longitude),
        raw_payload={"_type": "location"},
    )


def check_totals(db: Session, day: date = DAY):
    """Cross-check the selected day, retained month total, count and state."""
    result = summaries.page_summary(db, day.year, day.month, include_state=True)
    assert result.daily_miles.get(day, 0) == owntracks_total_miles_for_datetime_range(
        db, *local_day_bounds(day)
    )
    assert result.total_miles == owntracks_monthly_total_miles(db, year=day.year, month=day.month)
    assert result.event_count == owntracks_monthly_event_count(db, year=day.year, month=day.month)
    assert result.state == owntracks_movement_diagnostics(db).current_state
    return result


def test_late_and_equal_time_fixes_replace_only_affected_segments(db, monkeypatch):
    start, end = local_day_bounds(DAY)
    db.add_all(
        [
            point(start - timedelta(minutes=2), "-83"),
            point(start, "-83.05"),
            point(start + timedelta(hours=3), "-83.1"),
            point(end, "-83.2"),
        ]
    )
    db.commit()
    segment = Mock(wraps=summaries.owntracks_segment_miles)
    monkeypatch.setattr(summaries, "owntracks_segment_miles", segment)
    first = check_totals(db)
    assert segment.call_count == 3
    assert check_totals(db, DAY + timedelta(days=1)).total_miles == first.total_miles
    assert segment.call_count == 3

    late = point(start + timedelta(hours=1), "-84")
    db.add(late)
    db.commit()
    assert check_totals(db).total_miles > first.total_miles
    assert segment.call_count == 5
    db.add(point(late.captured_at, "-83.5"))
    db.commit()
    check_totals(db)
    assert segment.call_count == 7
    db.add(point(end + timedelta(minutes=1), "-83.3"))
    db.commit()
    check_totals(db)
    assert segment.call_count == 8


def test_previous_month_replacement_retention_and_reused_ids(db):
    day = date(2026, 1, 1)
    start, _ = local_day_bounds(day)
    db.add_all([point(start - timedelta(hours=1), "-83"), point(start, "-83.1")])
    db.commit()
    original = check_totals(db, day)
    assert original.event_count == 1 and original.total_miles > 0
    db.add(point(start - timedelta(seconds=1), "-83.1"))
    db.commit()
    assert check_totals(db, day).total_miles == 0
    db.execute(delete(OwnTracksLocation))
    db.add_all(
        [
            point(start - timedelta(hours=1), "-83"),
            point(start, "-84"),
            point(start - timedelta(seconds=1), "-83.1"),
        ]
    )
    db.commit()
    assert check_totals(db, day).total_miles > original.total_miles
    db.add(OwnTracksMonthlySummary(year=2026, month=1, total_miles=123, event_count=80))
    db.execute(delete(OwnTracksLocation))
    db.commit()
    purged = check_totals(db, day)
    assert purged.total_miles == 123 and purged.event_count == 80
    assert purged.state.state == "unknown"


def test_waypoint_edits_invalidate_state_and_allow_mileage_to_decrease(db):
    start, _ = local_day_bounds(DAY)
    site = Site(name="Depot", latitude=42, longitude=-83, radius_m=50)
    db.add_all([site, point(start, "-83"), point(start + timedelta(minutes=5), "-83.01")])
    db.commit()
    original = check_totals(db)
    assert original.total_miles > 0
    site.radius_m = 2000
    db.commit()
    changed = check_totals(db)
    assert changed.total_miles == 0 and changed.state.site_name == "Depot"
    site.name = "Office"
    db.commit()
    assert check_totals(db).state.site_name == "Office"
    site.active = False
    db.commit()
    assert check_totals(db).total_miles == original.total_miles


def test_processor_warms_both_pages_and_state_without_replaying_on_reads(db, monkeypatch):
    start, _ = local_day_bounds(DAY)
    db.add_all([point(start, "-83"), point(start + timedelta(minutes=2), "-83.2")])
    db.commit()
    monkeypatch.setattr(trip_processor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(trip_processor, "database_is_reachable", lambda: True)
    monkeypatch.setattr(trip_processor, "local_today", lambda: DAY)
    monkeypatch.setattr(
        trip_processor,
        "run_automatic_trip_processing",
        Mock(return_value=Mock(generated=0, retention=Mock(total=0), repaired_trip_count=0)),
    )
    monkeypatch.setattr(routes, "local_now", lambda: datetime(2026, 3, 8, 17, tzinfo=UTC))
    monkeypatch.setattr(routes, "_monthly_gas_context", lambda *args: (None, ""))
    replay = Mock(wraps=summaries.owntracks_movement_diagnostics)
    segment = Mock(wraps=summaries.owntracks_segment_miles)
    monkeypatch.setattr(summaries, "owntracks_movement_diagnostics", replay)
    monkeypatch.setattr(summaries, "owntracks_segment_miles", segment)
    trip_processor.AutomaticTripProcessor()._process_once()
    assert segment.call_count == replay.call_count == 1
    dashboard = routes._dashboard_template_context(db)
    trips = routes._trips_template_context(db, year=2026, month=3)
    assert dashboard["distance_summary"]["month_total"] == trips["trips_summary"]["month_total"]
    assert segment.call_count == replay.call_count == 1
    db.add(point(start + timedelta(hours=1), "-83.3"))
    db.commit()
    assert routes._dashboard_template_context(db)["location_count"] == 3
    assert segment.call_count == replay.call_count == 2


def test_busy_upload_falls_back_to_full_path_without_caching_partial_data(db, monkeypatch):
    start, _ = local_day_bounds(date(2026, 3, 1))
    db.add_all([point(start - timedelta(minutes=1), "-83"), point(start, "-83.1")])
    db.commit()
    with monkeypatch.context() as patch:
        patch.setattr(summaries, "_update_path", lambda *args: None)
        result = check_totals(db, date(2026, 3, 1))
        assert result.event_count == 1
    assert check_totals(db, date(2026, 3, 1)) == result


@pytest.mark.parametrize(
    "latitude,longitude",
    [
        ("42.00134", "-83"),
        ("42.00136", "-83"),
        ("42", "-83"),
        ("89.9999", "179.9999"),
        ("0", "179.9999"),
        ("-89.9999", "0"),
    ],
)
def test_nearest_site_matches_exhaustive_search(latitude, longitude):
    """Check both sides of the radius and difficult spherical coordinates."""
    location = point(datetime(2026, 3, 8, tzinfo=UTC), longitude)
    location.latitude = Decimal(latitude)
    sites = [
        Site(latitude=Decimal(lat), longitude=Decimal(lon), radius_m=150)
        for lat, lon in [
            ("42", "-83"),
            ("42", "-83"),
            ("42.00001", "-83.0007"),
            ("90", "-179"),
            ("0", "-179.9999"),
            ("-89.9999", "175"),
        ]
    ]
    matches = [s for s in sites if distance_meters(s, location) <= s.radius_m]
    expected = min(matches, key=lambda s: distance_meters(s, location), default=None)
    assert nearest_site(location, sites) is expected
