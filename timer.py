from __future__ import annotations

import time
from typing import Callable


class PausableFrontTimer:
    """
    Monotonic, blocker-aware front-side retrieval timer bound to one presentation token.
    Pure Python so it can be tested deterministically with a fake clock.
    """

    def __init__(
        self,
        presentation_uuid: str,
        timeout_ms: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.presentation_uuid = presentation_uuid
        self.timeout_ms = max(1, int(timeout_ms))
        self._clock = clock
        self._started = False
        self._cancelled = False
        self._expired = False
        self._active_elapsed_ms: float = 0.0
        self._last_resume_ts: float | None = None
        self._blockers: dict[str, float] = {}
        self._pause_totals_ms: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        return self._started and not self._cancelled and not self._expired and not self._blockers

    @property
    def is_paused(self) -> bool:
        return self._started and not self._cancelled and not self._expired and bool(self._blockers)

    @property
    def is_expired(self) -> bool:
        return self._expired

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def blockers(self) -> frozenset[str]:
        return frozenset(self._blockers.keys())

    def start(self, initial_blockers: set[str] | None = None) -> None:
        if self._started or self._cancelled:
            return
        now = self._clock()
        self._started = True
        if initial_blockers:
            for b in initial_blockers:
                self._blockers[b] = now
            self._last_resume_ts = None
        else:
            self._last_resume_ts = now

    def add_blocker(self, reason: str) -> None:
        if not self._started or self._cancelled or self._expired:
            return
        now = self._clock()
        if not self._blockers and self._last_resume_ts is not None:
            self._active_elapsed_ms += max(0.0, (now - self._last_resume_ts) * 1000.0)
            self._last_resume_ts = None
        if reason not in self._blockers:
            self._blockers[reason] = now

    def remove_blocker(self, reason: str) -> None:
        if not self._started or self._cancelled or self._expired:
            return
        now = self._clock()
        started_pause = self._blockers.pop(reason, None)
        if started_pause is not None:
            category = reason.split(":", 1)[0]
            dur_ms = int(max(0.0, (now - started_pause) * 1000.0))
            self._pause_totals_ms[category] = self._pause_totals_ms.get(category, 0) + dur_ms
        if not self._blockers and self._last_resume_ts is None:
            self._last_resume_ts = now

    def elapsed_active_ms(self) -> int:
        if not self._started:
            return 0
        total = self._active_elapsed_ms
        if self._last_resume_ts is not None and not self._blockers and not self._cancelled and not self._expired:
            total += max(0.0, (self._clock() - self._last_resume_ts) * 1000.0)
        return int(total)

    def remaining_ms(self) -> int:
        return max(0, self.timeout_ms - self.elapsed_active_ms())

    def progress_fraction(self) -> float:
        return min(1.0, self.elapsed_active_ms() / float(self.timeout_ms))

    def check_expired(self) -> bool:
        if self._cancelled or not self._started or self._blockers:
            return False
        if self._expired:
            return True
        if self.elapsed_active_ms() >= self.timeout_ms:
            now = self._clock()
            if self._last_resume_ts is not None:
                self._active_elapsed_ms += max(0.0, (now - self._last_resume_ts) * 1000.0)
                self._last_resume_ts = None
            self._expired = True
            return True
        return False

    def cancel(self) -> None:
        if self._cancelled:
            return
        now = self._clock()
        if self._last_resume_ts is not None and not self._blockers:
            self._active_elapsed_ms += max(0.0, (now - self._last_resume_ts) * 1000.0)
            self._last_resume_ts = None
        for reason, started_pause in list(self._blockers.items()):
            category = reason.split(":", 1)[0]
            dur_ms = int(max(0.0, (now - started_pause) * 1000.0))
            self._pause_totals_ms[category] = self._pause_totals_ms.get(category, 0) + dur_ms
        self._blockers.clear()
        self._cancelled = True

    def pause_totals(self) -> dict[str, int]:
        return dict(self._pause_totals_ms)
