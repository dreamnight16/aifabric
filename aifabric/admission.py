"""Bounded admission control for backend requests.

The controller is owned by one event loop. It keeps no lock: all state changes
happen synchronously in the loop, so a check-and-increment cannot interleave
with another request. A request either takes a free in-flight slot, waits in a
bounded FIFO queue, or is rejected immediately.

A slot is handed directly to the oldest waiter on release. The waiter therefore
does not race a new request for the freed slot. If a waiter is cancelled or
times out after a slot was handed to it, its cleanup returns that slot to the
queue (or to the pool).
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque

from .config import validate_admission_limits
from .errors import QueueTimeout, ServerBusy

log = logging.getLogger("aifabric")


class AdmissionLease:
    """One admitted request. release() is synchronous and idempotent."""

    def __init__(
        self, controller: AdmissionController | None = None, *, waited: bool = False
    ) -> None:
        self._controller = controller
        self._released = False
        self.waited = waited

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._controller is not None:
            self._controller._release_slot()


class AdmissionController:
    """Bound concurrent backend work and the waiters queued behind it.

    max_inflight <= 0 disables admission control entirely: no slot is
    counted and acquire() returns a no-op lease. When enabled, callers that
    cannot get a slot either wait up to queue_timeout_s or are rejected
    immediately when the waiter queue is already full.
    """

    def __init__(
        self,
        max_inflight: int,
        max_waiters: int,
        queue_timeout_s: float,
    ) -> None:
        validate_admission_limits(max_inflight, max_waiters, queue_timeout_s)
        self.max_inflight = max_inflight
        self.max_waiters = max_waiters
        self.queue_timeout_s = queue_timeout_s
        self._inflight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()
        self.rejected_busy = 0
        self.rejected_timeout = 0

    @property
    def enabled(self) -> bool:
        return self.max_inflight > 0

    @property
    def inflight(self) -> int:
        return self._inflight

    @property
    def waiters(self) -> int:
        return len(self._waiters)

    def snapshot(self) -> dict[str, int | float | bool]:
        return {
            "enabled": self.enabled,
            "max_inflight": self.max_inflight,
            "max_waiters": self.max_waiters,
            "queue_timeout_s": self.queue_timeout_s,
            "inflight": self._inflight,
            "waiters": len(self._waiters),
            "rejected_busy": self.rejected_busy,
            "rejected_timeout": self.rejected_timeout,
        }

    async def acquire(self) -> AdmissionLease:
        if not self.enabled:
            return AdmissionLease()

        if self._inflight < self.max_inflight:
            self._inflight += 1
            return AdmissionLease(self)

        if len(self._waiters) >= self.max_waiters:
            self.rejected_busy += 1
            raise ServerBusy("gateway concurrency limit reached; retry later")

        self._waiters.append(asyncio.get_running_loop().create_future())
        waiter = self._waiters[-1]
        try:
            # wait_for can swallow external cancellation during a simultaneous
            # handoff on Python 3.10/3.11. Observe the future without owning it.
            done, _ = await asyncio.wait((waiter,), timeout=self.queue_timeout_s)
        except BaseException:
            self._discard_waiter(waiter)
            raise
        if not done:
            self._discard_waiter(waiter)
            self.rejected_timeout += 1
            raise QueueTimeout(
                f"timed out after {self.queue_timeout_s:g}s waiting for a concurrency slot"
            )
        return AdmissionLease(self, waited=True)

    def _discard_waiter(self, waiter: asyncio.Future[None]) -> None:
        try:
            self._waiters.remove(waiter)
            waiter.cancel()
        except ValueError:
            # release() already handed this waiter a reserved slot. Give it
            # back rather than leaking the slot when the waiter timed out or
            # was cancelled at the same moment.
            if waiter.done() and not waiter.cancelled():
                self._release_slot()

    def _release_slot(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            waiter.set_result(None)
            return
        if self._inflight <= 0:
            # A lease is idempotent, so this is a programming error rather than
            # a normal path. Return without underflowing the counter.
            log.error("admission release without an in-flight slot")
            return
        self._inflight -= 1
