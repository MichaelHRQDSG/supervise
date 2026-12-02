"""Generate Markdown risk reports after each load-test run.

Each run writes two files:
- ``*-detail.md``: technical detail (metrics, per-API, thresholds)
- ``*-brief.md``: plain-language business impact for non-engineers
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

_SAFE_NAME = re.compile(
    r"^loadtest-\d{8}-\d{6}-(ok|risk)(?:-(detail|brief))?\.md$"
)
_BASE_NAME = re.compile(r"^(loadtest-\d{8}-\d{6}-(ok|risk))(?:-(detail|brief))?\.md$")


def default_report_dir() -> Path:
    for candidate in (
        os.environ.get("LOADTEST_REPORT_DIR", "").strip(),
        "/data/loadtest-reports",
        "/tmp/loadtest-reports",
    ):
        if not candidate:
            continue
        path = Path(candidate)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return path
        except OSError:
            continue
    path = Path("/tmp/loadtest-reports")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _pct(n: float, d: float) -> float:
    return round((n * 100.0 / d), 2) if d else 0.0


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S CST")


def analyze_risks(
    *,
    config: dict[str, Any],
    stats: dict[str, Any],
    thresholds: dict[str, Any],
    target_stats: dict[str, dict[str, Any]],
    peaks: dict[str, Any],
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify downtime vs lag risks. Empty lists mean everything is normal."""
    downtime: list[str] = []
    lag: list[str] = []
    baseline = baseline or {}

    stop = str(stats.get("stopReason") or "")
    total = int(stats.get("requestsTotal") or 0)
    fail = int(stats.get("requestsFail") or 0)
    fail_rate = _pct(fail, total)
    avg_lat = float(stats.get("avgLatencyMs") or 0)
    max_lat = float(stats.get("maxLatencyMs") or 0)
    p95 = float(stats.get("p95LatencyMs") or 0)
    p99 = float(stats.get("p99LatencyMs") or 0)
    window_rps = float(stats.get("windowRps") or 0)

    peak_cpu = float(peaks.get("cpuPercent") or 0)
    peak_mem = float(peaks.get("memPercent") or 0)
    peak_load = float(peaks.get("load1") or 0)
    peak_maj = float(peaks.get("majfaultPerSec") or 0)
    peak_psi = float(peaks.get("psiSome") or 0)
    peak_fluency = float(peaks.get("fluency") or 0)
    min_avail = peaks.get("memAvailableBytes")
    peak_window_rps = float(peaks.get("windowRps") or window_rps)

    base_maj = float(baseline.get("majfaultPerSec") or 0)
    base_psi = float(baseline.get("psiSome") or 0)
    maj_delta = max(0.0, peak_maj - base_maj)
    psi_delta = max(0.0, peak_psi - base_psi)

    cpu_crit = float(thresholds.get("cpuCriticalPct") or 85)
    mem_crit = float(thresholds.get("memCriticalPct") or 90)
    load_crit = float(thresholds.get("loadCritical") or 0)
    cpu_warn = float(thresholds.get("cpuWarnPct") or 70)
    mem_warn = float(thresholds.get("memWarnPct") or 75)
    load_warn = float(thresholds.get("loadWarn") or 0)
    lat_warn = float(thresholds.get("latencyWarnMs") or 500)
    lat_crit = float(thresholds.get("latencyCriticalMs") or 1500)
    maj_warn = float(thresholds.get("majfaultWarnPerSec") or 20)
    maj_crit = float(thresholds.get("majfaultCriticalPerSec") or 60)
    fluency_warn = float(thresholds.get("fluencyWarn") or 40)
    fluency_crit = float(thresholds.get("fluencyCritical") or 70)
    avail_stop = float(thresholds.get("memAvailableStopBytes") or (2 * 1024**3))

    if stop.startswith("自动停止"):
        downtime.append(f"压测被主机熔断打断：{stop}")
    if fail_rate >= 10:
        downtime.append(f"请求失败率 {fail_rate}%（失败 {fail}/{total}），服务可能已接近不可用")
    elif fail_rate >= 5:
        downtime.append(f"请求失败率 {fail_rate}% 偏高，存在放大后宕机风险")
    if peak_cpu >= cpu_crit:
        downtime.append(f"CPU 峰值 {peak_cpu}% 触及危急线（≥{cpu_crit}%）")
    if peak_mem >= mem_crit:
        downtime.append(f"内存峰值 {peak_mem}% 触及危急线（≥{mem_crit}%）")
    if load_crit and peak_load >= load_crit:
        downtime.append(f"load1 峰值 {peak_load} 触及危急线（≥{load_crit}）")
    if min_avail is not None and float(min_avail) < avail_stop:
        downtime.append(
            f"MemAvailable 最低 {round(float(min_avail)/1024/1024)} MB，"
            f"低于保护线 {round(avail_stop/1024/1024)} MB"
        )
    if peak_maj >= maj_crit:
        downtime.append(f"major fault 峰值 {peak_maj}/s 触及危急线（≥{maj_crit}/s），换页可能导致整机卡死")

    for tid, row in target_stats.items():
        label = str(row.get("label") or tid)
        t_total = int(row.get("total") or 0)
        t_fail = int(row.get("fail") or 0)
        if t_total <= 0:
            continue
        t_rate = _pct(t_fail, t_total)
        hot = bool(row.get("hotPath"))
        t_max = float(row.get("maxLatencyMs") or 0)
        t_avg = float(row.get("avgLatencyMs") or 0)
        t_p95 = float(row.get("p95LatencyMs") or 0)
        if hot and t_rate >= 15:
            downtime.append(f"定制化高频接口「{label}」失败率 {t_rate}%（{t_fail}/{t_total}）")
        if hot and t_max >= lat_crit * 2:
            downtime.append(
                f"定制化高频接口「{label}」最大延迟 {t_max:.0f} ms，存在超时堆叠导致雪崩风险"
            )
        elif hot and (t_p95 >= lat_crit or t_avg >= lat_crit or t_max >= lat_crit):
            lag.append(
                f"定制化高频接口「{label}」延迟偏高"
                f"（平均 {t_avg:.0f} ms，P95 {t_p95:.0f} ms，最大 {t_max:.0f} ms）"
            )
        elif hot and (t_p95 >= lat_warn or t_avg >= lat_warn or t_max >= lat_warn):
            lag.append(
                f"定制化高频接口「{label}」出现卡顿迹象"
                f"（平均 {t_avg:.0f} ms，P95 {t_p95:.0f} ms，最大 {t_max:.0f} ms）"
            )
        elif (not hot) and (t_p95 >= lat_crit or t_avg >= lat_crit):
            lag.append(
                f"接口「{label}」延迟危急（平均 {t_avg:.0f} ms，P95 {t_p95:.0f} ms）"
            )

    if p99 >= lat_crit or p95 >= lat_crit or avg_lat >= lat_crit or max_lat >= lat_crit:
        lag.append(
            f"整体延迟危急：平均 {avg_lat:.0f} ms，P95 {p95:.0f} ms，P99 {p99:.0f} ms，最大 {max_lat:.0f} ms"
        )
    elif p95 >= lat_warn or avg_lat >= lat_warn or max_lat >= lat_warn:
        lag.append(
            f"整体延迟预警：平均 {avg_lat:.0f} ms，P95 {p95:.0f} ms，最大 {max_lat:.0f} ms"
            f"（预警线 {lat_warn:.0f} ms）"
        )

    if peak_cpu >= cpu_warn and peak_cpu < cpu_crit:
        lag.append(f"CPU 峰值 {peak_cpu}% 进入预警区（≥{cpu_warn}%），高峰时操作可能变慢")
    if peak_mem >= mem_warn and peak_mem < mem_crit:
        lag.append(f"内存峰值 {peak_mem}% 进入预警区（≥{mem_warn}%）")
    if load_warn and peak_load >= load_warn and (not load_crit or peak_load < load_crit):
        lag.append(f"load1 峰值 {peak_load} 进入预警区（≥{load_warn}）")

    # Swap risk: only rising majfault / PSI during the run (ignore static high Swap%).
    if maj_delta >= maj_crit or peak_maj >= maj_crit:
        lag.append(
            f"压测期间换页显著升高：majfault 峰值 {peak_maj}/s"
            f"（相对基线 +{maj_delta:.1f}/s），Swap 正在拖慢访问"
        )
    elif maj_delta >= maj_warn or (peak_maj >= maj_warn and maj_delta > 0):
        lag.append(
            f"压测期间出现换页抬升：majfault 峰值 {peak_maj}/s"
            f"（相对基线 +{maj_delta:.1f}/s）"
        )
    if psi_delta >= 5 or peak_psi >= 10:
        lag.append(
            f"内存 PSI 在压测中上升：峰值 {peak_psi:.2f}%"
            f"（相对基线 +{psi_delta:.2f}%）"
        )
    if peak_fluency >= fluency_crit and (maj_delta > 0 or psi_delta > 0):
        lag.append(f"流畅度风险峰值 {peak_fluency}，且伴随换页/PSI 增量")
    elif peak_fluency >= fluency_warn and maj_delta >= maj_warn:
        lag.append(f"流畅度风险峰值 {peak_fluency}，与 majfault 抬升一致")

    return {
        "downtimeRisks": downtime,
        "lagRisks": lag,
        "allClear": not downtime and not lag,
        "peaks": {
            "cpuPercent": peak_cpu,
            "memPercent": peak_mem,
            "load1": peak_load,
            "majfaultPerSec": peak_maj,
            "majfaultDelta": round(maj_delta, 2),
            "psiSome": peak_psi,
            "psiDelta": round(psi_delta, 2),
            "fluency": peak_fluency,
            "memAvailableBytes": min_avail,
            "windowRps": peak_window_rps,
            "p95LatencyMs": p95,
            "p99LatencyMs": p99,
            "failRatePercent": fail_rate,
        },
    }


