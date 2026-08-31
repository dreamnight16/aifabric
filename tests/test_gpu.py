# -*- coding: utf-8 -*-
"""gpu 模块测试: nvidia-smi 解析、带滞后的忙闲判定、LocalGpuMonitor 行为。"""
import pytest

from aifabric.gpu import LocalGpuMonitor, decide
from aifabric.config import GPUThreshold

# 与默认阈值一致(见 common.DEFAULT_GPU_THRESHOLD)
GPU = {
    "util_high": 85, "util_low": 60,
    "free_vram_low_pct": 6, "free_vram_high_pct": 10,
    "probe_interval_s": 5,
}


def stat(util, free_pct, total=12227.0):
    used = total * (1 - free_pct / 100)
    return {"util": util, "used": used, "total": total, "free": total - used, "free_pct": free_pct}


# --- _parse ---
def test_parse_normal():
    from aifabric.gpu import _parse
    assert _parse("63, 10923, 12227")["free_pct"] == pytest.approx(10.6649, abs=0.01)
    assert _parse("63, 10923, 12227")["util"] == 63.0


def test_parse_garbage_returns_empty():
    from aifabric.gpu import _parse
    assert _parse("") == {}
    assert _parse("N/A, N/A, N/A") == {}
    assert _parse("1,2") == {}  # 字段不足


# --- decide: 闲 -> 忙 ---
def test_idle_stays_idle_at_baseline():
    assert decide(False, stat(63, 10.66), GPU) is False


def test_idle_becomes_busy_on_high_util():
    assert decide(False, stat(95, 30), GPU) is True


def test_idle_becomes_busy_on_low_free_vram():
    assert decide(False, stat(20, 2), GPU) is True


def test_no_stat_stays_idle():
    assert decide(False, None, GPU) is False
    assert decide(True, None, GPU) is False  # 读数丢失一律回落不忙, 不擅自切走


# --- decide: 忙 -> 闲 (需双条件都放松) ---
def test_busy_stays_busy_on_high_util():
    assert decide(True, stat(70, 15), GPU) is True


def test_busy_stays_busy_when_free_still_low():
    assert decide(True, stat(50, 3), GPU) is True  # util 低但 free<10 -> 维持忙


def test_busy_returns_idle_when_both_relaxed():
    assert decide(True, stat(50, 25), GPU) is False


def test_busy_requires_free_above_high_to_clear():
    assert decide(True, stat(50, 9), GPU) is True   # free < high bar -> 维持忙
    assert decide(True, stat(55, 11), GPU) is False  # 双条件满足 -> 回落


# --- LocalGpuMonitor: 滞后状态跨请求连续保持 ---
@pytest.mark.asyncio
async def test_monitor_disabled_always_false(monkeypatch):
    th = GPUThreshold(enabled=False)
    mon = LocalGpuMonitor(th)
    # 即便底层会"忙", disabled 也直接短路为 False
    async def fake_probe():
        return stat(99, 1)
    monkeypatch.setattr("aifabric.gpu._probe", fake_probe)
    assert await mon.is_busy() is False


@pytest.mark.asyncio
async def test_monitor_respects_probe_interval_and_hysteresis(monkeypatch):
    mon = LocalGpuMonitor(GPUThreshold())
    bucket = {"v": 0}
    async def fake_probe():
        bucket["v"] += 1
        # 第一次: 高 util -> 忙; 之后保持
        return stat(95, 30) if bucket["v"] == 1 else stat(20, 3)
    monkeypatch.setattr("aifabric.gpu._probe", fake_probe)
    assert await mon.is_busy() is True
    # 间隔内不重探, 且忙->闲需双条件 -> 仍忙
    assert await mon.is_busy() is True
    assert bucket["v"] == 1  # 只探测了一次(尚未过期)


@pytest.mark.asyncio
async def test_monitor_reset(monkeypatch):
    mon = LocalGpuMonitor(GPUThreshold())
    async def fake_probe():
        return stat(95, 30)
    monkeypatch.setattr("aifabric.gpu._probe", fake_probe)
    assert await mon.is_busy() is True
    assert await mon.snapshot() is not None
    mon.reset()
    assert await mon.snapshot() is None  # 清空后已无读数
