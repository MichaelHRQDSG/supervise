"""Load-test engine for test-environment services with host-safety guards."""

from __future__ import annotations

import json
import os
import random
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from typing import Any

from app.loadtest_corp import (
    LOADTEST_SLUG,
    build_progress_body,
    build_submit_body,
    cleanup_corp_run,
    ensure_corp_fixture,
)
from app.loadtest_http import KeepAlivePool
from app.loadtest_report import default_report_dir, write_report
from app.loadtest_sweep_store import (
    build_chart_series,
    list_sweeps,
    new_sweep_id,
    read_sweep,
    save_sweep,
    summarize_step_from_stats,
)

ALLOWED_ENV = "test"


def onbox_generator_enabled() -> bool:
    """本机发压默认关闭。只有显式打开时，控制台的开始按钮才会起线程。"""
    return os.environ.get("LOADTEST_GENERATOR", "0").strip().lower() in {"1", "true", "yes", "on"}


_ONBOX_GENERATOR_OFF = "本机发压已关闭。请在自己的电脑上运行 session-load，本页只观察主机负载。"

# Hard caps — tightened to reduce same-host production impact.
MAX_WORKERS = 80
MAX_RPS = 120
MAX_DURATION_SEC = 600
MIN_DURATION_SEC = 5
MAX_HISTORY = 180  # chart sliding window
MAX_LATENCY_SAMPLES = 20000
WINDOW_SEC = 5.0

# Auto-stop thresholds (host-wide).
CPU_STOP_PCT = float(os.environ.get("LOADTEST_CPU_STOP_PCT", "90"))
MEM_STOP_PCT = 90.0
LOAD_STOP_FACTOR = float(os.environ.get("LOADTEST_LOAD_STOP_FACTOR", "2.0"))
MEM_AVAILABLE_STOP_BYTES = int(os.environ.get("LOADTEST_MEM_AVAILABLE_STOP_BYTES", str(2 * 1024**3)))
MAJFAULT_STOP_PER_SEC = float(os.environ.get("LOADTEST_MAJFAULT_STOP_PER_SEC", "180"))
MAJFAULT_STOP_DELTA = float(os.environ.get("LOADTEST_MAJFAULT_STOP_DELTA", "70"))
PSI_STOP_PCT = float(os.environ.get("LOADTEST_PSI_STOP_PCT", "25"))

THRESHOLDS: dict[str, float] = {
    "cpuWarnPct": 70.0,
    "cpuCriticalPct": CPU_STOP_PCT,
    "memWarnPct": 75.0,
    "memCriticalPct": MEM_STOP_PCT,
    "loadWarnFactor": 1.2,
    "loadCriticalFactor": LOAD_STOP_FACTOR,
    "swapWarnPct": 50.0,
    "swapCriticalPct": 80.0,
    "latencyWarnMs": 500.0,
    "latencyCriticalMs": 1500.0,
    "majfaultWarnPerSec": 20.0,
    "majfaultCriticalPerSec": MAJFAULT_STOP_PER_SEC,
    "fluencyWarn": 40.0,
    "fluencyCritical": 70.0,
    "memAvailableStopBytes": float(MEM_AVAILABLE_STOP_BYTES),
    "netWarnBytesPerSec": 50 * 1024 * 1024,
    "netCriticalBytesPerSec": 100 * 1024 * 1024,
}

PRESETS: dict[str, dict[str, int]] = {
    "light": {"workers": 15, "rps": 20, "durationSec": 120},
    "medium": {"workers": 30, "rps": 40, "durationSec": 180},
    "heavy": {"workers": 50, "rps": 70, "durationSec": 240},
    "corp": {"workers": 20, "rps": 30, "durationSec": 180},
}

_BACKEND = os.environ.get("LOADTEST_BACKEND_URL", "http://mini-test-backend-1:8000").rstrip("/")
_ADMIN = os.environ.get("LOADTEST_ADMIN_URL", "http://mini-test-admin-1:3000").rstrip("/")
_EAP = os.environ.get("LOADTEST_EAP_URL", "http://mini-test-eap-1:3000").rstrip("/")

DEFAULT_CORP_TARGET_IDS = [
    "corp-site",
    "corp-auth-status",
    "corp-login",
    "corp-progress",
    "corp-progress-save",
    "corp-submit",
]


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    value = ordered[low] * (1 - weight) + ordered[high] * weight
    return round(value, 2)


def _read_host_text(host_root: str, rel: str) -> str:
    path = os.path.join(host_root, rel.lstrip("/"))
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _parse_meminfo(text: str) -> dict[str, int]:
    mem: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        parts = raw.strip().split()
        if parts:
            try:
                mem[key] = int(parts[0]) * 1024
            except ValueError:
                continue
    return mem


def _parse_cpu_times(stat_text: str) -> tuple[int, int] | None:
    for line in stat_text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()
        if len(parts) < 5:
            return None
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            return None
        total = sum(nums)
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        return total, idle
    return None


def _parse_net_totals(dev_text: str) -> tuple[int, int]:
    rx = 0
    tx = 0
    for line in dev_text.splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        name = iface.strip()
        if name in {"lo", "docker0"} or name.startswith(("veth", "br-")):
            continue
        cols = rest.split()
        if len(cols) < 9:
            continue
        try:
            rx += int(cols[0])
            tx += int(cols[8])
        except ValueError:
            continue
    return rx, tx