def render_markdown(
    *,
    config: dict[str, Any],
    stats: dict[str, Any],
    thresholds: dict[str, Any],
    target_stats: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
    cleanup: dict[str, Any] | None = None,
) -> str:
    """Technical detail report (existing format)."""
    downtime = analysis.get("downtimeRisks") or []
    lag = analysis.get("lagRisks") or []
    peaks = analysis.get("peaks") or {}
    started = _fmt_ts(stats.get("startedAt"))
    finished = _fmt_ts(stats.get("finishedAt"))
    lines: list[str] = []
    lines.append(f"# 压测报告（详细版）· {finished if finished != '—' else started}")
    lines.append("")
    lines.append("> 本文件面向技术同学：含完整指标、分接口数据与熔断阈值。")
    lines.append("")
    lines.append("## 结论摘要")
    lines.append("")
    if analysis.get("allClear"):
        lines.append("**一切正常。** 本次压测未发现明显的宕机风险或操作卡顿风险。")
    else:
        if downtime:
            lines.append("**存在可能导致宕机的风险**（详见下文）。")
        else:
            lines.append("**宕机风险：一切正常。**")
        if lag:
            lines.append("**存在操作卡顿风险**（详见下文）。")
        else:
            lines.append("**操作卡顿风险：一切正常。**")
    lines.append("")
    lines.append("## 压测配置")
    lines.append("")
    lines.append(f"- 环境：`{config.get('env') or 'test'}`")
    lines.append(f"- 预设：`{config.get('preset') or '自定义'}`")
    lines.append(
        f"- 并发 / 目标 RPS / 时长：`{config.get('workers')}` / `{config.get('rps')}` / `{config.get('durationSec')}s`"
    )
    if config.get("corpSlug"):
        lines.append(f"- 定制化 slug：`{config.get('corpSlug')}`")
    if config.get("runId"):
        lines.append(f"- 运行 ID：`{config.get('runId')}`")
    lines.append(f"- Keep-Alive：`{'开启' if config.get('keepAlive') else '关闭'}`")
    lines.append(f"- 开始：{started}")
    lines.append(f"- 结束：{finished}")
    lines.append(f"- 停止原因：{stats.get('stopReason') or '—'}")
    targets = config.get("targets") or []
    if targets:
        lines.append("- 目标：")
        for t in targets:
            hot = "（定制化高频）" if t.get("hotPath") else ""
            weight = t.get("weight")
            weight_txt = f" · weight={weight}" if weight is not None else ""
            lines.append(
                f"  - {t.get('label')}{hot}{weight_txt} · `{t.get('method', 'GET')} {t.get('url')}`"
            )
    lines.append("")
    lines.append("## 结果概览")
    lines.append("")
    lines.append(
        f"- 成功 / 失败 / 总计：`{stats.get('requestsOk', 0)}` / `{stats.get('requestsFail', 0)}` / `{stats.get('requestsTotal', 0)}`"
    )
    lines.append(
        f"- 实际 RPS（累计） / 近 5 秒窗口 RPS：`{stats.get('achievedRps', 0)}` / `{stats.get('windowRps', 0)}`"
    )
    lines.append(
        f"- 平均 / P95 / P99 / 最大延迟：`{stats.get('avgLatencyMs', 0)}` / "
        f"`{stats.get('p95LatencyMs', 0)}` / `{stats.get('p99LatencyMs', 0)}` / "
        f"`{stats.get('maxLatencyMs', 0)}` ms"
    )
    lines.append(f"- 失败率：`{peaks.get('failRatePercent', 0)}%`")
    lines.append("")
    lines.append("## 主机资源峰值（整场，非滑动窗口）")
    lines.append("")
    lines.append("| 指标 | 峰值 |")
    lines.append("| --- | ---: |")
    lines.append(f"| CPU % | {peaks.get('cpuPercent', 0)} |")
    lines.append(f"| 内存 % | {peaks.get('memPercent', 0)} |")
    lines.append(f"| load1 | {peaks.get('load1', 0)} |")
    avail = peaks.get("memAvailableBytes")
    lines.append(
        f"| MemAvailable 最低 | {round(float(avail)/1024/1024, 1) if avail is not None else '—'} MB |"
    )
    lines.append(f"| majfault/s 峰值 | {peaks.get('majfaultPerSec', 0)} |")
    lines.append(f"| majfault 相对基线增量 | {peaks.get('majfaultDelta', 0)} |")
    lines.append(f"| PSI some 峰值 | {peaks.get('psiSome', 0)} |")
    lines.append(f"| PSI 相对基线增量 | {peaks.get('psiDelta', 0)} |")
    lines.append(f"| 流畅度风险峰值 | {peaks.get('fluency', 0)} |")
    lines.append(f"| 近 5 秒窗口 RPS 峰值 | {peaks.get('windowRps', 0)} |")
    lines.append("")
    lines.append("## 分接口表现")
    lines.append("")
    lines.append(
        "| 接口 | 次数 | 失败 | 失败率 | 平均 ms | P95 ms | 最大 ms | 类型 |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for tid, row in sorted(
        target_stats.items(), key=lambda x: (-int(x[1].get("total") or 0), x[0])
    ):
        total = int(row.get("total") or 0)
        fail = int(row.get("fail") or 0)
        kind = "定制化高频" if row.get("hotPath") else "基础"
        lines.append(
            f"| {row.get('label') or tid} | {total} | {fail} | {_pct(fail, total)}% | "
            f"{row.get('avgLatencyMs', 0)} | {row.get('p95LatencyMs', 0)} | "
            f"{row.get('maxLatencyMs', 0)} | {kind} |"
        )
    if not target_stats:
        lines.append("| — | 0 | 0 | 0% | 0 | 0 | 0 | — |")
    lines.append("")
    lines.append("## 可能导致宕机的风险")
    lines.append("")
    if downtime:
        for item in downtime:
            lines.append(f"- {item}")
    else:
        lines.append("一切正常。")
    lines.append("")
    lines.append("## 可能导致操作卡顿的风险")
    lines.append("")
    if lag:
        for item in lag:
            lines.append(f"- {item}")
    else:
        lines.append("一切正常。")
    lines.append("")
    if cleanup:
        lines.append("## 压测数据清理")
        lines.append("")
        lines.append(
            f"- 软删除答卷：`{cleanup.get('reportsDeleted', 0)}` · "
            f"删除进度：`{cleanup.get('progressDeleted', 0)}` · "
            f"清理访客账号：`{cleanup.get('accountsTouched', 0)}`"
        )
        lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append(
        "- 定制化热路径使用专用 slug/账号：真实密码校验、真实算分交卷（幂等 ClientSubmissionId），"
        "结束后按 `_loadtestRunId` 自动清理答卷/进度。"
    )
    lines.append(
        "- Swap 风险只看压测期间 **majfault/s 与 PSI 相对基线的增量**，不再因静态高 Swap 占用误报。"
    )
    lines.append(
        f"- 熔断：CPU≥{thresholds.get('cpuCriticalPct', 85)}%，"
        f"内存≥{thresholds.get('memCriticalPct', 90)}%，"
        f"MemAvailable<{round(float(thresholds.get('memAvailableStopBytes') or 2*1024**3)/1024/1024)}MB，"
        f"majfault≥{thresholds.get('majfaultCriticalPerSec', 60)}/s，"
        f"load1≥{thresholds.get('loadCritical', '—')}。"
    )
    lines.append("- 本报告由 supervisor 压测引擎在每次压测结束后自动生成（详细版）。")
    lines.append("")
    return "\n".join(lines)


