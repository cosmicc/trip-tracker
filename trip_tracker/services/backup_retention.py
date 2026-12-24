"""Coordinate automatic backup deletion with a cooperating storage host."""

import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal

RetentionMode = Literal["standard", "paused", "coordinated"]
GUARD = Path("/run/trip-tracker-retention/guard")
MAX_AGE_SECONDS = 120


@contextmanager
def pruning_allowed(mode: RetentionMode) -> Iterator[bool]:
    """Hold the shared lock through enumeration and deletion, never through backup creation.

    A missing producer, unsupported lock or unreadable heartbeat must leave backups
    intact. Keep the caller's work outside the admission error handler.
    """
    if mode != "coordinated":
        yield mode == "standard"
        return

    with ExitStack() as stack:
        allowed = False
        try:
            import fcntl

            fd = os.open(GUARD, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o022:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                heartbeat = re.fullmatch(rb"idle ([0-9]{10})\n", os.read(fd, 64))
                current = GUARD.stat(follow_symlinks=False)
                if heartbeat and current.st_size == 16 and os.path.samestat(info, current):
                    age = time.time() - int(heartbeat[1])
                    allowed = 0 <= age < MAX_AGE_SECONDS
        except (ImportError, OSError):
            pass
        yield allowed
