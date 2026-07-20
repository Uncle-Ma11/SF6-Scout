"""Polite spacing + light backoff + a small circuit breaker.

Far lighter than the bulk tool: no daily cap, no seed queue. Volume here is ~1
search + 1 profile fetch per opponent, so this only needs to (a) space the few
calls out a little and (b) stop hammering if Buckler's starts returning 403/429.
Thread-safe; shared by resolver / fetcher / poller through the browser session.
"""

from __future__ import annotations

import random
import threading
import time

from .log import get_logger

log = get_logger("ratelimit")


class CircuitOpenError(RuntimeError):
    """Raised when repeated hard-blocks (403/429) trip the breaker."""


class RateLimiter:
    def __init__(
        self,
        delay_min_s: float,
        delay_max_s: float,
        backoff_base_s: float,
        backoff_max_s: float,
        breaker_threshold: int,
    ):
        self.delay_min_s = delay_min_s
        self.delay_max_s = delay_max_s
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.breaker_threshold = breaker_threshold
        self._lock = threading.Lock()
        self._consecutive_blocks = 0
        self._open = False

    def pace(self) -> None:
        """Sleep a small random interval before a network action."""
        lo, hi = self.delay_min_s, max(self.delay_min_s, self.delay_max_s)
        time.sleep(random.uniform(lo, hi))

    def backoff(self, attempt: int) -> float:
        delay = min(self.backoff_base_s * (2 ** max(0, attempt)), self.backoff_max_s)
        return delay

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_blocks = 0

    def record_block(self) -> bool:
        """Record a hard-block (403/429). Returns True once the breaker trips."""
        with self._lock:
            self._consecutive_blocks += 1
            if self._consecutive_blocks >= self.breaker_threshold:
                self._open = True
            log.warning(
                "hard-block #%d (threshold %d)",
                self._consecutive_blocks,
                self.breaker_threshold,
            )
            return self._open

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def reset(self) -> None:
        with self._lock:
            self._consecutive_blocks = 0
            self._open = False

    def check(self) -> None:
        if self.is_open:
            raise CircuitOpenError(
                "circuit breaker open after repeated 403/429 — pausing network calls"
            )