def _business_flow_name(tid: str, label: str) -> str:
    key = f"{tid} {label}".lower()
    if "login" in key or "登录" in label:
        return "员工登录企业测评站"
    if "auth" in key or "登录态" in label:
        return "保持登录状态 / 检查是否已登录"
    if "progress-save" in key or "保存" in label and "进度" in label:
        return "答题过程中保存进度"
    if "progress" in key or "进度" in label:
        return "打开/继续未完成的测评进度"
    if "submit" in key or "交卷" in label or "reports" in key:
        return "交卷并生成测评结果"
    if "site" in key or "打开企业" in label or "企业链接" in label:
        return "打开企业测评首页 / 查看可测量表"
    return label or tid


def _severity_ms(ms: float) -> str:
    if ms < 200:
        return "几乎无感"
    if ms < 500:
        return "偶有等待感"
    if ms < 1500:
        return "明显变慢，用户会觉得卡"
    if ms < 3000:
        return "很卡，许多人会以为坏了"
    return "接近或超过超时，用户大概率失败或反复刷新"


def render_brief_markdown(
    *,
    config: dict[str, Any],
    stats: dict[str, Any],
    thresholds: dict[str, Any],
    target_stats: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
    cleanup: dict[str, Any] | None = None,
) -> str:
    """Plain-language business impact report."""
    downtime = analysis.get("downtimeRisks") or []
    lag = analysis.get("lagRisks") or []
    peaks = analysis.get("peaks") or {}
    started = _fmt_ts(stats.get("startedAt"))
    finished = _fmt_ts(stats.get("finishedAt"))
    fail_rate = float(peaks.get("failRatePercent") or 0)
    avg_lat = float(stats.get("avgLatencyMs") or 0)
    p95 = float(stats.get("p95LatencyMs") or 0)
    stop = str(stats.get("stopReason") or "")
    total = int(stats.get("requestsTotal") or 0)
    fail = int(stats.get("requestsFail") or 0)
    ok = int(stats.get("requestsOk") or 0)

    lines: list[str] = []
    lines.append(f"# 压测结果说明（简要 · 业务影响）· {finished if finished != '—' else started}")
    lines.append("")
    lines.append("> 给人看的版本：尽量少讲术语，重点说明「业务会不会挂、用户会不会卡」。")
    lines.append("")
    lines.append("## 一句话结论")
    lines.append("")
    if analysis.get("allClear"):
        lines.append(
            "按本次压测强度，**没有看出明显会让业务挂掉或让用户操作很难用的风险**。"
        )
    elif downtime and lag:
        lines.append(
            "**既有「服务可能打不开 / 大量失败」的风险，也有「还能用但会很卡」的风险。**"
            "建议优先处理失败与超时，再优化慢请求。"
        )
    elif downtime:
        lines.append(
            "**更偏向「服务不可用 / 大量请求失败」一类风险**——"
            "高峰时用户可能登不进、交不了卷，或页面一直转圈后失败。"
        )
    else:
        lines.append(
            "**服务大体还能响应，但已经出现「操作变慢、体验变差」的迹象**——"
            "用户可能觉得卡、反复点、以为没保存成功。"
        )
    lines.append("")

    lines.append("## 对业务意味着什么")
    lines.append("")
    lines.append("### 1. 会不会导致业务不可用（用户完全办不成事）？")
    lines.append("")
    if not downtime:
        lines.append("- **这次看下来：没有「整站挂掉」级别的直接证据。**")
    else:
        lines.append("- **有风险。** 通俗解释如下：")
        for item in downtime:
            if "失败率" in item:
                lines.append(
                    f"  - 请求经常失败（{fail_rate}%）：用户会看到报错、白屏或「提交失败」，"
                    "等于这件事办不成。"
                )
            elif "自动停止" in item or "熔断" in item:
                if "CPU" in item:
                    lines.append(
                        "  - 机器算力被打满，保护机制已强制停压测："
                        "**同一台机器上的其他业务（含生产小程序）也可能一起变慢甚至短暂卡死。**"
                    )
                elif "majfault" in item.lower() or "换页" in item:
                    lines.append(
                        "  - 机器在疯狂「换页」读写硬盘：整机可能假死，"
                        "**不只是测评站，同机其他服务都可能受影响。**"
                    )
                elif "MemAvailable" in item or "内存" in item:
                    lines.append(
                        "  - 可用内存告急：系统可能开始杀进程或大幅变慢，"
                        "**业务中断风险上升。**"
                    )
                else:
                    lines.append(f"  - 保护性中断：{item}")
            elif "CPU" in item:
                lines.append(
                    "  - CPU 已经顶满：新请求只能排队，用户端表现为一直转圈，最后超时失败。"
                )
            elif "延迟" in item or "雪崩" in item:
                lines.append(
                    "  - 个别关键操作已经慢到接近超时：用户一刷新就会叠更多请求，"
                    "容易从「慢」变成「大面积失败」。"
                )
            else:
                lines.append(f"  - {item}")
    lines.append("")

    lines.append("### 2. 会不会造成操作卡顿（还能用，但体验很差）？")
    lines.append("")
    if not lag:
        lines.append("- **没有明显卡顿预警。**")
    else:
        lines.append(
            f"- **会。** 整体平均等待约 **{avg_lat:.0f} ms**，"
            f"大部分人感受到的慢（P95）约 **{p95:.0f} ms**（{_severity_ms(p95)}）。"
        )
        lines.append("- 可能的用户感受：")
        if avg_lat >= 500 or p95 >= 500:
            lines.append("  - 点按钮后要等很久才有反应，容易重复点击。")
        if any("换页" in x or "majfault" in x.lower() or "流畅度" in x for x in lag):
            lines.append("  - 整台服务器有点「喘不过气」，不只测评慢，同机别的功能也可能顿一下。")
        if any("CPU" in x for x in lag):
            lines.append("  - 高峰时段更容易排队，越忙越慢。")
    lines.append("")

    lines.append("### 3. 哪些业务动作可能受影响？")
    lines.append("")
    hot_rows = [
        (tid, row)
        for tid, row in target_stats.items()
        if int(row.get("total") or 0) > 0
    ]
    if not hot_rows:
        lines.append("- 本次没有足够的接口样本。")
    else:
        lines.append("| 业务动作 | 大概情况 | 对用户意味着什么 |")
        lines.append("| --- | --- | --- |")
        for tid, row in sorted(
            hot_rows, key=lambda x: (-int(x[1].get("total") or 0), x[0])
        ):
            flow = _business_flow_name(tid, str(row.get("label") or ""))
            t_total = int(row.get("total") or 0)
            t_fail = int(row.get("fail") or 0)
            t_rate = _pct(t_fail, t_total)
            t_avg = float(row.get("avgLatencyMs") or 0)
            t_p95 = float(row.get("p95LatencyMs") or 0)
            if t_rate >= 15:
                situation = f"失败偏多（{t_rate}%）"
                meaning = "很多人办不成这件事"
            elif t_p95 >= 1500 or t_avg >= 1500:
                situation = f"很慢（常见等待约 {t_p95:.0f} ms）"
                meaning = _severity_ms(t_p95)
            elif t_p95 >= 500 or t_avg >= 500:
                situation = f"偏慢（常见等待约 {t_p95:.0f} ms）"
                meaning = _severity_ms(t_p95)
            else:
                situation = f"基本正常（约 {t_avg:.0f} ms）"
                meaning = "用户通常无感"
            lines.append(f"| {flow} | {situation} | {meaning} |")
    lines.append("")

    lines.append("## 这次压测怎么停的")
    lines.append("")
    if stop.startswith("自动停止"):
        lines.append(
            f"- 不是人为点停，而是**保护机制自动刹了车**：{stop}"
        )
        lines.append(
            "- 含义：再压下去可能伤及同机真实业务，所以报告里的「风险」要当真看。"
        )
    elif "时长" in stop or stop == "已达设定时长":
        lines.append("- 按计划跑完了设定时长。")
    elif "手动" in stop:
        lines.append("- 人工手动停止。")
    else:
        lines.append(f"- {stop or '—'}")
    lines.append("")

    lines.append("## 建议下一步（人话）")
    lines.append("")
    if analysis.get("allClear"):
        lines.append("- 可以按当前容量规划继续观察；若业务量还会明显上涨，再做一轮更高强度压测。")
    else:
        if fail_rate >= 5 or any("失败率" in x for x in downtime):
            lines.append(
                "- **先保证「办得成」**：优先查登录、保存进度、交卷失败原因，"
                "比继续加流量更重要。"
            )
        if any("登录" in _business_flow_name(t, str(r.get("label") or ""))
               or "login" in t
               for t, r in target_stats.items()
               if float(r.get("avgLatencyMs") or 0) >= 500):
            lines.append(
                "- **登录慢会拖累整站**：人一多，先卡在登录，后面答题/交卷也会跟着堵。"
            )
        if any("CPU" in x or "majfault" in x.lower() or "换页" in x for x in downtime + lag):
            lines.append(
                "- **机器已经吃紧**：同一台机器上的生产小程序也可能被拖慢；"
                "高峰前避免再叠加重压测，并评估是否加资源或减负。"
            )
        if lag and not downtime:
            lines.append(
                "- 目前更像「能用但难受」：可先优化最慢的那几个业务动作，"
                "避免用户重复提交造成更大压力。"
            )
        lines.append("- 需要数字与分接口明细时，请下载同一次的 **详细版** 报告。")
    lines.append("")

    lines.append("## 附：几个关键数字")
    lines.append("")
    lines.append(f"- 环境：`{config.get('env') or 'test'}`（压测目标，不是随便扫全网）")
    lines.append(
        f"- 模拟强度：约 {config.get('workers')} 人同时操作，目标每秒 {config.get('rps')} 次请求，计划 {config.get('durationSec')} 秒"
    )
    lines.append(f"- 实际完成：成功 {ok}，失败 {fail}，合计 {total}；失败率 {fail_rate}%")
    lines.append(
        f"- 等待时间：平均 {avg_lat:.0f} ms，大多数人（P95）{p95:.0f} ms，最长 {float(stats.get('maxLatencyMs') or 0):.0f} ms"
    )
    lines.append(f"- 开始 / 结束：{started} → {finished}")
    if cleanup:
        lines.append(
            f"- 压测垃圾已清理：答卷软删 {cleanup.get('reportsDeleted', 0)}，"
            f"进度删 {cleanup.get('progressDeleted', 0)} "
            "（避免污染正式业务数据）"
        )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("如需技术细节（熔断阈值、主机指标、接口 URL），请查看同一次压测的 **详细版**。")
    lines.append("")
    return "\n".join(lines)


