"""Share one request schedule across workers calling the same destination."""

import math
from threading import Lock
from time import monotonic, sleep


class PaceTimeout(TimeoutError):
    """The next request cannot start within the caller's deadline."""


class Pacer:
    def __init__(self, interval_seconds: float) -> None:
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("request interval must be finite and positive")
        self._interval = interval_seconds
        self._next_start = monotonic() + interval_seconds
        self._lock = Lock()

    def wait(self, deadline: float) -> float:
        """Return the monotonic permit time. The caller can then dispatch immediately."""
        remaining = deadline - monotonic()
        if not math.isfinite(remaining) or remaining <= 0:
            raise PaceTimeout("request deadline exceeded")
        if not self._lock.acquire(timeout=remaining):
            raise PaceTimeout("request deadline exceeded")

        try:
            now = monotonic()
            if max(now, self._next_start) >= deadline:
                raise PaceTimeout("no request permit before deadline")
            while now < self._next_start:
                sleep(self._next_start - now)
                now = monotonic()
            if now >= deadline:
                raise PaceTimeout("request deadline exceeded")
            # Use the actual grant time so scheduler delays never create catch-up bursts.
            self._next_start = now + self._interval
            return now
        finally:
            self._lock.release()
