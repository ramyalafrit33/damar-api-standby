"""Small in-process sliding-window rate limiter.

Good enough for a single-node free-tier deployment; Redis can replace it later
without changing call sites.
"""
from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: int = 60) -> None:
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str, cost: int = 1) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) + cost > self.limit:
                retry = int(self.window - (now - bucket[0])) + 1 if bucket else self.window
                return False, max(retry, 1)
            for _ in range(cost):
                bucket.append(now)
            if len(self._hits) > 10_000:  # crude memory guard
                for k in list(self._hits)[:1000]:
                    if not self._hits[k]:
                        del self._hits[k]
            return True, 0

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)