def write_report(
    *,
    config: dict[str, Any],
    stats: dict[str, Any],
    thresholds: dict[str, Any],
    target_stats: dict[str, dict[str, Any]],
    peaks: dict[str, Any],
    baseline: dict[str, Any] | None = None,
    cleanup: dict[str, Any] | None = None,
    report_dir: Path | None = None,
) -> dict[str, Any]:
    analysis = analyze_risks(
        config=config,
        stats=stats,
        thresholds=thresholds,
        target_stats=target_stats,
        peaks=peaks,
        baseline=baseline,
    )
    detail_md = render_markdown(
        config=config,
        stats=stats,
        thresholds=thresholds,
        target_stats=target_stats,
        analysis=analysis,
        cleanup=cleanup,
    )
    brief_md = render_brief_markdown(
        config=config,
        stats=stats,
        thresholds=thresholds,
        target_stats=target_stats,
        analysis=analysis,
        cleanup=cleanup,
    )
    directory = report_dir or default_report_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    verdict = "ok" if analysis.get("allClear") else "risk"
    base = f"loadtest-{stamp}-{verdict}"
    detail_name = f"{base}-detail.md"
    brief_name = f"{base}-brief.md"
    detail_path = directory / detail_name
    brief_path = directory / brief_name
    detail_path.write_text(detail_md, encoding="utf-8")
    brief_path.write_text(brief_md, encoding="utf-8")
    created = datetime.now(CST).isoformat()
    return {
        "id": base,
        "filename": detail_name,
        "detailFilename": detail_name,
        "briefFilename": brief_name,
        "path": str(detail_path),
        "briefPath": str(brief_path),
        "dir": str(directory),
        "verdict": verdict,
        "allClear": bool(analysis.get("allClear")),
        "downtimeRisks": analysis.get("downtimeRisks") or [],
        "lagRisks": analysis.get("lagRisks") or [],
        "peaks": analysis.get("peaks") or {},
        "markdown": detail_md,
        "briefMarkdown": brief_md,
        "createdAt": created,
        "cleanup": cleanup or {},
    }


