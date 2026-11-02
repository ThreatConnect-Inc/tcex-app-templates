"""Thread-safe sliding-window rate limiter for vendor SDKs."""

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import timedelta
from threading import Lock

from typing_extensions import TypedDict  # pydantic v2 needs this one on Python < 3.12


class RateLimitConstraint(TypedDict):
    """At most ``count`` requests per ``time_window``."""

    count: int
    time_window: timedelta


class RateLimiter:
    """Block until a request fits every configured window.

    Several windows can apply at once, e.g. 6 per 30s AND 180 per 10m. ``penalize()``
    pauses everyone on this limiter, e.g. after a 429, so other threads back off too.
    With no limits it never throttles, but ``penalize()`` still applies.

    Examples:
        >>> limiter = RateLimiter(
        ...     [{'count': 1, 'time_window': timedelta(seconds=2)}]
        ... )
        >>> limiter.acquire()  # returns at once
        >>> limiter.acquire()  # waits ~2s
    """

    def __init__(
        self,
        limits: Iterable[RateLimitConstraint] = (),
        *,
        sleep: Callable[[float], None] = time.sleep,
        logger: logging.Logger | None = None,
    ):
        """Initialize the rate limiter."""
        self.limits = [(lim['count'], lim['time_window'].total_seconds()) for lim in limits]
        self._sleep = sleep
        self.log = logger or logging.getLogger('tcex')
        self._request_times: deque[float] = deque()
        self._blocked_until = 0.0
        self._lock = Lock()

    def acquire(self):
        """Wait until a request is allowed, then record it."""
        while True:
            with self._lock:
                now = time.monotonic()
                self._cleanup(now)
                wait = self._wait_time(now)
                if wait <= 0:
                    self._request_times.append(now)
                    return
            self.log.debug(f'action=rate-limit-wait, wait_seconds={wait:.2f}')
            self._sleep(wait)

    def penalize(self, seconds: float):
        """Block every caller of this limiter for ``seconds`` from now."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)

    def reset(self):
        """Clear tracked requests and any penalty."""
        with self._lock:
            self._request_times.clear()
            self._blocked_until = 0.0

    def _wait_time(self, now: float) -> float:
        wait = self._blocked_until - now
        for count, window in self.limits:
            in_window = [t for t in self._request_times if t > now - window]
            if len(in_window) >= count:
                wait = max(wait, in_window[-count] + window - now)
        return wait

    def _cleanup(self, now: float):
        if not self.limits:
            self._request_times.clear()
            return
        longest = max(window for _, window in self.limits)
        while self._request_times and self._request_times[0] <= now - longest:
            self._request_times.popleft()
