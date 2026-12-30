"""Limits on how often something may happen. Kept in memory, so they are per server process."""

import time
from collections import defaultdict, deque
from collections.abc import Callable
from threading import Lock

MAX_KEYS = 10_000


class TooMany(Exception):
    """The limit was reached. The message is shown to the user."""


class Limiter:
    def __init__(
        self,
        limit: int,
        seconds: float,
        message: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = limit
        self._seconds = seconds
        self._message = message
        self._clock = clock
        self._events: defaultdict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def _recent(self, key: str) -> deque[float]:
        events = self._events[key]
        while events and events[0] <= self._clock() - self._seconds:
            events.popleft()
        return events

    def count(self, key: str) -> None:
        """Count one event, or raise TooMany if the limit was already reached."""
        with self._lock:
            if len(self._events) > MAX_KEYS:
                for old in list(self._events):
                    if not self._recent(old):
                        del self._events[old]
            events = self._recent(key)
            if len(events) >= self._limit:
                raise TooMany(self._message)
            events.append(self._clock())

    def forget(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)
