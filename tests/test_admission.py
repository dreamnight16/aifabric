"""Admission controller unit tests: capacity, queue handoff, timeout, cancellation."""

import asyncio
import math

import pytest

from aifabric.admission import AdmissionController
from aifabric.config import RoutingConfig
from aifabric.errors import QueueTimeout, ServerBusy


async def test_disabled_controller_returns_noop_lease():
    c = AdmissionController(0, 0, 5.0)
    lease = await c.acquire()
    assert c.enabled is False
    assert c.inflight == 0
    lease.release()
    lease.release()
    assert c.inflight == 0


async def test_full_capacity_rejects_immediately():
    c = AdmissionController(1, 0, 1.0)
    first = await c.acquire()
    with pytest.raises(ServerBusy) as exc:
        await c.acquire()
    assert exc.value.code == "server_busy"
    assert c.rejected_busy == 1
    first.release()
    second = await c.acquire()
    assert c.inflight == 1
    second.release()
    assert c.inflight == 0


async def test_waiter_receives_released_slot_without_overcounting():
    c = AdmissionController(1, 1, 1.0)
    first = await c.acquire()
    waiter = asyncio.create_task(c.acquire())
    await asyncio.sleep(0)
    assert c.waiters == 1
    first.release()
    await asyncio.sleep(0)
    assert c.inflight == 1
    second = await waiter
    assert c.waiters == 0
    second.release()
    assert c.inflight == 0


async def test_queue_timeout_removes_waiter():
    c = AdmissionController(1, 1, 0.01)
    first = await c.acquire()
    with pytest.raises(QueueTimeout) as exc:
        await c.acquire()
    assert exc.value.code == "queue_timeout"
    assert c.waiters == 0
    assert c.rejected_timeout == 1
    assert c.inflight == 1
    first.release()
    assert c.inflight == 0


async def test_cancelled_waiter_returns_handed_slot():
    c = AdmissionController(1, 1, 5.0)
    first = await c.acquire()
    waiter = asyncio.create_task(c.acquire())
    await asyncio.sleep(0)
    assert c.waiters == 1
    first.release()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert c.inflight == 0
    assert c.waiters == 0
    replacement = await c.acquire()
    replacement.release()
    assert c.inflight == 0


async def test_cancelled_handoff_reserves_slot_for_next_waiter():
    c = AdmissionController(1, 2, 5.0)
    lease = await c.acquire()
    cancelled = asyncio.create_task(c.acquire())
    successor = asyncio.create_task(c.acquire())
    await asyncio.sleep(0)
    assert c.waiters == 2
    lease.release()
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    next_lease = await successor
    assert next_lease.waited and c.inflight == 1
    assert c.waiters == 0 and c.rejected_timeout == 0
    next_lease.release()
    assert c.inflight == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_inflight": -1},
        {"max_waiters": -1},
        {"max_inflight": 0, "max_waiters": 1},
        {"max_inflight": 1, "max_waiters": 1, "queue_timeout_s": 0},
        {"max_inflight": 1, "max_waiters": 1, "queue_timeout_s": math.inf},
        {"max_inflight": 1, "max_waiters": 1, "queue_timeout_s": -0.1},
    ],
)
def test_config_rejects_incoherent_admission_limits(kwargs):
    with pytest.raises(ValueError):
        RoutingConfig(**kwargs)


def test_config_accepts_bounded_admission():
    cfg = RoutingConfig(max_inflight=2, max_waiters=4, queue_timeout_s=0.5)
    assert cfg.max_inflight == 2
    assert cfg.max_waiters == 4
    assert cfg.queue_timeout_s == 0.5
