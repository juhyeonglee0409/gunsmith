"""Time, in one place, so that tests can move it."""

from __future__ import annotations

import time


class Clock:
    def time(self) -> float:
        """Wall clock, for deadlines that other runs and processes read."""
        return time.time()

    def monotonic(self) -> float:
        """For durations inside one run."""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))
