"""Small in-process rate limiter for a single-worker deployment."""

import time
from collections import defaultdict, deque
from threading import Lock


class SlidingWindowLimiter:
    """A thread-safe sliding-window request limiter."""

    def __init__(self, limit: int, window_seconds: int = 60):
        self.limit = max(1, int(limit))
        self.window_seconds = max(1, int(window_seconds))
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()
        self._last_cleanup = time.monotonic()

    def allow(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= self.limit:
                retry_after = max(1, int(self.window_seconds - (now - hits[0])) + 1)
                return False, retry_after

            hits.append(now)
            self._cleanup(now)
            return True, 0

    def reset(self) -> None:
        """Clear all counters. Used by tests and on configuration reload."""
        with self._lock:
            self._hits.clear()

    def _cleanup(self, now: float) -> None:
        if now - self._last_cleanup < self.window_seconds:
            return

        self._last_cleanup = now
        cutoff = now - self.window_seconds
        stale_keys = [
            key
            for key, hits in self._hits.items()
            if not hits or hits[-1] <= cutoff
        ]
        for key in stale_keys:
            self._hits.pop(key, None)
