# -*- coding: utf-8 -*-
"""GPU 感知路由: 探测本机 GPU 负载, 判断是否把本地请求切到备用节点。

- 带回差(hysteresis): 忙/闲切换留缓冲, 避免在阈值边缘反复横跳。
- nvidia-smi 不可用或探测失败时, 一律视为"不忙", 保持本地(不擅自把负载丢给别的节点)。
- 纯判定逻辑 ``decide()`` 与 IO 分离, 便于单测(见 tests/test_gpu.py)。
- 所有阈值均为百分比, 可在 self.gpu 段里调(见 config.GPUThreshold)。
"""
from __future__ import annotations

import asyncio
import shutil
import time
from typing import Optional

from .config import GPUThreshold, Settings

_QUERY = ("--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits")


def _parse(smi: str) -> dict:
    """把 nvidia-smi 的 'util, used, total' 解析成结构化读数; 异常字段返回空。"""
    parts = [p.strip() for p in smi.strip().split(",")]
    if len(parts) < 3:
        return {}
    try:
        util, used, total = float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        return {}
    free = max(total - used, 0.0)
    return {
        "util": util,
        "used": used,
        "total": total,
        "free": free,
        "free_pct": 100.0 * free / total if total else 0.0,
    }


async def _probe() -> Optional[dict]:
    """执行一次 nvidia-smi; 工具缺失或解析失败返回 None。"""
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi", *_QUERY,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        return _parse(out.decode("utf-8", "replace"))
    except Exception:
        return None


def decide(busy_now: bool, stat: Optional[dict], gpu: dict) -> bool:
    """纯判定: 根据当前忙/闲态 + 一次读数, 做出新忙/闲态。

    - 闲 → 忙: util 高 或 自由显存过低(二者任一)。
    - 忙 → 闲: util 低 且 自由显存回升(二者都满足)才回落, 防止贴线抖动。
    - 无读数: 一律退回不忙。
    """
    if stat is None:
        return False
    if busy_now:
        return not (stat["util"] < gpu["util_low"] and stat["free_pct"] > gpu["free_vram_high_pct"])
    return stat["util"] >= gpu["util_high"] or stat["free_pct"] <= gpu["free_vram_low_pct"]


def local_gpu_threshold(settings: Settings) -> GPUThreshold:
    """The self peer's GPU threshold (from config), with a sane default."""
    return settings.self.gpu if settings.self.gpu.enabled else GPUThreshold(enabled=False)


class LocalGpuMonitor:
    """Probes the local GPU with interval caching + persistent busy state.

    ``is_busy()`` keeps a stale-free, hysteresis-smoothed busy flag across
    requests so the router doesn't flip decision per-request at the boundary.
    Safe to share across the app: probe work is serialized by ``asyncio.Lock``.
    """

    def __init__(self, threshold: GPUThreshold):
        self.threshold = threshold
        self._busy = False
        self._stat: Optional[dict] = None
        self._ts = 0.0
        self._lock = asyncio.Lock()

    def _gpu_dict(self) -> dict:
        return self.threshold.as_dict() if self.threshold.enabled else {"enabled": False}

    async def _refresh_locked(self) -> Optional[dict]:
        now = time.time()
        if self._stat is not None and (now - self._ts) < self.threshold.probe_interval_s:
            return self._stat
        self._stat = await _probe()
        self._ts = now
        return self._stat

    async def is_busy(self) -> bool:
        """Refresh the probe and return the smoothed busy flag."""
        if not self.threshold.enabled:
            return False
        async with self._lock:
            stat = await self._refresh_locked()
            self._busy = decide(self._busy, stat, self._gpu_dict())
            return self._busy

    async def snapshot(self) -> Optional[dict]:
        """Last known GPU reading (may be stale-cached). None until first probe."""
        async with self._lock:
            return self._stat

    def reset(self):
        self._busy = False
        self._stat = None
        self._ts = 0.0