def _parse_vmstat(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, raw = parts
        if key in {"pgmajfault", "pswpin", "pswpout"}:
            try:
                out[key] = int(raw)
            except ValueError:
                continue
    return out


def _parse_pressure_some_avg10(text: str) -> float | None:
    for line in text.splitlines():
        if not line.startswith("some "):
            continue
        for token in line.split():
            if token.startswith("avg10="):
                try:
                    return float(token.split("=", 1)[1])
                except ValueError:
                    return None
    return None


def _fluency_impact(*, swap_pct: float, majfault_per_sec: float, psi_some: float | None) -> dict[str, Any]:
    maj_score = min(100.0, max(0.0, majfault_per_sec) * 1.25)
    swap_score = min(100.0, max(0.0, swap_pct - 20.0) * (100.0 / 80.0))
    psi_val = float(psi_some) if psi_some is not None else 0.0
    psi_score = min(100.0, psi_val * 5.0)
    score = round(0.55 * maj_score + 0.15 * swap_score + 0.30 * psi_score, 1)
    if score < 20:
        level, label, detail = "low", "影响很小", "缺页与内存压力很低。"
    elif score < 40:
        level, label, detail = "mild", "轻度影响", "偶发换页，个别请求可能略慢。"
    elif score < 70:
        level, label, detail = "elevated", "明显卡顿风险", "Major fault / PSI 偏高，响应抖动概率上升。"
    else:
        level, label, detail = "critical", "严重拖慢", "频繁读盘换页，访问流畅度显著下降。"
    return {
        "score": score,
        "level": level,
        "label": label,
        "detail": detail,
        "components": {
            "majfaultScore": round(maj_score, 1),
            "swapScore": round(swap_score, 1),
            "psiScore": round(psi_score, 1),
        },
    }


@dataclass
class LiveSampler:
    host_root: str
    _prev_cpu: tuple[int, int] | None = None
    _prev_net: tuple[int, int, float] | None = None
    _prev_vm: tuple[dict[str, int], float] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def sample(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            mem = _parse_meminfo(_read_host_text(self.host_root, "proc/meminfo"))
            total_mem = mem.get("MemTotal", 0)
            avail = mem.get("MemAvailable", mem.get("MemFree", 0))
            used = max(0, total_mem - avail)
            mem_pct = round(used * 100 / total_mem, 2) if total_mem else 0.0

            swap_total = mem.get("SwapTotal", 0)
            swap_free = mem.get("SwapFree", 0)
            swap_used = max(0, swap_total - swap_free)
            swap_pct = round(swap_used * 100 / swap_total, 2) if swap_total else 0.0

            load_parts = (_read_host_text(self.host_root, "proc/loadavg") or "0 0 0").split()
            load1 = float(load_parts[0]) if load_parts else 0.0
            load5 = float(load_parts[1]) if len(load_parts) > 1 else 0.0
            load15 = float(load_parts[2]) if len(load_parts) > 2 else 0.0
            cpu_count = os.cpu_count() or 1

            cpu_times = _parse_cpu_times(_read_host_text(self.host_root, "proc/stat"))
            cpu_pct = 0.0
            if cpu_times and self._prev_cpu:
                d_total = cpu_times[0] - self._prev_cpu[0]
                d_idle = cpu_times[1] - self._prev_cpu[1]
                if d_total > 0:
                    cpu_pct = round(max(0.0, min(100.0, (1 - d_idle / d_total) * 100)), 2)
            if cpu_times:
                self._prev_cpu = cpu_times

            rx, tx = _parse_net_totals(_read_host_text(self.host_root, "proc/net/dev"))
            rx_bps = 0.0
            tx_bps = 0.0
            if self._prev_net:
                prev_rx, prev_tx, prev_t = self._prev_net
                dt = max(0.001, now - prev_t)
                rx_bps = max(0.0, (rx - prev_rx) / dt)
                tx_bps = max(0.0, (tx - prev_tx) / dt)
            self._prev_net = (rx, tx, now)

            vm = _parse_vmstat(_read_host_text(self.host_root, "proc/vmstat"))
            majfault_ps = 0.0
            swapin_ps = 0.0
            swapout_ps = 0.0
            if self._prev_vm:
                prev_vm, prev_t = self._prev_vm
                dt = max(0.001, now - prev_t)
                majfault_ps = max(0.0, (vm.get("pgmajfault", 0) - prev_vm.get("pgmajfault", 0)) / dt)
                swapin_ps = max(0.0, (vm.get("pswpin", 0) - prev_vm.get("pswpin", 0)) / dt)
                swapout_ps = max(0.0, (vm.get("pswpout", 0) - prev_vm.get("pswpout", 0)) / dt)
            self._prev_vm = (vm, now)

            psi_some = _parse_pressure_some_avg10(
                _read_host_text(self.host_root, "proc/pressure/memory")
            )
            fluency = _fluency_impact(
                swap_pct=swap_pct,
                majfault_per_sec=majfault_ps,
                psi_some=psi_some,
            )

            disk_used_pct = None
            try:
                target = self.host_root if os.path.isdir(self.host_root) else "/"
                st = os.statvfs(target)
                total = st.f_frsize * st.f_blocks
                free = st.f_frsize * st.f_bavail
                if total:
                    disk_used_pct = round((total - free) * 100 / total, 2)
            except OSError:
                disk_used_pct = None

            load_warn = round(cpu_count * THRESHOLDS["loadWarnFactor"], 2)
            load_crit = round(cpu_count * THRESHOLDS["loadCriticalFactor"], 2)

            return {
                "timestamp": now,
                "cpuPercent": cpu_pct,
                "cpuCount": cpu_count,
                "memory": {
                    "totalBytes": total_mem,
                    "usedBytes": used,
                    "availableBytes": avail,
                    "usedPercent": mem_pct,
                },
                "swap": {
                    "totalBytes": swap_total,
                    "usedBytes": swap_used,
                    "freeBytes": swap_free,
                    "usedPercent": swap_pct,
                    "majfaultPerSec": round(majfault_ps, 2),
                    "swapInPerSec": round(swapin_ps, 2),
                    "swapOutPerSec": round(swapout_ps, 2),
                    "psiSomeAvg10": psi_some,
                },
                "fluencyImpact": fluency,
                "load": {"1m": load1, "5m": load5, "15m": load15},
                "network": {
                    "rxBytesPerSec": round(rx_bps, 1),
                    "txBytesPerSec": round(tx_bps, 1),
                    "rxBytes": rx,
                    "txBytes": tx,
                },
                "diskUsedPercent": disk_used_pct,
                "guards": {
                    "cpuStopPct": CPU_STOP_PCT,
                    "memStopPct": MEM_STOP_PCT,
                    "loadStop": load_crit,
                    "memAvailableStopBytes": MEM_AVAILABLE_STOP_BYTES,
                    "majfaultStopPerSec": MAJFAULT_STOP_PER_SEC,
                    "psiStopPct": PSI_STOP_PCT,
                },
                "thresholds": {
                    **THRESHOLDS,
                    "loadWarn": load_warn,
                    "loadCritical": load_crit,
                },
            }


def _build_targets(corp_slug: str | None = None) -> list[dict[str, Any]]:
    slug = corp_slug or LOADTEST_SLUG
    corp_base = f"/api/web/assessment-enterprises/{slug}"
    return [
        {
            "id": "corp-site",
            "label": "定制化 · 打开企业链接",
            "group": "corp",
            "hotPath": True,
            "weight": 5,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": corp_base,
            "method": "GET",
            "acceptStatus": [200],
            "needsAuth": False,
        },
        {
            "id": "corp-auth-status",
            "label": "定制化 · 登录态检查",
            "group": "corp",
            "hotPath": True,
            "weight": 4,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": f"{corp_base}/auth/status",
            "method": "GET",
            "acceptStatus": [200],
            "needsAuth": True,
        },
        {
            "id": "corp-login",
            "label": "定制化 · 人员登录",
            "group": "corp",
            "hotPath": True,
            "weight": 2,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": f"{corp_base}/auth/login",
            "method": "POST",
            "acceptStatus": [200],
            "kind": "login",
        },
        {
            "id": "corp-progress",
            "label": "定制化 · 读取测评进度",
            "group": "corp",
            "hotPath": True,
            "weight": 3,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": f"{corp_base}/progress",
            "method": "GET",
            "acceptStatus": [200],
            "needsAuth": True,
        },
        {
            "id": "corp-progress-save",
            "label": "定制化 · 保存测评进度",
            "group": "corp",
            "hotPath": True,
            "weight": 3,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": f"{corp_base}/progress",
            "method": "PUT",
            "acceptStatus": [200],
            "needsAuth": True,
            "kind": "progress-save",
        },
        {
            "id": "corp-submit",
            "label": "定制化 · 真实交卷算分",
            "group": "corp",
            "hotPath": True,
            "weight": 1,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": f"{corp_base}/reports",
            "method": "POST",
            "acceptStatus": [200],
            "needsAuth": True,
            "kind": "submit",
        },
        {
            "id": "backend",
            "label": "Test Backend 健康检查",
            "group": "basic",
            "hotPath": False,
            "weight": 1,
            "service": "backend",
            "baseUrl": _BACKEND,
            "path": "/api/health",
            "method": "GET",
            "acceptStatus": [200],
        },
        {
            "id": "admin",
            "label": "Test Admin 首页",
            "group": "basic",
            "hotPath": False,
            "weight": 1,
            "service": "admin",
            "baseUrl": _ADMIN,
            "path": "/",
            "method": "GET",
        },
        {
            "id": "eap",
            "label": "Test EAP 首页",
            "group": "basic",
            "hotPath": False,
            "weight": 1,
            "service": "eap",
            "baseUrl": _EAP,
            "path": "/",
            "method": "GET",
        },
    ]


@dataclass
class LoadTestStats:
    started_at: float = 0.0
    finished_at: float | None = None
    requests_ok: int = 0
    requests_fail: int = 0
    latency_sum_ms: float = 0.0
    latency_max_ms: float = 0.0
    status_counts: dict[str, int] = field(default_factory=dict)
    target_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    request_times: deque[float] = field(default_factory=lambda: deque(maxlen=50000))
    latency_samples: deque[float] = field(default_factory=lambda: deque(maxlen=MAX_LATENCY_SAMPLES))
    stop_reason: str | None = None
    latest_report: dict[str, Any] | None = None
    history: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_HISTORY))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(
        self,
        *,
        ok: bool,
        latency_ms: float,
        status: str,
        target_id: str = "",
        target_label: str = "",
        hot_path: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            if ok:
                self.requests_ok += 1
            else:
                self.requests_fail += 1
            self.latency_sum_ms += latency_ms
            if latency_ms > self.latency_max_ms:
                self.latency_max_ms = latency_ms
            self.latency_samples.append(float(latency_ms))
            self.request_times.append(now)
            key = status or ("ok" if ok else "error")
            self.status_counts[key] = self.status_counts.get(key, 0) + 1
            if target_id:
                row = self.target_stats.get(target_id)
                if row is None:
                    row = {
                        "id": target_id,
                        "label": target_label or target_id,
                        "hotPath": bool(hot_path),
                        "ok": 0,
                        "fail": 0,
                        "total": 0,
                        "latencySumMs": 0.0,
                        "maxLatencyMs": 0.0,
                        "latencySamples": [],
                        "statusCounts": {},
                    }
                    self.target_stats[target_id] = row
                row["total"] += 1
                if ok:
                    row["ok"] += 1
                else:
                    row["fail"] += 1
                row["latencySumMs"] += latency_ms
                if latency_ms > float(row["maxLatencyMs"]):
                    row["maxLatencyMs"] = latency_ms
                samples = row["latencySamples"]
                if isinstance(samples, list):
                    if len(samples) < 5000:
                        samples.append(float(latency_ms))
                    elif random.random() < 0.2:
                        samples[random.randrange(len(samples))] = float(latency_ms)
                counts = row["statusCounts"]
                counts[key] = int(counts.get(key) or 0) + 1

    def _window_rps_locked(self, now: float | None = None) -> float:
        ts = now if now is not None else time.time()
        cutoff = ts - WINDOW_SEC
        while self.request_times and self.request_times[0] < cutoff:
            self.request_times.popleft()
        return round(len(self.request_times) / WINDOW_SEC, 2)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            total = self.requests_ok + self.requests_fail
            avg = (self.latency_sum_ms / total) if total else 0.0
            elapsed = 0.0
            if self.started_at:
                end = self.finished_at or time.time()
                elapsed = max(0.0, end - self.started_at)
            rps = (total / elapsed) if elapsed > 0 else 0.0
            samples = list(self.latency_samples)
            window_rps = self._window_rps_locked()
            by_target: dict[str, dict[str, Any]] = {}
            for tid, row in self.target_stats.items():
                t_total = int(row.get("total") or 0)
                t_sum = float(row.get("latencySumMs") or 0)
                t_samples = list(row.get("latencySamples") or [])
                by_target[tid] = {
                    "id": tid,
                    "label": row.get("label") or tid,
                    "hotPath": bool(row.get("hotPath")),
                    "ok": int(row.get("ok") or 0),
                    "fail": int(row.get("fail") or 0),
                    "total": t_total,
                    "avgLatencyMs": round((t_sum / t_total) if t_total else 0.0, 2),
                    "maxLatencyMs": round(float(row.get("maxLatencyMs") or 0), 2),
                    "p95LatencyMs": _percentile(t_samples, 95),
                    "p99LatencyMs": _percentile(t_samples, 99),
                    "statusCounts": dict(row.get("statusCounts") or {}),
                }
            return {
                "startedAt": self.started_at,
                "finishedAt": self.finished_at,
                "elapsedSec": round(elapsed, 2),
                "requestsOk": self.requests_ok,
                "requestsFail": self.requests_fail,
                "requestsTotal": total,
                "avgLatencyMs": round(avg, 2),
                "maxLatencyMs": round(self.latency_max_ms, 2),
                "p95LatencyMs": _percentile(samples, 95),
                "p99LatencyMs": _percentile(samples, 99),
                "achievedRps": round(rps, 2),
                "windowRps": window_rps,
                "statusCounts": dict(self.status_counts),
                "targetStats": by_target,
                "stopReason": self.stop_reason,
                "latestReport": dict(self.latest_report) if self.latest_report else None,
                "history": list(self.history),
            }

    def push_history(self, point: dict[str, Any]) -> None:
        with self._lock:
            self.history.append(point)


class LoadTestEngine:
    def __init__(self, *, host_root: str, sampler: LiveSampler | None = None) -> None:
        self.host_root = host_root
        self.sampler = sampler or LiveSampler(host_root=host_root)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._monitor: threading.Thread | None = None
        self._running = False
        self._config: dict[str, Any] = {}
        self.stats = LoadTestStats()
        self._live_history: deque[dict[str, Any]] = deque(maxlen=MAX_HISTORY)
        self._rate_lock = threading.Lock()
        self._rate_tokens = 0.0
        self._rate_updated = time.time()
        self._rps_limit = 10.0
        self._last_thresholds: dict[str, Any] = dict(THRESHOLDS)
        self._targets: list[dict[str, Any]] = _build_targets()
        self._report_dir = default_report_dir()
        self._http = KeepAlivePool(max_idle_per_host=48, timeout=5.0)
        self._fixture: dict[str, Any] | None = None
        self._run_id = ""
        self._run_peaks: dict[str, Any] = {}
        self._baseline: dict[str, Any] = {}
        self._worker_state: dict[int, dict[str, Any]] = {}
        self._cleanup_result: dict[str, Any] = {}
        self._sweep: dict[str, Any] | None = None
        self._sweep_thread: threading.Thread | None = None
        self._sweep_abort = threading.Event()

    def targets(self) -> list[dict[str, Any]]:
        slug = LOADTEST_SLUG
        try:
            if self._fixture:
                slug = str(self._fixture.get("slug") or slug)
        except Exception:
            pass
        self._targets = _build_targets(slug)
        return [
            {
                "id": t["id"],
                "label": t["label"],
                "group": t.get("group") or "basic",
                "hotPath": bool(t.get("hotPath")),
                "weight": int(t.get("weight") or 1),
                "service": t.get("service"),
                "baseUrl": t["baseUrl"],
                "path": t["path"],
                "method": t.get("method") or "GET",
            }
            for t in self._targets
        ]

    def presets(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in PRESETS.items()}

    def default_target_ids(self) -> list[str]:
        known = {t["id"] for t in self._targets}
        preferred = [tid for tid in DEFAULT_CORP_TARGET_IDS if tid in known]
        return preferred or [t["id"] for t in self._targets[:1]]

    def _history_point_from_sample(self, sample: dict[str, Any]) -> dict[str, Any]:
        swap = sample.get("swap") or {}
        fluency = sample.get("fluencyImpact") or {}
        return {
            "t": sample["timestamp"],
            "cpu": sample["cpuPercent"],
            "mem": sample["memory"]["usedPercent"],
            "memAvail": sample["memory"].get("availableBytes"),
            "load1": sample["load"]["1m"],
            "rx": sample["network"]["rxBytesPerSec"],
            "tx": sample["network"]["txBytesPerSec"],
            "disk": sample.get("diskUsedPercent"),
            "swapPct": swap.get("usedPercent"),
            "majfaultPerSec": swap.get("majfaultPerSec"),
            "swapInPerSec": swap.get("swapInPerSec"),
            "swapOutPerSec": swap.get("swapOutPerSec"),
            "psiSome": swap.get("psiSomeAvg10"),
            "fluency": fluency.get("score"),
        }

    def _update_run_peaks(self, sample: dict[str, Any], snap: dict[str, Any] | None = None) -> None:
        swap = sample.get("swap") or {}
        fluency = sample.get("fluencyImpact") or {}
        mem = sample.get("memory") or {}
        candidates = {
            "cpuPercent": float(sample.get("cpuPercent") or 0),
            "memPercent": float(mem.get("usedPercent") or 0),
            "load1": float((sample.get("load") or {}).get("1m") or 0),
            "majfaultPerSec": float(swap.get("majfaultPerSec") or 0),
            "psiSome": float(swap.get("psiSomeAvg10") or 0),
            "fluency": float((fluency or {}).get("score") or 0),
            "swapPercent": float(swap.get("usedPercent") or 0),
        }
        for key, value in candidates.items():
            prev = self._run_peaks.get(key)
            if prev is None or value > float(prev):
                self._run_peaks[key] = value
        avail = mem.get("availableBytes")
        if avail is not None:
            prev_avail = self._run_peaks.get("memAvailableBytes")
            if prev_avail is None or float(avail) < float(prev_avail):
                self._run_peaks["memAvailableBytes"] = float(avail)
        if snap:
            for key in ("windowRps", "p95LatencyMs", "p99LatencyMs", "avgLatencyMs", "maxLatencyMs"):
                value = snap.get(key)
                if value is None:
                    continue
                prev = self._run_peaks.get(key)
                if prev is None or float(value) > float(prev):
                    self._run_peaks[key] = float(value)

    def live_metrics(self) -> dict[str, Any]:
        sample = self.sampler.sample()
        self._last_thresholds = dict(sample.get("thresholds") or THRESHOLDS)
        point = self._history_point_from_sample(sample)
        self._live_history.append(point)
        sample["history"] = list(self._live_history)
        sample["loadtest"] = self.status()
        return sample

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._running
            config = dict(self._config)
            peaks = dict(self._run_peaks)
            baseline = dict(self._baseline)
            cleanup = dict(self._cleanup_result)
        snap = self.stats.snapshot()
        return {
            "running": running,
            "env": ALLOWED_ENV,
            "generatorEnabled": onbox_generator_enabled(),
            "config": config,
            "limits": {
                "maxWorkers": MAX_WORKERS,
                "maxRps": MAX_RPS,
                "maxDurationSec": MAX_DURATION_SEC,
                "cpuStopPct": CPU_STOP_PCT,
                "memStopPct": MEM_STOP_PCT,
                "loadStopFactor": LOAD_STOP_FACTOR,
                "memAvailableStopBytes": MEM_AVAILABLE_STOP_BYTES,
                "majfaultStopPerSec": MAJFAULT_STOP_PER_SEC,
            },
            "thresholds": dict(self._last_thresholds),
            "presets": self.presets(),
            "defaultTargetIds": self.default_target_ids(),
            "corpSlug": config.get("corpSlug") or LOADTEST_SLUG,
            "runPeaks": peaks,
            "baseline": baseline,
            "cleanup": cleanup,
            "stats": snap,
            "sweep": self.sweep_status(),
        }

    def _recover_dead_sweep_thread(self) -> None:
        """If sweep is marked running but the worker thread died, close it out."""
        with self._lock:
            if not self._sweep or self._sweep.get("status") != "running":
                return
            th = self._sweep_thread
            if th is not None and th.is_alive():
                return
            self._sweep["status"] = "error"
            self._sweep["error"] = self._sweep.get("error") or "扫档线程异常退出，已自动解除占用"
            try:
                save_sweep(self._sweep, report_dir=self._report_dir)
            except Exception:
                pass

    def sweep_status(self) -> dict[str, Any]:
        self._recover_dead_sweep_thread()
        with self._lock:
            doc = dict(self._sweep) if self._sweep else None
        if not doc:
            return {
                "active": False,
                "history": list_sweeps(limit=100, report_dir=self._report_dir),
            }
        chart = build_chart_series(doc)
        return {
            "active": bool(doc.get("status") == "running"),
            "id": doc.get("id"),
            "status": doc.get("status"),
            "label": doc.get("label"),
            "backendWorkers": doc.get("backendWorkers"),
            "concurrencyLevels": doc.get("concurrencyLevels") or [],
            "durationSec": doc.get("durationSec"),
            "currentIndex": doc.get("currentIndex"),
            "currentConcurrency": doc.get("currentConcurrency"),
            "steps": doc.get("steps") or [],
            "chart": chart,
            "error": doc.get("error"),
            "history": list_sweeps(limit=100, report_dir=self._report_dir),
        }

    def get_sweep(self, sweep_id: str) -> dict[str, Any]:
        doc = read_sweep(sweep_id, report_dir=self._report_dir)
        return {**doc, "chart": build_chart_series(doc)}

    def list_sweep_history(self) -> list[dict[str, Any]]:
        return list_sweeps(limit=100, report_dir=self._report_dir)

    def start_sweep(
        self,
        *,
        target_ids: list[str],
        concurrency_levels: list[int] | None = None,
        duration_sec: int = 30,
        rps_factor: float = 1.25,
        backend_workers: int | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        if not onbox_generator_enabled():
            raise RuntimeError(_ONBOX_GENERATOR_OFF)
        levels = concurrency_levels or [20, 30, 40, 50]
        cleaned: list[int] = []
        for raw in levels:
            n = max(1, min(int(raw), MAX_WORKERS))
            if n not in cleaned:
                cleaned.append(n)
        if len(cleaned) < 2:
            raise ValueError("连续扫档至少需要 2 个不同并发档位")
        duration_sec = max(MIN_DURATION_SEC, min(int(duration_sec), MAX_DURATION_SEC))
        rps_factor = max(0.5, min(float(rps_factor), 3.0))
        if not target_ids:
            target_ids = self.default_target_ids()

        self._recover_dead_sweep_thread()
        with self._lock:
            if self._running or (self._sweep and self._sweep.get("status") == "running"):
                raise RuntimeError("已有压测或扫档在进行中，请先停止")
            sweep_id = new_sweep_id(backend_workers)
            doc = {
                "id": sweep_id,
                "status": "running",
                "label": label
                or (
                    f"backend workers={backend_workers}"
                    if backend_workers is not None
                    else "连续扫档"
                ),
                "backendWorkers": backend_workers,
                "concurrencyLevels": cleaned,
                "durationSec": duration_sec,
                "rpsFactor": rps_factor,
                "targetIds": list(target_ids),
                "currentIndex": 0,
                "currentConcurrency": cleaned[0],
                "steps": [],
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "error": None,
            }
            self._sweep = doc
            self._sweep_abort.clear()
            save_sweep(doc, report_dir=self._report_dir)
            self._sweep_thread = threading.Thread(
                target=self._sweep_loop,
                name="loadtest-sweep",
                args=(list(target_ids), cleaned, duration_sec, rps_factor),
                daemon=True,
            )
            self._sweep_thread.start()
        return self.sweep_status()

    def stop_sweep(self, reason: str = "扫档手动停止") -> dict[str, Any]:
        self._sweep_abort.set()
        if self._running:
            self.stop(reason)
        with self._lock:
            if self._sweep and self._sweep.get("status") == "running":
                self._sweep["status"] = "aborted"
                self._sweep["error"] = reason
                save_sweep(self._sweep, report_dir=self._report_dir)
        return self.sweep_status()

    def _sweep_loop(
        self,
        target_ids: list[str],
        levels: list[int],
        duration_sec: int,
        rps_factor: float,
    ) -> None:
        try:
            for idx, concurrency in enumerate(levels):
                if self._sweep_abort.is_set():
                    break
                rps = max(1, min(MAX_RPS, int(round(concurrency * rps_factor))))
                with self._lock:
                    if self._sweep:
                        self._sweep["currentIndex"] = idx
                        self._sweep["currentConcurrency"] = concurrency
                        save_sweep(self._sweep, report_dir=self._report_dir)
                try:
                    self.start(
                        target_ids=target_ids,
                        workers=concurrency,
                        rps=rps,
                        duration_sec=duration_sec,
                        preset=None,
                    )
                except Exception as exc:
                    with self._lock:
                        if self._sweep:
                            self._sweep["status"] = "error"
                            self._sweep["error"] = str(exc)
                            save_sweep(self._sweep, report_dir=self._report_dir)
                    return

                # Wait for this step to finish (monitor finalizes report).
                wait_deadline = time.time() + duration_sec + 90
                finished_at: float | None = None
                while True:
                    if self._sweep_abort.is_set():
                        if self._running:
                            self.stop("扫档中止")
                        break
                    with self._lock:
                        still = self._running
                    snap = self.stats.snapshot()
                    report = snap.get("latestReport") or {}
                    if not still and finished_at is None:
                        finished_at = time.time()
                    report_ready = bool(report) and not report.get("pending")
                    # If report writer hangs on pending, don't block the whole sweep.
                    report_gave_up = (
                        finished_at is not None
                        and (time.time() - finished_at) >= 25.0
                        and not still
                    )
                    done = (not still) and (report_ready or report_gave_up)
                    if done:
                        break
                    if time.time() >= wait_deadline:
                        if self._running:
                            self.stop("扫档步骤等待超时")
                        break
                    time.sleep(0.4)

                snap = self.stats.snapshot()
                step = summarize_step_from_stats(snap, concurrency=concurrency, rps=rps)
                with self._lock:
                    if self._sweep is not None:
                        self._sweep.setdefault("steps", []).append(step)
                        save_sweep(self._sweep, report_dir=self._report_dir)

                # Brief settle between steps so host majfault/CPU can cool.
                for _ in range(8):
                    if self._sweep_abort.is_set():
                        break
                    time.sleep(0.5)

            with self._lock:
                if self._sweep is not None:
                    if self._sweep_abort.is_set() and self._sweep.get("status") == "running":
                        self._sweep["status"] = "aborted"
                    elif self._sweep.get("status") == "running":
                        self._sweep["status"] = "completed"
                    save_sweep(self._sweep, report_dir=self._report_dir)
        except Exception as exc:
            with self._lock:
                if self._sweep is not None:
                    self._sweep["status"] = "error"
                    self._sweep["error"] = str(exc)
                    save_sweep(self._sweep, report_dir=self._report_dir)

    def start(
        self,
        *,
        target_ids: list[str],
        workers: int,
        rps: int,
        duration_sec: int,
        preset: str | None = None,
    ) -> dict[str, Any]:
        if not onbox_generator_enabled():
            raise RuntimeError(_ONBOX_GENERATOR_OFF)
        if preset:
            if preset not in PRESETS:
                raise ValueError(f"未知预设：{preset}")
            preset_cfg = PRESETS[preset]
            workers = preset_cfg["workers"]
            rps = preset_cfg["rps"]
            duration_sec = preset_cfg["durationSec"]

        workers = max(1, min(int(workers), MAX_WORKERS))
        rps = max(1, min(int(rps), MAX_RPS))
        duration_sec = max(MIN_DURATION_SEC, min(int(duration_sec), MAX_DURATION_SEC))

        wants_corp = any(str(tid).startswith("corp-") for tid in target_ids)
        fixture = None
        if wants_corp:
            try:
                fixture = ensure_corp_fixture(force=True)
            except Exception as exc:
                raise RuntimeError(f"准备定制化压测企业失败：{exc}") from exc

        slug = str((fixture or {}).get("slug") or LOADTEST_SLUG)
        self._targets = _build_targets(slug)
        known = {t["id"]: t for t in self._targets}
        selected = [known[tid] for tid in target_ids if tid in known]
        if not selected:
            raise ValueError("请至少选择一个 test 服务目标")

        run_id = uuid.uuid4().hex[:12]
        baseline_sample = self.sampler.sample()
        baseline = {
            "majfaultPerSec": float((baseline_sample.get("swap") or {}).get("majfaultPerSec") or 0),
            "psiSome": float((baseline_sample.get("swap") or {}).get("psiSomeAvg10") or 0),
            "swapPercent": float((baseline_sample.get("swap") or {}).get("usedPercent") or 0),
            "memAvailableBytes": float((baseline_sample.get("memory") or {}).get("availableBytes") or 0),
        }

        with self._lock:
            if self._running:
                raise RuntimeError("已有压测在进行中，请先停止")
            if self._sweep and self._sweep.get("status") == "running" and threading.current_thread().name != "loadtest-sweep":
                raise RuntimeError("连续扫档进行中，请先停止扫档或等待结束")
            self._stop.clear()
            self.stats = LoadTestStats(started_at=time.time())
            self._fixture = fixture
            self._run_id = run_id
            self._run_peaks = {}
            self._baseline = baseline
            self._cleanup_result = {}
            self._worker_state = {}
            self._config = {
                "env": ALLOWED_ENV,
                "preset": preset,
                "workers": workers,
                "rps": rps,
                "durationSec": duration_sec,
                "corpSlug": slug,
                "runId": run_id,
                "keepAlive": True,
                "assessmentId": (fixture or {}).get("assessmentId"),
                "assessmentVersion": (fixture or {}).get("assessmentVersion"),
                "targets": [
                    {
                        "id": t["id"],
                        "label": t["label"],
                        "method": t.get("method") or "GET",
                        "url": f"{t['baseUrl']}{t['path']}",
                        "hotPath": bool(t.get("hotPath")),
                        "group": t.get("group") or "basic",
                        "weight": int(t.get("weight") or 1),
                    }
                    for t in selected
                ],
            }
            self._rps_limit = float(rps)
            self._rate_tokens = float(rps)
            self._rate_updated = time.time()
            self._running = True
            self._threads = []
            self._update_run_peaks(baseline_sample)

            for i in range(workers):
                th = threading.Thread(
                    target=self._worker_loop,
                    name=f"loadtest-worker-{i}",
                    args=(selected, duration_sec, i),
                    daemon=True,
                )
                self._threads.append(th)
                th.start()

            self._monitor = threading.Thread(
                target=self._monitor_loop,
                name="loadtest-monitor",
                args=(duration_sec,),
                daemon=True,
            )
            self._monitor.start()

        return self.status()

    def stop(self, reason: str = "手动停止") -> dict[str, Any]:
        self._request_stop(reason)
        deadline = time.time() + 6
        for th in list(self._threads):
            remaining = max(0.0, deadline - time.time())
            th.join(timeout=remaining)
        with self._lock:
            self._running = False
            if self.stats.finished_at is None:
                self.stats.finished_at = time.time()
                self.stats.stop_reason = self.stats.stop_reason or reason
        self._finalize_report()
        return self.status()

    def _request_stop(self, reason: str) -> None:
        with self.stats._lock:
            if self.stats.stop_reason is None:
                self.stats.stop_reason = reason
        self._stop.set()

    def _finalize_report(self) -> None:
        with self.stats._lock:
            if self.stats.latest_report is not None:
                return
            if not self.stats.started_at:
                return
            if self.stats.finished_at is None:
                self.stats.finished_at = time.time()
            self.stats.latest_report = {"pending": True}

        cleanup: dict[str, Any] = {}
        run_id = ""
        with self._lock:
            run_id = self._run_id
            wants_cleanup = any(
                str(t.get("id") or "").startswith("corp-")
                for t in (self._config.get("targets") or [])
            )
        if wants_cleanup and run_id:
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    cleanup = pool.submit(cleanup_corp_run, run_id).result(timeout=20)
            except FuturesTimeout:
                cleanup = {
                    "error": "清理超时（已跳过，避免卡住扫档）",
                    "reportsDeleted": 0,
                    "progressDeleted": 0,
                }
            except Exception as exc:
                cleanup = {"error": str(exc), "reportsDeleted": 0, "progressDeleted": 0}
        with self._lock:
            self._cleanup_result = dict(cleanup)

        try:
            snap = self.stats.snapshot()
            with self._lock:
                config = dict(self._config)
                peaks = dict(self._run_peaks)
                baseline = dict(self._baseline)
            report = write_report(
                config=config,
                stats=snap,
                thresholds=dict(self._last_thresholds),
                target_stats=dict(snap.get("targetStats") or {}),
                peaks=peaks,
                baseline=baseline,
                cleanup=cleanup,
                report_dir=self._report_dir,
            )
            summary = {
                "id": report.get("id"),
                "filename": report["filename"],
                "detailFilename": report.get("detailFilename") or report["filename"],
                "briefFilename": report.get("briefFilename"),
                "path": report["path"],
                "verdict": report["verdict"],
                "allClear": report["allClear"],
                "downtimeRisks": report["downtimeRisks"],
                "lagRisks": report["lagRisks"],
                "createdAt": report["createdAt"],
                "cleanup": cleanup,
            }
            with self.stats._lock:
                self.stats.latest_report = summary
        except Exception as exc:
            with self.stats._lock:
                self.stats.latest_report = {
                    "filename": None,
                    "error": f"报告写入失败：{exc}",
                    "verdict": "risk",
                    "allClear": False,
                    "downtimeRisks": [f"报告写入失败：{exc}"],
                    "lagRisks": [],
                    "cleanup": cleanup,
                }

    def _acquire_token(self) -> bool:
        while not self._stop.is_set():
            with self._rate_lock:
                now = time.time()
                elapsed = now - self._rate_updated
                self._rate_updated = now
                self._rate_tokens = min(
                    self._rps_limit,
                    self._rate_tokens + elapsed * self._rps_limit,
                )
                if self._rate_tokens >= 1.0:
                    self._rate_tokens -= 1.0
                    return True
            time.sleep(0.01)
        return False

    def _weighted_choice(self, targets: list[dict[str, Any]]) -> dict[str, Any]:
        weights = [max(1, int(t.get("weight") or 1)) for t in targets]
        total = sum(weights)
        pick = random.uniform(0, total)
        upto = 0.0
        for target, weight in zip(targets, weights):
            upto += weight
            if pick <= upto:
                return target
        return targets[-1]

    def _worker_loop(self, targets: list[dict[str, Any]], duration_sec: int, worker_idx: int) -> None:
        deadline = time.time() + duration_sec
        while not self._stop.is_set() and time.time() < deadline:
            if not self._acquire_token():
                break
            target = self._weighted_choice(targets)
            self._one_request(target, worker_idx)
        with self._lock:
            alive = sum(
                1
                for th in self._threads
                if th.is_alive() and th is not threading.current_thread()
            )
            if alive == 0 and self._running:
                self._running = False
                if self.stats.finished_at is None:
                    self.stats.finished_at = time.time()
                    if self.stats.stop_reason is None:
                        self.stats.stop_reason = "已达设定时长"

    def _account_for_worker(self, worker_idx: int) -> dict[str, Any] | None:
        fixture = self._fixture or {}
        accounts = fixture.get("accounts") or []
        if not accounts:
            return None
        return accounts[worker_idx % len(accounts)]

    def _ensure_login(self, worker_idx: int) -> str | None:
        state = self._worker_state.setdefault(worker_idx, {})
        token = state.get("token")
        if token:
            return str(token)
        account = self._account_for_worker(worker_idx)
        if not account:
            return None
        fixture = self._fixture or {}
        slug = str(fixture.get("slug") or LOADTEST_SLUG)
        url = f"{_BACKEND}/api/web/assessment-enterprises/{slug}/auth/login"
        body = json.dumps(
            {"username": account["username"], "password": account["password"]},
            ensure_ascii=False,
        ).encode("utf-8")
        status, data, _headers = self._http.request(
            method="POST",
            url=url,
            headers={"Content-Type": "application/json"},
            body=body,
            timeout=5,
        )
        if status >= 400:
            return None
        try:
            payload = json.loads(data.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return None
        # unwrap common envelopes
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            payload = payload["data"]
        token = str((payload or {}).get("token") or "")
        if token:
            state["token"] = token
            state["username"] = account["username"]
        return token or None

    def _one_request(self, target: dict[str, Any], worker_idx: int) -> None:
        url = f"{target['baseUrl']}{target['path']}"
        method = (target.get("method") or "GET").upper()
        kind = str(target.get("kind") or "")
        started = time.time()
        status = "error"
        ok = False
        accept = target.get("acceptStatus")
        accept_set = {int(x) for x in accept} if isinstance(accept, list) and accept else None
        headers = {
            "User-Agent": "mini-supervisor-loadtest/2.0",
            "Accept": "*/*",
            "Connection": "keep-alive",
        }
        body: bytes | None = None
        fixture = self._fixture or {}
        run_id = self._run_id

        try:
            if kind == "login":
                account = self._account_for_worker(worker_idx)
                if not account:
                    raise RuntimeError("missing loadtest account")
                body = json.dumps(
                    {"username": account["username"], "password": account["password"]},
                    ensure_ascii=False,
                ).encode("utf-8")
                headers["Content-Type"] = "application/json"
            elif kind == "progress-save":
                token = self._ensure_login(worker_idx)
                if not token:
                    raise RuntimeError("login required for progress save")
                headers["Authorization"] = f"Bearer {token}"
                headers["Content-Type"] = "application/json"
                body = json.dumps(
                    build_progress_body(fixture, run_id=run_id),
                    ensure_ascii=False,
                ).encode("utf-8")
            elif kind == "submit":
                token = self._ensure_login(worker_idx)
                if not token:
                    raise RuntimeError("login required for submit")
                headers["Authorization"] = f"Bearer {token}"
                headers["Content-Type"] = "application/json"
                visitor_key = f"lt{worker_idx:02d}{uuid.uuid4().hex[:10]}"
                body = json.dumps(
                    build_submit_body(fixture, run_id=run_id, visitor_key=visitor_key),
                    ensure_ascii=False,
                ).encode("utf-8")
            else:
                if target.get("needsAuth"):
                    token = self._ensure_login(worker_idx)
                    if token:
                        headers["Authorization"] = f"Bearer {token}"

            code, data, _resp_headers = self._http.request(
                method=method,
                url=url,
                headers=headers,
                body=body,
                timeout=5,
            )
            status = str(code)
            if kind == "login" and code < 400:
                try:
                    payload = json.loads(data.decode("utf-8") or "{}")
                    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                        payload = payload["data"]
                    token = str((payload or {}).get("token") or "")
                    if token:
                        self._worker_state.setdefault(worker_idx, {})["token"] = token
                except json.JSONDecodeError:
                    pass
            ok = code in accept_set if accept_set is not None else code < 500
        except Exception as exc:
            status = type(exc).__name__
            ok = False

        latency_ms = (time.time() - started) * 1000
        self.stats.record(
            ok=ok,
            latency_ms=latency_ms,
            status=status,
            target_id=str(target.get("id") or ""),
            target_label=str(target.get("label") or target.get("id") or ""),
            hot_path=bool(target.get("hotPath")),
        )

    def _monitor_loop(self, duration_sec: int) -> None:
        deadline = time.time() + duration_sec
        while not self._stop.is_set():
            sample = self.sampler.sample()
            self._last_thresholds = dict(sample.get("thresholds") or THRESHOLDS)
            snap = self.stats.snapshot()
            self._update_run_peaks(sample, snap)
            point = self._history_point_from_sample(sample)
            point.update(
                {
                    "rps": snap["achievedRps"],
                    "windowRps": snap["windowRps"],
                    "ok": snap["requestsOk"],
                    "fail": snap["requestsFail"],
                    "avgLatencyMs": snap["avgLatencyMs"],
                    "p95LatencyMs": snap["p95LatencyMs"],
                    "p99LatencyMs": snap["p99LatencyMs"],
                }
            )
            self.stats.push_history(point)
            self._live_history.append(point)

            reason = self._guard_reason(sample)
            if reason:
                self._request_stop(reason)
                break
            if time.time() >= deadline:
                self._request_stop("已达设定时长")
                break
            time.sleep(1.0)

        self._stop.set()
        for th in list(self._threads):
            th.join(timeout=2)
        with self._lock:
            self._running = False
            if self.stats.finished_at is None:
                self.stats.finished_at = time.time()
        self._finalize_report()

    def _guard_reason(self, sample: dict[str, Any]) -> str | None:
        cpu = float(sample.get("cpuPercent") or 0)
        mem = float((sample.get("memory") or {}).get("usedPercent") or 0)
        avail = float((sample.get("memory") or {}).get("availableBytes") or 0)
        load1 = float((sample.get("load") or {}).get("1m") or 0)
        maj = float((sample.get("swap") or {}).get("majfaultPerSec") or 0)
        psi = float((sample.get("swap") or {}).get("psiSomeAvg10") or 0)
        cpu_count = int(sample.get("cpuCount") or os.cpu_count() or 1)
        if cpu >= CPU_STOP_PCT:
            return f"自动停止：CPU {cpu}% ≥ {CPU_STOP_PCT}%"
        if mem >= MEM_STOP_PCT:
            return f"自动停止：内存 {mem}% ≥ {MEM_STOP_PCT}%"
        if avail and avail < MEM_AVAILABLE_STOP_BYTES:
            return (
                f"自动停止：MemAvailable {round(avail/1024/1024)}MB "
                f"< {round(MEM_AVAILABLE_STOP_BYTES/1024/1024)}MB"
            )
        base_maj = float(self._baseline.get("majfaultPerSec") or 0)
        maj_delta = max(0.0, maj - base_maj)
        # Require both absolute rate and rise vs pre-run baseline to avoid one-off spikes.
        if maj >= MAJFAULT_STOP_PER_SEC and maj_delta >= MAJFAULT_STOP_DELTA:
            return (
                f"自动停止：majfault {maj}/s ≥ {MAJFAULT_STOP_PER_SEC}/s "
                f"且相对基线 +{maj_delta:.1f}/s ≥ {MAJFAULT_STOP_DELTA}"
            )
        if psi >= PSI_STOP_PCT:
            return f"自动停止：内存 PSI {psi}% ≥ {PSI_STOP_PCT}%"
        if load1 >= cpu_count * LOAD_STOP_FACTOR:
            return (
                f"自动停止：负载 {load1:.2f} ≥ "
                f"{cpu_count}×{LOAD_STOP_FACTOR}={cpu_count * LOAD_STOP_FACTOR:.2f}"
            )
        return None


_ENGINE: LoadTestEngine | None = None


def get_engine(host_root: str) -> LoadTestEngine:
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = LoadTestEngine(host_root=host_root)
    return _ENGINE