def save_uploaded_session_report(
    *,
    detail_markdown: str,
    brief_markdown: str,
    verdict: str,
    report_dir: Path | None = None,
) -> dict[str, Any]:
    """Store a report produced by the off-box session runner."""
    text_detail = (detail_markdown or "").strip()
    text_brief = (brief_markdown or "").strip()
    if not text_detail or not text_brief:
        raise ValueError("缺少详细版或简要版正文")
    if len(text_detail) > 180_000 or len(text_brief) > 180_000:
        raise ValueError("报告正文过长")
    if verdict not in {"ok", "risk"}:
        raise ValueError("verdict 只能是 ok 或 risk")
    directory = report_dir or default_report_dir()
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(CST)
    base = ""
    for offset in range(6):
        stamp = (now + timedelta(seconds=offset)).strftime("%Y%m%d-%H%M%S")
        candidate = f"loadtest-{stamp}-{verdict}"
        if not (directory / f"{candidate}-detail.md").exists() and not (
            directory / f"{candidate}-brief.md"
        ).exists():
            base = candidate
            break
    if not base:
        raise ValueError("报告文件名冲突，请稍后重试")
    detail_name = f"{base}-detail.md"
    brief_name = f"{base}-brief.md"
    detail_path = directory / detail_name
    brief_path = directory / brief_name
    detail_path.write_text(text_detail if text_detail.endswith("\n") else text_detail + "\n", encoding="utf-8")
    brief_path.write_text(text_brief if text_brief.endswith("\n") else text_brief + "\n", encoding="utf-8")
    return {
        "id": base,
        "filename": detail_name,
        "detailFilename": detail_name,
        "briefFilename": brief_name,
        "verdict": verdict,
        "createdAt": datetime.now(CST).isoformat(),
    }


