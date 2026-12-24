"""Exercise real filesystem admission and backup retention with no live storage."""

import fcntl
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from trip_tracker.config import Settings
from trip_tracker.services import backup_retention, backups


@pytest.fixture
def guard(tmp_path, monkeypatch):
    """Use a dedicated coordinator file and synthetic backup payload."""
    path = tmp_path / "guard"
    monkeypatch.setattr(backup_retention, "GUARD", path)
    monkeypatch.setattr(
        backups,
        "create_full_backup",
        lambda *args, **kwargs: backups.FullBackup("unused", b"backup", {}),
    )
    return path


def idle(guard):
    """Publish a current idle heartbeat for the fixture."""
    guard.write_text(f"idle {int(time.time())}\n")
    guard.chmod(0o644)


@pytest.mark.parametrize(
    "state",
    [
        "missing",
        "active",
        "pending",
        "malformed",
        "future",
        "stale",
        "symlink",
        "directory",
        "locked",
        "writable",
        "unreadable",
        "unsupported",
    ],
)
def test_denials_preserve_files(guard, state, monkeypatch):
    directory = guard.parent / "backups"
    directory.mkdir()
    expired = directory / "trip-tracker-auto-backup-20200101-000000Z.json.gz"
    expired.write_bytes(b"keep")
    idle(guard)
    if state in ("missing", "directory", "symlink"):
        guard.unlink()
        if state == "directory":
            guard.mkdir()
        if state == "symlink":
            target = guard.with_name("target")
            idle(target)
            guard.symlink_to(target)
    elif state in ("future", "stale"):
        offset = 300 if state == "future" else -120
        guard.write_text(f"idle {int(time.time()) + offset}\n")
    elif state == "writable":
        guard.chmod(0o666)
    elif state == "locked":
        writer = guard.open("r+")
        fcntl.flock(writer, fcntl.LOCK_EX)
    elif state in ("unreadable", "unsupported"):

        def deny(*args):
            raise PermissionError

        if state == "unsupported":
            monkeypatch.setattr(fcntl, "flock", deny)
        else:
            monkeypatch.setattr(backup_retention.os, "read", deny)
    else:
        guard.write_text(f"{state} {int(time.time())}\n")
    try:
        for hour in range(5):
            result = backups.create_automatic_backup(
                None,
                directory,
                now=datetime(2026, 6, 21, hour, tzinfo=UTC),
                retention="coordinated",
            )
            assert result.cleanup_deferred and not result.deleted_filenames
            assert result.backup_file.path.read_bytes() == b"backup"
        assert expired.read_bytes() == b"keep"
        assert backups.pending_cleanup_count(backups.list_automatic_backup_files(directory)) == 2
    finally:
        if state == "locked":
            writer.close()


@pytest.mark.parametrize("mode", ["paused", "coordinated"])
def test_resume_recomputes_retention_under_lock(guard, monkeypatch, mode):
    directory = guard.parent / "backups"
    start = datetime(2026, 6, 20, 12, tzinfo=UTC)
    for hour, reason in enumerate(["startup", "scheduled", "emergency", "scheduled", "startup"]):
        result = backups.create_automatic_backup(
            None, directory, now=start + timedelta(hours=hour), retention=mode, reason=reason
        )
        assert result.cleanup_deferred
    assert len(backups.list_automatic_backup_files(directory)) == 5
    idle(guard)
    unlink = Path.unlink
    with guard.open("r+") as writer:

        def check_lock(path, *args, **kwargs):
            if path.name.startswith("trip-tracker-auto-"):
                with pytest.raises(BlockingIOError):
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", check_lock)
        result = backups.create_automatic_backup(
            None,
            directory,
            now=start + timedelta(hours=5),
            retention="coordinated",
        )
        assert not result.cleanup_deferred
        assert len(result.deleted_filenames) == 2
        assert len(backups.list_automatic_backup_files(directory)) == 4
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_config_rejects_typo():
    with pytest.raises(ValidationError, match="automatic_backup_retention"):
        Settings(_env_file=None, automatic_backup_retention="coordinted")
