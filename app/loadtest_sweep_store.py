"""Persist continuous concurrency-sweep results for charts."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from app.loadtest_report import default_report_dir

CST = timezone(timedelta(hours=8))
_SAFE_ID = re.compile(r"^sweep-\d{8}-\d{6}-[a-z0-9-]{1,40}$")


def sweep_dir(report_dir: Path | None = None) -> Path:
    base = report_dir or default_report_dir()
    path = base / "sweeps"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_sweep_id(backend_workers: int | None = None, *, source: str | None = None) -> str:
    stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    if source == "session" or source == "session-load":
        tag = f"sess{int(backend_workers)}" if backend_workers is not None else "session"
        return f"sweep-{stamp}-{tag}"
    tag = f"bw{int(backend_workers)}" if backend_workers else "bwunk"
    return f"sweep-{stamp}-{tag}"


def save_sweep(doc: dict[str, Any], report_dir: Path | None = None) -> dict[str, Any]:
    directory = sweep_dir(report_dir)
    sweep_id = str(doc.get("id") or new_sweep_id(doc.get("backendWorkers"), source=doc.get("source")))
    doc = dict(doc)
    doc["id"] = sweep_id
    doc["updatedAt"] = datetime.now(CST).isoformat()
    path = directory / f"{sweep_id}.json"
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    latest = directory / "latest.json"
    latest.write_text(json.dumps({"id": sweep_id}, ensure_ascii=False), encoding="utf-8")
    return {"id": sweep_id, "path": str(path)}


def save_uploaded_sweep(doc: dict[str, Any], report_dir: Path | None = None) -> dict[str, Any]:
    """Accept a session-load (or compatible) sweep JSON and persist for chart reuse."""
    if not isinstance(doc, dict):
        raise ValueError("扫档正文须为 JSON 对象")
    incoming = dict(doc)
    steps = incoming.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("扫档至少需要一档 steps")
    cleaned_steps: list[dict[str, Any]] = []
    for raw in steps:
        if not isinstance(raw, dict):
            raise ValueError("每档 step 须为对象")
        concurrency = int(raw.get("concurrency") or 0)
        if concurrency < 1:
            raise ValueError("每档须有有效 concurrency")
        cleaned_steps.append(dict(raw))
    levels = incoming.get("concurrencyLevels")
    if not isinstance(levels, list) or not levels:
        levels = [int(step.get("concurrency") or 0) for step in cleaned_steps]
    cleaned_levels: list[int] = []
    for raw in levels:
        n = int(raw)
        if n < 1:
            continue
        if n not in cleaned_levels:
            cleaned_levels.append(n)
    if not cleaned_levels:
        raise ValueError("concurrencyLevels 无效")
    sid = str(incoming.get("id") or "")
    source = str(incoming.get("source") or "session-load")
    if not _SAFE_ID.match(sid):
        sid = new_sweep_id(incoming.get("backendWorkers"), source="session")
    status = str(incoming.get("status") or "completed")
    if status not in {"completed", "aborted", "error", "running"}:
        status = "completed"
    if status == "running":
        status = "completed"
    out = {
        "id": sid,
        "status": status,
        "source": source,
        "label": str(incoming.get("label") or "session-load")[:80],
        "backendWorkers": incoming.get("backendWorkers"),
        "concurrencyLevels": cleaned_levels,
        "durationSec": incoming.get("durationSec"),
        "settleSec": incoming.get("settleSec"),
        "currentIndex": len(cleaned_steps) - 1,
        "currentConcurrency": cleaned_steps[-1].get("concurrency"),
        "steps": cleaned_steps,
        "createdAt": incoming.get("createdAt") or datetime.now(CST).isoformat(),
        "error": incoming.get("error"),
    }
    saved = save_sweep(out, report_dir=report_dir)
    return {
        "id": saved["id"],
        "path": saved["path"],
        "chart": build_chart_series(out),
        "stepCount": len(cleaned_steps),
    }


def list_sweeps(limit: int = 100, report_dir: Path | None = None) -> list[dict[str, Any]]:
    directory = sweep_dir(report_dir)
    # Sort by filename stamp (sweep-YYYYMMDD-HHMMSS-...) so newest come first.
    paths = sorted(directory.glob("sweep-*.json"), key=lambda p: p.name, reverse=True)
    items: list[dict[str, Any]] = []
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        levels = doc.get("concurrencyLevels") or []
        items.append(
            {
                "id": doc.get("id") or path.stem,
                "backendWorkers": doc.get("backendWorkers"),
                "status": doc.get("status"),
                "source": doc.get("source") or "",
                "concurrencyLevels": levels,
                "stepCount": len(doc.get("steps") or []),
                "createdAt": doc.get("createdAt"),
                "updatedAt": doc.get("updatedAt"),
                "label": doc.get("label") or "",
            }
        )
        if limit > 0 and len(items) >= limit:
            break
    return items


def read_sweep(sweep_id: str, report_dir: Path | None = None) -> dict[str, Any]:
    if not _SAFE_ID.match(sweep_id or ""):
        raise FileNotFoundError("扫档结果不存在")
    path = sweep_dir(report_dir) / f"{sweep_id}.json"
    if not path.is_file():
        raise FileNotFoundError("扫档结果不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def _is_fuse_stop(reason: Any) -> bool:
    return str(reason or "").startswith("自动停止")


def _first_fuse_index(steps: list[dict[str, Any]]) -> int | None:
    for i, step in enumerate(steps):
        if _is_fuse_stop(step.get("stopReason")):
            return i
    return None


def _format_fuse_label(step: dict[str, Any]) -> str:
    elapsed = float(step.get("elapsedSec") or 0)
    reason = str(step.get("stopReason") or "")
    # Keep chart annotation short: time + first clause after 自动停止：
    short = reason.replace("自动停止：", "", 1).strip() if reason.startswith("自动停止") else reason
    if "：" in short:
        short = short.split("：", 1)[0]
    elif " " in short:
        short = short.split(" ", 1)[0]
    short = short[:18] if short else "熔断"
    if elapsed >= 10:
        time_txt = f"{elapsed:.0f}s"
    else:
        time_txt = f"{elapsed:.1f}s"
    return f"✕ {time_txt} · {short}"


def build_chart_series(doc: dict[str, Any]) -> dict[str, Any]:
    """Shape data for X=concurrency charts.

    Line series only include steps *before* the first host fuse; the fused step
    is returned separately so the UI can mark it with an X + fuse elapsed time.
    """
    steps = list(doc.get("steps") or [])
    fuse_idx = _first_fuse_index(steps)
    line_steps = steps[:fuse_idx] if fuse_idx is not None else steps
    fuse_step = steps[fuse_idx] if fuse_idx is not None else None

    xs = [int(s.get("concurrency") or 0) for s in line_steps]
    overall = {
        "concurrency": xs,
        "successRate": [float(s.get("successRate") or 0) for s in line_steps],
        "avgLatencyMs": [float(s.get("avgLatencyMs") or 0) for s in line_steps],
        "p95LatencyMs": [float(s.get("p95LatencyMs") or 0) for s in line_steps],
    }

    fuse: dict[str, Any] | None = None
    if fuse_step is not None:
        fuse = {
            "concurrency": int(fuse_step.get("concurrency") or 0),
            "elapsedSec": float(fuse_step.get("elapsedSec") or 0),
            "stopReason": fuse_step.get("stopReason"),
            "label": _format_fuse_label(fuse_step),
            "successRate": float(fuse_step.get("successRate") or 0),
            "avgLatencyMs": float(fuse_step.get("avgLatencyMs") or 0),
            "p95LatencyMs": float(fuse_step.get("p95LatencyMs") or 0),
            "byTarget": {
                tid: {
                    "successRate": float(row.get("successRate") or 0),
                    "avgLatencyMs": float(row.get("avgLatencyMs") or 0),
                    "p95LatencyMs": float(row.get("p95LatencyMs") or 0),
                }
                for tid, row in (fuse_step.get("byTarget") or {}).items()
            },
        }

    by_target: dict[str, dict[str, Any]] = {}
    for step in line_steps:
        conc = int(step.get("concurrency") or 0)
        for tid, row in (step.get("byTarget") or {}).items():
            bucket = by_target.setdefault(
                tid,
                {
                    "id": tid,
                    "label": row.get("label") or tid,
                    "concurrency": [],
                    "successRate": [],
                    "avgLatencyMs": [],
                    "p95LatencyMs": [],
                },
            )
            bucket["concurrency"].append(conc)
            bucket["successRate"].append(float(row.get("successRate") or 0))
            bucket["avgLatencyMs"].append(float(row.get("avgLatencyMs") or 0))
            bucket["p95LatencyMs"].append(float(row.get("p95LatencyMs") or 0))
    return {
        "overall": overall,
        "byTarget": by_target,
        "fuse": fuse,
        "backendWorkers": doc.get("backendWorkers"),
        "label": doc.get("label") or "",
        "id": doc.get("id"),
    }


def summarize_step_from_stats(stats: dict[str, Any], *, concurrency: int, rps: int) -> dict[str, Any]:
    total = int(stats.get("requestsTotal") or 0)
    ok = int(stats.get("requestsOk") or 0)
    fail = int(stats.get("requestsFail") or 0)
    success_rate = round((ok * 100.0 / total), 2) if total else 0.0
    by_target: dict[str, Any] = {}
    for tid, row in (stats.get("targetStats") or {}).items():
        t_total = int(row.get("total") or 0)
        t_ok = int(row.get("ok") or 0)
        by_target[tid] = {
            "id": tid,
            "label": row.get("label") or tid,
            "hotPath": bool(row.get("hotPath")),
            "total": t_total,
            "ok": t_ok,
            "fail": int(row.get("fail") or 0),
            "successRate": round((t_ok * 100.0 / t_total), 2) if t_total else 0.0,
            "avgLatencyMs": float(row.get("avgLatencyMs") or 0),
            "p95LatencyMs": float(row.get("p95LatencyMs") or 0),
            "p99LatencyMs": float(row.get("p99LatencyMs") or 0),
            "maxLatencyMs": float(row.get("maxLatencyMs") or 0),
        }
    return {
        "concurrency": concurrency,
        "rps": rps,
        "successRate": success_rate,
        "requestsTotal": total,
        "requestsOk": ok,
        "requestsFail": fail,
        "avgLatencyMs": float(stats.get("avgLatencyMs") or 0),
        "p95LatencyMs": float(stats.get("p95LatencyMs") or 0),
        "p99LatencyMs": float(stats.get("p99LatencyMs") or 0),
        "maxLatencyMs": float(stats.get("maxLatencyMs") or 0),
        "achievedRps": float(stats.get("achievedRps") or 0),
        "stopReason": stats.get("stopReason"),
        "elapsedSec": float(stats.get("elapsedSec") or 0),
        "byTarget": by_target,
        "report": (stats.get("latestReport") or {}),
    }