def resolve_report_path(filename: str, report_dir: Path | None = None) -> Path:
    if not _SAFE_NAME.match(filename or ""):
        raise FileNotFoundError("报告不存在")
    directory = report_dir or default_report_dir()
    path = directory / filename
    if not path.is_file():
        raise FileNotFoundError("报告不存在")
    return path


def _kind_of(name: str) -> str:
    if name.endswith("-brief.md"):
        return "brief"
    if name.endswith("-detail.md"):
        return "detail"
    return "detail"


def list_reports(limit: int = 30, report_dir: Path | None = None) -> list[dict[str, Any]]:
    directory = report_dir or default_report_dir()
    if not directory.is_dir():
        return []
    grouped: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("loadtest-*.md"), reverse=True):
        match = _BASE_NAME.match(path.name)
        if not match:
            continue
        base = match.group(1)
        verdict = match.group(2)
        kind = _kind_of(path.name)
        try:
            st = path.stat()
        except OSError:
            continue
        row = grouped.get(base)
        if row is None:
            row = {
                "id": base,
                "filename": path.name,
                "detailFilename": None,
                "briefFilename": None,
                "verdict": verdict,
                "sizeBytes": st.st_size,
                "mtime": st.st_mtime,
            }
            grouped[base] = row
        if kind == "brief":
            row["briefFilename"] = path.name
        else:
            row["detailFilename"] = path.name
            row["filename"] = path.name
            row["sizeBytes"] = st.st_size
            row["mtime"] = max(float(row.get("mtime") or 0), st.st_mtime)
        row["mtime"] = max(float(row.get("mtime") or 0), st.st_mtime)

    items = sorted(grouped.values(), key=lambda x: float(x.get("mtime") or 0), reverse=True)
    for row in items:
        if not row.get("detailFilename") and row.get("filename"):
            row["detailFilename"] = row["filename"]
        if not row.get("filename"):
            row["filename"] = row.get("detailFilename") or row.get("briefFilename")
    return items[:limit]


def read_report(filename: str, report_dir: Path | None = None) -> dict[str, Any]:
    path = resolve_report_path(filename, report_dir=report_dir)
    kind = _kind_of(filename)
    match = _BASE_NAME.match(filename)
    base = match.group(1) if match else filename.rsplit(".", 1)[0]
    verdict = "ok" if "-ok" in filename else "risk"
    directory = path.parent
    detail_name = f"{base}-detail.md"
    brief_name = f"{base}-brief.md"
    legacy = f"{base}.md"
    detail_file = detail_name if (directory / detail_name).is_file() else (
        legacy if (directory / legacy).is_file() else None
    )
    brief_file = brief_name if (directory / brief_name).is_file() else None
    return {
        "id": base,
        "filename": filename,
        "kind": kind,
        "path": str(path),
        "markdown": path.read_text(encoding="utf-8"),
        "verdict": verdict,
        "detailFilename": detail_file,
        "briefFilename": brief_file,
        "downloadPath": f"/api/loadtest/reports/{filename}/download",
    }
