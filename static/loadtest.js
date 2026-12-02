const TOKEN_KEY = "supervisor_token";
const POLL_MS = 1000;
let generatorEnabled = false;

const els = {
  tokenInput: document.getElementById("tokenInput"),
  saveTokenBtn: document.getElementById("saveTokenBtn"),
  lastUpdated: document.getElementById("lastUpdated"),
  errorBanner: document.getElementById("errorBanner"),
  liveSummary: document.getElementById("liveSummary"),
  fluencyPanel: document.getElementById("fluencyPanel"),
  guardHint: document.getElementById("guardHint"),
  targetList: document.getElementById("targetList"),
  presetRow: document.getElementById("presetRow"),
  workersInput: document.getElementById("workersInput"),
  rpsInput: document.getElementById("rpsInput"),
  durationInput: document.getElementById("durationInput"),
  limitsHint: document.getElementById("limitsHint"),
  scaleCatalogHint: document.getElementById("scaleCatalogHint"),
  startBtn: document.getElementById("startBtn"),
  stopBtn: document.getElementById("stopBtn"),
  onboxForm: document.getElementById("onboxForm"),
  provisionAccountsInput: document.getElementById("provisionAccountsInput"),
  provisionBtn: document.getElementById("provisionBtn"),
  provisionResult: document.getElementById("provisionResult"),
  cleanupRunSelect: document.getElementById("cleanupRunSelect"),
  cleanupBtn: document.getElementById("cleanupBtn"),
  runSummary: document.getElementById("runSummary"),
  stopReason: document.getElementById("stopReason"),
  latestReportBox: document.getElementById("latestReportBox"),
  statusCountsBody: document.getElementById("statusCountsBody"),
  reportsBody: document.getElementById("reportsBody"),
  reportPreview: document.getElementById("reportPreview"),
  refreshReportsBtn: document.getElementById("refreshReportsBtn"),
  reportTabBrief: document.getElementById("reportTabBrief"),
  reportTabDetail: document.getElementById("reportTabDetail"),
  downloadBriefBtn: document.getElementById("downloadBriefBtn"),
  downloadDetailBtn: document.getElementById("downloadDetailBtn"),
  chartCpuMem: document.getElementById("chartCpuMem"),
  chartLoadAvg: document.getElementById("chartLoadAvg"),
  chartNet: document.getElementById("chartNet"),
  chartSwap: document.getElementById("chartSwap"),
  chartSessionLatency: document.getElementById("chartSessionLatency"),
  chartSessionRate: document.getElementById("chartSessionRate"),
  localUrlInput: document.getElementById("localUrlInput"),
  localStatusHint: document.getElementById("localStatusHint"),
  sessionCountInput: document.getElementById("sessionCountInput"),
  sessionAccountsInput: document.getElementById("sessionAccountsInput"),
  sessionDurationInput: document.getElementById("sessionDurationInput"),
  sessionSweepLevelsInput: document.getElementById("sessionSweepLevelsInput"),
  sessionSweepSettleInput: document.getElementById("sessionSweepSettleInput"),
  sessionStartBtn: document.getElementById("sessionStartBtn"),
  sessionSweepStartBtn: document.getElementById("sessionSweepStartBtn"),
  sessionStopBtn: document.getElementById("sessionStopBtn"),
  sweepLevelsInput: document.getElementById("sweepLevelsInput"),
  sweepDurationInput: document.getElementById("sweepDurationInput"),
  sweepRpsFactorInput: document.getElementById("sweepRpsFactorInput"),
  sweepBackendWorkersInput: document.getElementById("sweepBackendWorkersInput"),
  startSweepBtn: document.getElementById("startSweepBtn"),
  stopSweepBtn: document.getElementById("stopSweepBtn"),
  refreshSweepBtn: document.getElementById("refreshSweepBtn"),
  sweepStatusHint: document.getElementById("sweepStatusHint"),
  sweepSummary: document.getElementById("sweepSummary"),
  sweepStepsBody: document.getElementById("sweepStepsBody"),
  sweepHistoryBody: document.getElementById("sweepHistoryBody"),
  chartSweepSuccess: document.getElementById("chartSweepSuccess"),
  chartSweepLatency: document.getElementById("chartSweepLatency"),
  sweepSuccessLegend: document.getElementById("sweepSuccessLegend"),
  sweepLatencyLegend: document.getElementById("sweepLatencyLegend"),
  sweepSeriesFilter: document.getElementById("sweepSeriesFilter"),
};

let meta = null;
let thresholds = {};
let selectedTargets = new Set();
let history = [];
let loadHistory = [];
let sessionHistory = [];
let sessionLive = null;
let sessionWasSweepRunning = false;
let cleanupPinned = false;
let openRunsAt = 0;
let lastReportName = "";
let activeReport = { id: "", detailFilename: "", briefFilename: "", kind: "brief" };
let sweepChartDoc = null;
let sweepCompareDocs = [];
let sweepSeriesFilter = "overall";
const SWEEP_COLORS = ["#3d8bfd", "#3ecf8e", "#f5a623", "#a78bfa", "#f472b6", "#22d3ee", "#fb7185", "#fbbf24"];

function formatWorkersLabel(doc) {
  if (doc && doc.backendWorkers != null && doc.backendWorkers !== "") {
    return `workers=${doc.backendWorkers}`;
  }
  const label = String((doc && doc.label) || "");
  const m = label.match(/workers\s*=\s*(\d+)/i) || label.match(/\bbw\s*[=:]?\s*(\d+)/i);
  if (m) return `workers=${m[1]}`;
  return label || (doc && doc.id) || "sweep";
}

function shortTargetLabel(label, tid) {
  const raw = String(label || tid || "");
  return raw
    .replace(/^定制化\s*·\s*/, "")
    .replace(/^定制化\s*/, "")
    .trim() || tid || "接口";
}

function clampSuccessPct(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(100, n));
}

function renderHtmlLegend(el, series) {
  if (!el) return;
  el.innerHTML = (series || [])
    .map(
      (s) => `
    <span class="legend-item" title="${s.label}">
      <span class="legend-swatch${s.dashed ? " dashed" : ""}" style="background:${s.dashed ? "transparent" : s.color};color:${s.color};${s.dashed ? "" : ""}"></span>
      <span>${s.label}</span>
    </span>`
    )
    .join("");
}

function getToken() {
  return (els.tokenInput.value || localStorage.getItem(TOKEN_KEY) || "").trim();
}

function formatBytes(bytes, { perSecond = false } = {}) {
  if (!Number.isFinite(bytes) || bytes <= 0) return perSecond ? "0 B/s" : "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const suffix = perSecond ? "/s" : "";
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}${suffix}`;
}

function formatApiError(data, status) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg || JSON.stringify(item)).join("; ");
  }
  return (data && data.error) || `HTTP ${status}`;
}

async function apiFetch(path, options = {}) {
  const token = getToken();
  const headers = {
    ...(options.headers || {}),
    ...(token ? { "X-Supervisor-Token": token } : {}),
  };
  let body = options.body;
  if (body && typeof body === "object" && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const res = await fetch(path, { ...options, headers, body });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(formatApiError(data, res.status));
  return data;
}

function showError(message) {
  els.errorBanner.textContent = message;
  els.errorBanner.classList.remove("hidden");
}

function clearError() {
  els.errorBanner.textContent = "";
  els.errorBanner.classList.add("hidden");
}

function metric(label, value, sub = "", tone = "") {
  const toneClass = tone ? ` metric-${tone}` : "";
  return `
    <div class="metric${toneClass}">
      <div class="metric-label">${label}</div>
      <div class="metric-value">${value}</div>
      ${sub ? `<div class="metric-sub">${sub}</div>` : ""}
    </div>`;
}

function fluencyTone(level) {
  if (level === "critical") return "danger";
  if (level === "elevated") return "warn";
  if (level === "mild") return "warn";
  return "";
}

function clearCanvas(canvas) {
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const cssW = canvas.clientWidth || canvas.width;
  const cssH = canvas.clientHeight || canvas.height;
  if (canvas.width !== Math.floor(cssW * dpr) || canvas.height !== Math.floor(cssH * dpr)) {
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);
  return { ctx, width: cssW, height: cssH };
}

function drawMultiLine(canvas, series, { yLabel = "", maxPoints = 120, thresholds: lines = [] } = {}) {
  const { ctx, width, height } = clearCanvas(canvas);
  const padL = 48;
  const padR = 12;
  const padT = 14;
  const padB = 28;
  const w = width - padL - padR;
  const h = height - padT - padB;

  ctx.strokeStyle = "#2a3441";
  ctx.beginPath();
  ctx.moveTo(padL, padT);
  ctx.lineTo(padL, padT + h);
  ctx.lineTo(padL + w, padT + h);
  ctx.stroke();

  const lengths = series.map((s) => (s.points || []).length);
  const n = Math.min(maxPoints, Math.max(0, ...lengths));
  if (!n) {
    ctx.fillStyle = "#8b98a8";
    ctx.font = "13px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("等待数据…", width / 2, height / 2);
    return;
  }

  let yMax = 1;
  for (const s of series) {
    const pts = (s.points || []).slice(-n);
    for (const v of pts) {
      if (Number.isFinite(v) && v > yMax) yMax = v;
    }
  }
  for (const line of lines) {
    const v = Number(line.value);
    if (Number.isFinite(v) && v > yMax) yMax = v;
  }
  if (yMax <= 1) yMax = 1;
  yMax *= 1.12;

  // Threshold lines (draw under series)
  lines.forEach((line) => {
    const v = Number(line.value);
    if (!Number.isFinite(v) || v < 0) return;
    const y = padT + h - (v / yMax) * h;
    ctx.beginPath();
    ctx.strokeStyle = line.color || "#ff4d4f";
    ctx.lineWidth = line.critical ? 1.6 : 1.2;
    if (line.dashed !== false && !line.critical) {
      ctx.setLineDash([6, 4]);
    } else if (line.dashed) {
      ctx.setLineDash([6, 4]);
    } else {
      ctx.setLineDash(line.critical ? [] : [6, 4]);
    }
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + w, y);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = line.color || "#ff4d4f";
    ctx.font = "10px sans-serif";
    ctx.textAlign = "left";
    const label = line.label || String(v);
    ctx.fillText(label, padL + 4, Math.max(padT + 10, y - 3));
  });

  ctx.fillStyle = "#8b98a8";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "right";
  ctx.fillText(String(Math.round(yMax * 10) / 10), padL - 6, padT + 10);
  ctx.fillText("0", padL - 6, padT + h);
  if (yLabel) {
    ctx.save();
    ctx.translate(12, padT + h / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = "center";
    ctx.fillText(yLabel, 0, 0);
    ctx.restore();
  }

  series.forEach((s) => {
    const pts = (s.points || []).slice(-n);
    if (pts.length < 2) return;
    ctx.beginPath();
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    pts.forEach((v, i) => {
      const x = padL + (i / (n - 1)) * w;
      const y = padT + h - (Math.max(0, Number(v) || 0) / yMax) * h;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  });

  // legend
  let lx = padL;
  const ly = height - 10;
  ctx.font = "11px sans-serif";
  ctx.textAlign = "left";
  series.forEach((s) => {
    ctx.fillStyle = s.color;
    ctx.fillRect(lx, ly - 8, 10, 3);
    ctx.fillStyle = "#8b98a8";
    ctx.fillText(s.label, lx + 14, ly);
    lx += ctx.measureText(s.label).width + 36;
  });
}

function isFuseStopReason(reason) {
  return String(reason || "").startsWith("自动停止");
}

function fuseFromSweepDoc(doc) {
  const chartFuse = doc && doc.chart && doc.chart.fuse;
  if (chartFuse && chartFuse.concurrency != null) return chartFuse;
  const steps = (doc && doc.steps) || [];
  const hit = steps.find((s) => isFuseStopReason(s.stopReason));
  if (!hit) return null;
  const elapsed = Number(hit.elapsedSec) || 0;
  const timeTxt = elapsed >= 10 ? `${Math.round(elapsed)}s` : `${elapsed.toFixed(1)}s`;
  let short = String(hit.stopReason || "").replace(/^自动停止：/, "");
  short = short.split(/[：\s]/)[0] || "熔断";
  short = short.slice(0, 18);
  return {
    concurrency: hit.concurrency,
    elapsedSec: elapsed,
    stopReason: hit.stopReason,
    label: `✕ ${timeTxt} · ${short}`,
    successRate: hit.successRate,
    avgLatencyMs: hit.avgLatencyMs,
    p95LatencyMs: hit.p95LatencyMs,
    byTarget: hit.byTarget || {},
  };
}

function ensureSweepChartTooltip(canvas) {
  const host = canvas.parentElement || document.body;
  if (getComputedStyle(host).position === "static") {
    host.style.position = "relative";
  }
  let tip = host.querySelector(".sweep-chart-tooltip");
  if (!tip) {
    tip = document.createElement("div");
    tip.className = "sweep-chart-tooltip hidden";
    tip.setAttribute("role", "tooltip");
    host.appendChild(tip);
  }
  return tip;
}

function formatSweepPointValue(y, yLabel) {
  const n = Number(y);
  if (!Number.isFinite(n)) return "—";
  const label = String(yLabel || "");
  if (label.includes("%") || /成功/.test(label)) {
    return `${Math.round(n * 100) / 100}%`;
  }
  if (/ms/i.test(label) || label === "") {
    return `${Math.round(n * 10) / 10} ms`;
  }
  return String(Math.round(n * 100) / 100);
}

/** Line chart with categorical X (concurrency people). points: [{x,y}, ...] */
function drawXYLine(
  canvas,
  series,
  { yLabel = "", xLabel = "人数", yMaxHint = null, yMaxFixed = null, legendEl = null } = {}
) {
  const { ctx, width, height } = clearCanvas(canvas);
  const hasFuse = series.some((s) => (s.fuseMarkers || []).length);
  const padL = 52;
  const padR = 14;
  const padT = hasFuse ? 28 : 16;
  const padB = 28;
  const w = width - padL - padR;
  const h = height - padT - padB;
  const hitPoints = [];
  const tip = ensureSweepChartTooltip(canvas);

  ctx.strokeStyle = "#2a3441";
  ctx.beginPath();
  ctx.moveTo(padL, padT);
  ctx.lineTo(padL, padT + h);
  ctx.lineTo(padL + w, padT + h);
  ctx.stroke();

  const allX = new Set();
  for (const s of series) {
    (s.points || []).forEach((p) => allX.add(Number(p.x)));
    (s.fuseMarkers || []).forEach((m) => allX.add(Number(m.x)));
  }
  const xs = [...allX].filter((n) => Number.isFinite(n)).sort((a, b) => a - b);
  if (!xs.length) {
    ctx.fillStyle = "#8b98a8";
    ctx.font = "13px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("完成至少一档扫档后显示折线", width / 2, height / 2);
    renderHtmlLegend(legendEl, []);
    tip.classList.add("hidden");
    canvas.onmousemove = null;
    canvas.onmouseleave = null;
    canvas.style.cursor = "";
    return;
  }

  let yMax;
  if (yMaxFixed != null && Number.isFinite(Number(yMaxFixed))) {
    // Fixed domain (e.g. success rate 0–100). Do NOT pad above the cap.
    yMax = Number(yMaxFixed);
  } else {
    yMax = yMaxHint != null ? Number(yMaxHint) : 1;
    for (const s of series) {
      for (const p of s.points || []) {
        if (Number.isFinite(p.y) && p.y > yMax) yMax = p.y;
      }
      for (const m of s.fuseMarkers || []) {
        if (Number.isFinite(m.y) && m.y > yMax) yMax = m.y;
      }
    }
    if (yMax <= 0) yMax = 1;
    yMax *= 1.12;
  }

  const xPos = (x) => {
    if (xs.length === 1) return padL + w / 2;
    const i = xs.findIndex((v) => Number(v) === Number(x));
    if (i < 0) return padL;
    return padL + (i / (xs.length - 1)) * w;
  };
  const yPos = (y) => padT + h - (Math.max(0, Number(y) || 0) / yMax) * h;

  ctx.fillStyle = "#8b98a8";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "right";
  ctx.fillText(String(Math.round(yMax * 10) / 10), padL - 6, padT + 10);
  ctx.fillText("0", padL - 6, padT + h);
  if (yLabel) {
    ctx.save();
    ctx.translate(14, padT + h / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = "center";
    ctx.fillText(yLabel, 0, 0);
    ctx.restore();
  }
  ctx.textAlign = "center";
  xs.forEach((x) => {
    const px = xPos(x);
    ctx.fillStyle = "#8b98a8";
    ctx.fillText(String(x), px, padT + h + 14);
    ctx.strokeStyle = "#1c2430";
    ctx.beginPath();
    ctx.moveTo(px, padT + h);
    ctx.lineTo(px, padT + h + 4);
    ctx.stroke();
  });
  ctx.fillText(xLabel, padL + w / 2, height - 4);

  series.forEach((s) => {
    const pts = (s.points || [])
      .map((p) => ({ x: Number(p.x), y: Number(p.y) }))
      .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y))
      .sort((a, b) => a.x - b.x);
    if (pts.length >= 1) {
      ctx.beginPath();
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.dashed ? 1.8 : 2.4;
      if (s.dashed) ctx.setLineDash([5, 4]);
      else ctx.setLineDash([]);
      pts.forEach((p, i) => {
        const x = xPos(p.x);
        const y = yPos(p.y);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.setLineDash([]);
      pts.forEach((p) => {
        const px = xPos(p.x);
        const py = yPos(p.y);
        ctx.fillStyle = s.color;
        ctx.beginPath();
        ctx.arc(px, py, 3.5, 0, Math.PI * 2);
        ctx.fill();
        hitPoints.push({
          px,
          py,
          seriesLabel: s.label,
          color: s.color,
          x: p.x,
          y: p.y,
          kind: "point",
        });
      });
    }

    // Fuse markers: same series color; X + elapsed-time label (not on the line).
    (s.fuseMarkers || []).forEach((m, mi) => {
      const x = Number(m.x);
      const y = Number(m.y);
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      const px = xPos(x);
      const py = yPos(y);
      const size = 6;
      const color = s.color || "#8b98a8";
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.moveTo(px - size, py - size);
      ctx.lineTo(px + size, py + size);
      ctx.moveTo(px + size, py - size);
      ctx.lineTo(px - size, py + size);
      ctx.stroke();
      const label = m.label || "✕ 熔断";
      ctx.fillStyle = color;
      ctx.font = "11px sans-serif";
      ctx.textAlign = "center";
      // Stagger stacked labels when multiple series fuse at same X.
      const labelY = Math.max(padT + 10, py - 12 - mi * 12);
      ctx.fillText(label, px, labelY);
      hitPoints.push({
        px,
        py,
        seriesLabel: s.label,
        color,
        x,
        y,
        kind: "fuse",
        fuseLabel: label,
      });
    });
  });

  renderHtmlLegend(legendEl, series);

  const hitRadius = 10;
  canvas.onmousemove = (event) => {
    const rect = canvas.getBoundingClientRect();
    const mx = ((event.clientX - rect.left) / rect.width) * width;
    const my = ((event.clientY - rect.top) / rect.height) * height;
    let best = null;
    let bestDist = hitRadius;
    for (const hp of hitPoints) {
      const d = Math.hypot(hp.px - mx, hp.py - my);
      if (d <= bestDist) {
        best = hp;
        bestDist = d;
      }
    }
    if (!best) {
      tip.classList.add("hidden");
      canvas.style.cursor = "";
      return;
    }
    canvas.style.cursor = "pointer";
    const valueTxt = formatSweepPointValue(best.y, yLabel);
    const fuseLine =
      best.kind === "fuse" && best.fuseLabel
        ? `<div class="sweep-tip-sub">${best.fuseLabel}</div>`
        : "";
    tip.innerHTML = `
      <div class="sweep-tip-title"><span class="sweep-tip-swatch" style="background:${best.color}"></span>${best.seriesLabel}</div>
      <div class="sweep-tip-row"><span>人数</span><strong>${best.x}</strong></div>
      <div class="sweep-tip-row"><span>${yLabel || "数值"}</span><strong>${valueTxt}</strong></div>
      ${fuseLine}`;
    tip.classList.remove("hidden");
    const tipW = tip.offsetWidth || 140;
    const tipH = tip.offsetHeight || 60;
    let left = event.clientX - rect.left + 12;
    let top = event.clientY - rect.top - tipH - 8;
    if (left + tipW > rect.width - 4) left = Math.max(4, rect.width - tipW - 4);
    if (top < 4) top = event.clientY - rect.top + 16;
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  };
  canvas.onmouseleave = () => {
    tip.classList.add("hidden");
    canvas.style.cursor = "";
  };
}

function parseSweepLevels(text, maxN = 80) {
  const seen = new Set();
  const out = [];
  for (const part of String(text || "").split(/[,，\s]+/)) {
    const n = Number(part.trim());
    if (!Number.isFinite(n) || n < 1) continue;
    const v = Math.min(maxN, Math.round(n));
    if (seen.has(v)) continue;
    seen.add(v);
    out.push(v);
  }
  return out;
}

function renderSweep(sweep) {
  if (!els.sweepStatusHint) return;
  const active = Boolean(sweep && sweep.active);
  if (els.startSweepBtn) els.startSweepBtn.disabled = !generatorEnabled || active;
  if (els.stopSweepBtn) els.stopSweepBtn.disabled = !active;
  const cur = sweep && sweep.currentConcurrency != null ? `当前档 ${sweep.currentConcurrency} 人` : "";
  const bw = sweep && sweep.backendWorkers != null ? ` · workers=${sweep.backendWorkers}` : "";
  els.sweepStatusHint.textContent = active
    ? `扫档进行中${bw} · ${cur}`
    : sweep && sweep.status
      ? `最近扫档：${sweep.status}${bw}`
      : generatorEnabled
        ? "空闲：可开始连续扫档"
        : "服务器 on-box 扫档已关闭。请用上方本机 session-load「开始扫档」，或命令行 --sweep。";

  const steps = (sweep && sweep.steps) || [];
  if (els.sweepSummary) {
    const last = steps[steps.length - 1];
    els.sweepSummary.innerHTML = last
      ? [
          metric("已完成档位数", String(steps.length)),
          metric("最近档人数", String(last.concurrency)),
          metric("最近成功率", `${last.successRate}%`),
          metric("最近 P95", `${last.p95LatencyMs} ms`),
        ].join("")
      : metric("扫档结果", "尚未完成任何档位");
  }
  if (els.sweepStepsBody) {
    els.sweepStepsBody.innerHTML =
      steps
        .map(
          (s) => `
      <tr>
        <td>${s.concurrency}</td>
        <td>${s.successRate}%</td>
        <td>${s.avgLatencyMs}</td>
        <td>${s.p95LatencyMs}</td>
        <td class="mono">${s.stopReason || "—"}</td>
      </tr>`
        )
        .join("") || `<tr><td colspan="5">暂无阶梯结果</td></tr>`;
  }

  const history = (sweep && sweep.history) || [];
  if (els.sweepHistoryBody) {
    els.sweepHistoryBody.innerHTML =
      history
        .map((item) => {
          const levels = Array.isArray(item.concurrencyLevels) ? item.concurrencyLevels.join(",") : "—";
          const steps = item.stepCount != null ? `${item.stepCount} 档` : "";
          const levelTxt = levels !== "—" ? `${levels}${steps ? ` · ${steps}` : ""}` : steps || "—";
          const source = item.source === "session-load" || String(item.id || "").includes("-sess") || String(item.id || "").endsWith("-session")
            ? "session"
            : item.backendWorkers != null
              ? `workers=${item.backendWorkers}`
              : "—";
          return `
      <tr>
        <td class="mono">${item.id}</td>
        <td>${item.label || "—"}</td>
        <td>${source}</td>
        <td>${levelTxt}</td>
        <td>${item.status || "—"}</td>
        <td><button type="button" class="btn-muted" data-load-sweep="${item.id}">加载折线</button></td>
      </tr>`;
        })
        .join("") || `<tr><td colspan="6">暂无历史扫档</td></tr>`;
  }

  if (sweep && (sweep.chart || sweep.steps)) {
    sweepChartDoc = {
      id: sweep.id,
      backendWorkers: sweep.backendWorkers,
      label: sweep.label,
      chart: sweep.chart || null,
      steps: sweep.steps || [],
    };
    drawSweepCharts();
  }
}

function collectSweepTargets(docs) {
  const map = new Map();
  docs.forEach((doc) => {
    const byTarget = (doc.chart && doc.chart.byTarget) || {};
    Object.keys(byTarget).forEach((tid) => {
      if (!map.has(tid)) {
        map.set(tid, shortTargetLabel(byTarget[tid].label, tid));
      }
    });
    (doc.steps || []).forEach((step) => {
      Object.entries(step.byTarget || {}).forEach(([tid, row]) => {
        if (!map.has(tid)) map.set(tid, shortTargetLabel(row.label, tid));
      });
    });
  });
  return map;
}

function syncSweepSeriesFilter(docs) {
  const sel = els.sweepSeriesFilter;
  if (!sel) return;
  const targets = collectSweepTargets(docs);
  const prev = sweepSeriesFilter || sel.value || "overall";
  const options = [['overall', '整体']];
  [...targets.entries()]
    .sort((a, b) => a[1].localeCompare(b[1], "zh"))
    .forEach(([tid, label]) => options.push([tid, label]));
  sel.innerHTML = options
    .map(([value, text]) => `<option value="${value}">${text}</option>`)
    .join("");
  const allowed = new Set(options.map((o) => o[0]));
  sweepSeriesFilter = allowed.has(prev) ? prev : "overall";
  sel.value = sweepSeriesFilter;
}

function seriesFromSweepDoc(doc, color, filterKey) {
  const chart = doc.chart || {};
  const overall = chart.overall || {};
  const tag = formatWorkersLabel(doc);
  const key = filterKey || "overall";
  const fuse = fuseFromSweepDoc(doc);

  // Prefer backend-truncated (pre-fuse) series; fall back to truncating steps locally.
  function preFuseSteps() {
    const steps = doc.steps || [];
    const idx = steps.findIndex((s) => isFuseStopReason(s.stopReason));
    return idx >= 0 ? steps.slice(0, idx) : steps;
  }

  if (key === "overall") {
    let xs = overall.concurrency;
    let success = overall.successRate;
    let avg = overall.avgLatencyMs;
    let p95 = overall.p95LatencyMs;
    if (!xs || !xs.length) {
      const steps = preFuseSteps();
      xs = steps.map((s) => s.concurrency);
      success = steps.map((s) => s.successRate);
      avg = steps.map((s) => s.avgLatencyMs);
      p95 = steps.map((s) => s.p95LatencyMs);
    }
    const successFuse = fuse
      ? [{ x: fuse.concurrency, y: clampSuccessPct(fuse.successRate), label: fuse.label }]
      : [];
    const avgFuse = fuse
      ? [{ x: fuse.concurrency, y: Number(fuse.avgLatencyMs) || 0, label: fuse.label }]
      : [];
    const p95Fuse = fuse
      ? [{ x: fuse.concurrency, y: Number(fuse.p95LatencyMs) || 0, label: fuse.label }]
      : [];
    return {
      successSeries: [
        {
          label: `${tag} · 整体`,
          color,
          points: xs.map((x, i) => ({ x, y: clampSuccessPct(success[i]) })),
          fuseMarkers: successFuse,
        },
      ],
      latencySeries: [
        {
          label: `${tag} · 平均`,
          color,
          points: xs.map((x, i) => ({ x, y: avg[i] })),
          fuseMarkers: avgFuse,
        },
        {
          label: `${tag} · P95`,
          color,
          dashed: true,
          points: xs.map((x, i) => ({ x, y: p95[i] })),
          fuseMarkers: p95Fuse,
        },
      ],
    };
  }

  const row = (chart.byTarget && chart.byTarget[key]) || null;
  let xs;
  let success;
  let avg;
  let p95;
  let targetName;
  if (row) {
    xs = row.concurrency || [];
    success = row.successRate || [];
    avg = row.avgLatencyMs || [];
    p95 = row.p95LatencyMs || [];
    targetName = shortTargetLabel(row.label, key);
  } else {
    xs = [];
    success = [];
    avg = [];
    p95 = [];
    targetName = key;
    preFuseSteps().forEach((step) => {
      const t = (step.byTarget || {})[key];
      if (!t) return;
      xs.push(step.concurrency);
      success.push(t.successRate);
      avg.push(t.avgLatencyMs);
      p95.push(t.p95LatencyMs);
      targetName = shortTargetLabel(t.label, key);
    });
  }
  const tFuse = fuse && fuse.byTarget && fuse.byTarget[key] ? fuse.byTarget[key] : null;
  const successFuse =
    fuse && tFuse
      ? [{ x: fuse.concurrency, y: clampSuccessPct(tFuse.successRate), label: fuse.label }]
      : fuse
        ? [{ x: fuse.concurrency, y: clampSuccessPct(fuse.successRate), label: fuse.label }]
        : [];
  const avgFuse =
    fuse && tFuse
      ? [{ x: fuse.concurrency, y: Number(tFuse.avgLatencyMs) || 0, label: fuse.label }]
      : fuse
        ? [{ x: fuse.concurrency, y: Number(fuse.avgLatencyMs) || 0, label: fuse.label }]
        : [];
  const p95Fuse =
    fuse && tFuse
      ? [{ x: fuse.concurrency, y: Number(tFuse.p95LatencyMs) || 0, label: fuse.label }]
      : fuse
        ? [{ x: fuse.concurrency, y: Number(fuse.p95LatencyMs) || 0, label: fuse.label }]
        : [];
  return {
    successSeries: [
      {
        label: `${tag} · ${targetName}`,
        color,
        points: xs.map((x, i) => ({ x, y: clampSuccessPct(success[i]) })),
        fuseMarkers: successFuse,
      },
    ],
    latencySeries: [
      {
        label: `${tag} · ${targetName} · 平均`,
        color,
        points: xs.map((x, i) => ({ x, y: avg[i] })),
        fuseMarkers: avgFuse,
      },
      {
        label: `${tag} · ${targetName} · P95`,
        color,
        dashed: true,
        points: xs.map((x, i) => ({ x, y: p95[i] })),
        fuseMarkers: p95Fuse,
      },
    ],
  };
}

function drawSweepCharts() {
  if (!els.chartSweepSuccess || !els.chartSweepLatency) return;
  const docs = [];
  if (sweepCompareDocs.length) docs.push(...sweepCompareDocs);
  else if (sweepChartDoc) docs.push(sweepChartDoc);
  if (!docs.length) {
    drawXYLine(els.chartSweepSuccess, [], {
      yLabel: "成功率 %",
      yMaxFixed: 100,
      legendEl: els.sweepSuccessLegend,
    });
    drawXYLine(els.chartSweepLatency, [], { yLabel: "ms", legendEl: els.sweepLatencyLegend });
    return;
  }
  syncSweepSeriesFilter(docs);
  const filterKey = sweepSeriesFilter || "overall";
  const successSeries = [];
  const latencySeries = [];
  docs.forEach((doc, i) => {
    const built = seriesFromSweepDoc(doc, SWEEP_COLORS[i % SWEEP_COLORS.length], filterKey);
    successSeries.push(...built.successSeries);
    latencySeries.push(...built.latencySeries);
  });
  drawXYLine(els.chartSweepSuccess, successSeries, {
    yLabel: "成功率 %",
    yMaxFixed: 100,
    legendEl: els.sweepSuccessLegend,
  });
  drawXYLine(els.chartSweepLatency, latencySeries, {
    yLabel: "ms",
    legendEl: els.sweepLatencyLegend,
  });
}

async function refreshSweep() {
  try {
    const data = await apiFetch("/api/loadtest/sweep");
    renderSweep(data);
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

async function loadSweepById(id) {
  if (!id) return;
  try {
    clearError();
    const doc = await apiFetch(`/api/loadtest/sweep/${encodeURIComponent(id)}`);
    // Toggle into compare set (max 3) for multi-bw overlays.
    const existing = sweepCompareDocs.findIndex((d) => d.id === doc.id);
    if (existing >= 0) sweepCompareDocs.splice(existing, 1);
    else {
      sweepCompareDocs.push(doc);
      if (sweepCompareDocs.length > 3) sweepCompareDocs.shift();
    }
    sweepChartDoc = doc;
    renderSweep({
      ...doc,
      active: false,
      chart: doc.chart,
      steps: doc.steps || [],
      history: (await apiFetch("/api/loadtest/sweep")).history || [],
    });
    drawSweepCharts();
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

function renderTargets(targets) {
  const groups = [
    { key: "corp", title: "定制化高频（登录 / 交卷等）" },
    { key: "basic", title: "基础探活" },
  ];
  const byGroup = { corp: [], basic: [] };
  (targets || []).forEach((t) => {
    const g = t.group === "corp" ? "corp" : "basic";
    byGroup[g].push(t);
  });
  els.targetList.innerHTML = groups
    .map((g) => {
      const items = byGroup[g.key] || [];
      if (!items.length) return "";
      return `
        <div class="target-group-title">${g.title}</div>
        ${items
          .map((t) => {
            const checked = selectedTargets.has(t.id) ? "checked" : "";
            const hot = t.hotPath ? " hot-path" : "";
            return `
        <label class="target-item${hot}">
          <input type="checkbox" data-target="${t.id}" ${checked} />
          <div>
            <strong>${t.label}</strong>
            <div class="metric-sub mono">${t.method || "GET"} ${t.baseUrl}${t.path}</div>
          </div>
        </label>`;
          })
          .join("")}`;
    })
    .join("");
}

function setReportTabs(kind) {
  const briefOn = kind === "brief";
  if (els.reportTabBrief) {
    els.reportTabBrief.classList.toggle("btn-ok", briefOn);
    els.reportTabBrief.classList.toggle("btn-muted", !briefOn);
  }
  if (els.reportTabDetail) {
    els.reportTabDetail.classList.toggle("btn-ok", !briefOn);
    els.reportTabDetail.classList.toggle("btn-muted", briefOn);
  }
}

function updateDownloadButtons() {
  if (els.downloadBriefBtn) {
    els.downloadBriefBtn.disabled = !activeReport.briefFilename;
  }
  if (els.downloadDetailBtn) {
    els.downloadDetailBtn.disabled = !activeReport.detailFilename;
  }
}

function renderLatestReport(report) {
  if (!els.latestReportBox) return;
  if (!report) {
    els.latestReportBox.className = "report-box";
    els.latestReportBox.textContent = "本次结束后将自动生成详细版与简要业务影响版报告。";
    return;
  }
  if (report.error) {
    els.latestReportBox.className = "report-box report-risk";
    els.latestReportBox.textContent = report.error;
    return;
  }
  const ok = Boolean(report.allClear) || report.verdict === "ok";
  els.latestReportBox.className = `report-box ${ok ? "report-ok" : "report-risk"}`;
  const down = (report.downtimeRisks || []).length;
  const lag = (report.lagRisks || []).length;
  const summary = ok
    ? "一切正常：未发现宕机或卡顿风险。"
    : `风险摘要：宕机相关 ${down} 条，卡顿相关 ${lag} 条。`;
  const brief = report.briefFilename || "";
  const detail = report.detailFilename || report.filename || "";
  const openName = brief || detail;
  els.latestReportBox.innerHTML = `
    <div><strong>最新报告</strong> · ${report.id || report.filename || "—"}</div>
    <div>${summary}</div>
    <div class="report-inline-actions">
      ${openName ? `<button type="button" class="btn-muted" data-open-report-id="${report.id || ""}" data-open-brief="${brief}" data-open-detail="${detail}" data-open-kind="brief">查看简要版</button>` : ""}
      ${detail ? `<button type="button" class="btn-muted" data-download-report="${detail}">下载详细版</button>` : ""}
      ${brief ? `<button type="button" class="btn-muted" data-download-report="${brief}">下载简要版</button>` : ""}
    </div>`;
  if (detail || brief) {
    lastReportName = detail || brief;
    activeReport = {
      id: report.id || "",
      detailFilename: detail,
      briefFilename: brief,
      kind: brief ? "brief" : "detail",
    };
  }
}

function renderReportsList(items) {
  const rows = items || [];
  els.reportsBody.innerHTML =
    rows
      .map((item) => {
        const verdict = item.verdict === "ok" ? "一切正常" : "存在风险";
        const label = item.id || item.filename || "—";
        const brief = item.briefFilename || "";
        const detail = item.detailFilename || item.filename || "";
        return `
      <tr>
        <td class="mono">${label}</td>
        <td>${verdict}</td>
        <td class="report-row-actions">
          <button type="button" class="btn-muted" data-open-report-id="${item.id || ""}" data-open-brief="${brief}" data-open-detail="${detail}" data-open-kind="brief">简要</button>
          <button type="button" class="btn-muted" data-open-report-id="${item.id || ""}" data-open-brief="${brief}" data-open-detail="${detail}" data-open-kind="detail">详细</button>
          ${brief ? `<button type="button" class="btn-muted" data-download-report="${brief}">↓简要</button>` : ""}
          ${detail ? `<button type="button" class="btn-muted" data-download-report="${detail}">↓详细</button>` : ""}
        </td>
      </tr>`;
      })
      .join("") || `<tr><td colspan="3">暂无报告</td></tr>`;
}

async function openReportPair({ id = "", detailFilename = "", briefFilename = "", kind = "brief" } = {}) {
  const preferBrief = kind === "brief";
  const filename = preferBrief
    ? briefFilename || detailFilename
    : detailFilename || briefFilename;
  if (!filename) return;
  try {
    clearError();
    const detail = await apiFetch(`/api/loadtest/reports/${encodeURIComponent(filename)}`);
    activeReport = {
      id: id || detail.id || "",
      detailFilename: detail.detailFilename || detailFilename || "",
      briefFilename: detail.briefFilename || briefFilename || "",
      kind: detail.kind === "brief" || (preferBrief && briefFilename) ? "brief" : "detail",
    };
    if (preferBrief && activeReport.briefFilename && filename !== activeReport.briefFilename) {
      const brief = await apiFetch(
        `/api/loadtest/reports/${encodeURIComponent(activeReport.briefFilename)}`
      );
      els.reportPreview.textContent = brief.markdown || "（空报告）";
      activeReport.kind = "brief";
    } else {
      els.reportPreview.textContent = detail.markdown || "（空报告）";
    }
    lastReportName = activeReport.detailFilename || activeReport.briefFilename || filename;
    setReportTabs(activeReport.kind);
    updateDownloadButtons();
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

async function openReport(filename) {
  if (!filename) return;
  const kind = filename.endsWith("-brief.md") ? "brief" : "detail";
  await openReportPair({
    detailFilename: kind === "detail" ? filename : "",
    briefFilename: kind === "brief" ? filename : "",
    kind,
  });
}

async function downloadReport(filename) {
  if (!filename) return;
  try {
    clearError();
    const token = getToken();
    const res = await fetch(`/api/loadtest/reports/${encodeURIComponent(filename)}/download`, {
      headers: token ? { "X-Supervisor-Token": token } : {},
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(formatApiError(data, res.status));
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

async function refreshReports() {
  try {
    const data = await apiFetch("/api/loadtest/reports");
    const items = data.items || [];
    renderReportsList(items);
    if (activeReport.detailFilename || activeReport.briefFilename) {
      const match = items.find(
        (item) =>
          item.id === activeReport.id ||
          item.detailFilename === activeReport.detailFilename ||
          item.briefFilename === activeReport.briefFilename ||
          item.filename === lastReportName
      );
      if (match) {
        await openReportPair({
          id: match.id,
          detailFilename: match.detailFilename || match.filename,
          briefFilename: match.briefFilename || "",
          kind: activeReport.kind || "brief",
        });
        return;
      }
    }
    if (items[0]) {
      await openReportPair({
        id: items[0].id,
        detailFilename: items[0].detailFilename || items[0].filename,
        briefFilename: items[0].briefFilename || "",
        kind: items[0].briefFilename ? "brief" : "detail",
      });
    }
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}
function renderFluency(sample) {
  const swap = sample.swap || {};
  const impact = sample.fluencyImpact || {};
  const level = impact.level || "low";
  const tone = fluencyTone(level);
  const comps = impact.components || {};
  els.fluencyPanel.innerHTML = `
    <div class="fluency-card ${tone ? `fluency-${tone}` : ""}">
      <div class="fluency-head">
        <strong>Swap → 访问流畅度</strong>
        <span class="fluency-score">${impact.score ?? "—"}</span>
        <span class="fluency-label">${impact.label || "—"}</span>
      </div>
      <p class="fluency-detail">${impact.detail || "采集 Swap / major fault / 内存压力后评估。"}</p>
      <div class="fluency-grid">
        ${metric("Swap 占用", `${(swap.usedPercent ?? 0).toFixed(1)}%`, `${formatBytes(swap.usedBytes || 0)} / ${formatBytes(swap.totalBytes || 0)}`, swap.usedPercent >= (thresholds.swapCriticalPct || 80) ? "danger" : swap.usedPercent >= (thresholds.swapWarnPct || 50) ? "warn" : "")}
        ${metric("Major fault", `${Number(swap.majfaultPerSec || 0).toFixed(1)} /s`, "读盘缺页，直接卡线程", Number(swap.majfaultPerSec || 0) >= (thresholds.majfaultCriticalPerSec || 80) ? "danger" : Number(swap.majfaultPerSec || 0) >= (thresholds.majfaultWarnPerSec || 20) ? "warn" : "")}
        ${metric("换入 / 换出", `${Number(swap.swapInPerSec || 0).toFixed(1)} / ${Number(swap.swapOutPerSec || 0).toFixed(1)} 页/s`)}
        ${metric("内存 PSI", swap.psiSomeAvg10 != null ? `${Number(swap.psiSomeAvg10).toFixed(2)}%` : "—", "some avg10 停顿占比")}
        ${metric("分项得分", `缺页 ${comps.majfaultScore ?? "—"} · Swap ${comps.swapScore ?? "—"} · PSI ${comps.psiScore ?? "—"}`, "缺页权重最高")}
      </div>
    </div>`;
}

function drawAllCharts() {
  const th = thresholds || {};
  drawMultiLine(
    els.chartCpuMem,
    [
      { label: "CPU %", color: "#3d8bfd", points: history.map((p) => p.cpu) },
      { label: "内存 %", color: "#3ecf8e", points: history.map((p) => p.mem) },
    ],
    {
      yLabel: "%",
      thresholds: [
        { value: th.cpuWarnPct ?? 70, color: "#f5a623", label: `CPU 预警 ${th.cpuWarnPct ?? 70}%`, dashed: true },
        { value: th.cpuCriticalPct ?? 90, color: "#ff4d4f", label: `CPU 熔断 ${th.cpuCriticalPct ?? 90}%`, critical: true },
        { value: th.memWarnPct ?? 75, color: "#fadb14", label: `内存预警 ${th.memWarnPct ?? 75}%`, dashed: true },
        { value: th.memCriticalPct ?? 90, color: "#ff7875", label: `内存熔断 ${th.memCriticalPct ?? 90}%`, critical: true },
      ],
    }
  );

  drawMultiLine(
    els.chartLoadAvg,
    [{ label: "load1", color: "#f5a623", points: history.map((p) => p.load1) }],
    {
      yLabel: "load",
      thresholds: [
        { value: th.loadWarn ?? 0, color: "#f5a623", label: `预警 ${th.loadWarn ?? "—"}`, dashed: true },
        { value: th.loadCritical ?? 0, color: "#ff4d4f", label: `熔断 ${th.loadCritical ?? "—"}`, critical: true },
      ].filter((l) => Number(l.value) > 0),
    }
  );

  drawMultiLine(
    els.chartNet,
    [
      { label: "RX", color: "#22d3ee", points: history.map((p) => p.rx) },
      { label: "TX", color: "#a78bfa", points: history.map((p) => p.tx) },
    ],
    {
      yLabel: "B/s",
      thresholds: [
        { value: th.netWarnBytesPerSec ?? 50 * 1024 * 1024, color: "#f5a623", label: "预警 50MB/s", dashed: true },
        { value: th.netCriticalBytesPerSec ?? 100 * 1024 * 1024, color: "#ff4d4f", label: "危急 100MB/s", critical: true },
      ],
    }
  );

  drawMultiLine(
    els.chartSwap,
    [
      { label: "Swap %", color: "#f472b6", points: history.map((p) => p.swapPct) },
      { label: "流畅度风险", color: "#fb7185", points: history.map((p) => p.fluency) },
      { label: "majfault/s", color: "#fbbf24", points: history.map((p) => p.majfaultPerSec) },
    ],
    {
      yLabel: "",
      thresholds: [
        { value: th.swapWarnPct ?? 50, color: "#f5a623", label: `Swap 预警 ${th.swapWarnPct ?? 50}%`, dashed: true },
        { value: th.swapCriticalPct ?? 80, color: "#ff4d4f", label: `Swap 危急 ${th.swapCriticalPct ?? 80}%`, critical: true },
        { value: th.fluencyWarn ?? 40, color: "#faad14", label: `流畅度预警 ${th.fluencyWarn ?? 40}`, dashed: true },
        { value: th.fluencyCritical ?? 70, color: "#ff4d4f", label: `流畅度危急 ${th.fluencyCritical ?? 70}`, critical: true },
      ],
    }
  );

  drawMultiLine(
    els.chartSessionLatency,
    [
      { label: "保存进度 P95", color: "#f472b6", points: sessionHistory.map((p) => p.progressP95) },
      { label: "登录 P95", color: "#3d8bfd", points: sessionHistory.map((p) => p.loginP95) },
      { label: "交卷 P95", color: "#3ecf8e", points: sessionHistory.map((p) => p.submitP95) },
      { label: "打开页面 P95", color: "#f5a623", points: sessionHistory.map((p) => p.openP95) },
    ],
    {
      yLabel: "ms",
      thresholds: [
        { value: 500, color: "#f5a623", label: "500ms", dashed: true },
      ],
    }
  );
  drawMultiLine(
    els.chartSessionRate,
    [
      { label: "每秒请求", color: "#22d3ee", points: sessionHistory.map((p) => p.rps) },
      { label: "每秒失败", color: "#ff6b6b", points: sessionHistory.map((p) => p.fail) },
    ],
    { yLabel: "次/秒" }
  );
}

function renderLive(sample) {
  if (sample.thresholds) thresholds = sample.thresholds;
  const mem = sample.memory || {};
  const load = sample.load || {};
  const net = sample.network || {};
  const swap = sample.swap || {};
  const impact = sample.fluencyImpact || {};

  els.liveSummary.innerHTML = [
    metric("CPU", `${(sample.cpuPercent ?? 0).toFixed(1)}%`, `${sample.cpuCount || 0} 核`, sample.cpuPercent >= (thresholds.cpuCriticalPct || 85) ? "danger" : sample.cpuPercent >= (thresholds.cpuWarnPct || 70) ? "warn" : ""),
    metric("内存", `${(mem.usedPercent ?? 0).toFixed(1)}%`, `${formatBytes(mem.usedBytes || 0)} / ${formatBytes(mem.totalBytes || 0)}`, mem.usedPercent >= (thresholds.memCriticalPct || 90) ? "danger" : mem.usedPercent >= (thresholds.memWarnPct || 75) ? "warn" : ""),
    metric("Swap", `${(swap.usedPercent ?? 0).toFixed(1)}%`, `${formatBytes(swap.usedBytes || 0)} / ${formatBytes(swap.totalBytes || 0)}`, swap.usedPercent >= (thresholds.swapCriticalPct || 80) ? "danger" : swap.usedPercent >= (thresholds.swapWarnPct || 50) ? "warn" : ""),
    metric("流畅度风险", `${impact.score ?? "—"}`, impact.label || "", fluencyTone(impact.level)),
    metric("负载 1/5/15", `${load["1m"]} / ${load["5m"]} / ${load["15m"]}`),
    metric("网络 RX/TX", `${formatBytes(net.rxBytesPerSec || 0, { perSecond: true })} · ${formatBytes(net.txBytesPerSec || 0, { perSecond: true })}`),
    metric("磁盘 /", sample.diskUsedPercent != null ? `${sample.diskUsedPercent}%` : "—"),
  ].join("");

  const g = sample.guards || {};
  const availMb = g.memAvailableStopBytes != null ? Math.round(Number(g.memAvailableStopBytes) / 1024 / 1024) : 2048;
  els.guardHint.textContent = `熔断：CPU≥${g.cpuStopPct ?? 90}% · 内存≥${g.memStopPct ?? 90}% · MemAvail<${availMb}MB · majfault≥${g.majfaultStopPerSec ?? 180}/s · PSI≥${g.psiStopPct ?? 25}% · 负载≥${g.loadStop ?? "—"}`;

  renderFluency(sample);

  history = (sample.history || history || []).slice(-180);
  drawAllCharts();
}

function localAgentBase() {
  const raw = (els.localUrlInput && els.localUrlInput.value.trim()) || "http://127.0.0.1:8765";
  let url;
  try {
    url = new URL(raw);
  } catch (err) {
    throw new Error("本机地址不是合法 URL");
  }
  if (!["127.0.0.1", "localhost", "::1"].includes(url.hostname)) {
    throw new Error("只能连接你这台电脑上的 127.0.0.1");
  }
  if (url.protocol !== "http:") {
    throw new Error("本机 session-load 使用 http://127.0.0.1");
  }
  return url.origin;
}

function renderSession(data) {
  const running = Boolean(data && data.running);
  const mode = (data && data.mode) || "single";
  if (els.sessionStartBtn) els.sessionStartBtn.disabled = running;
  if (els.sessionSweepStartBtn) els.sessionSweepStartBtn.disabled = running;
  if (els.sessionStopBtn) els.sessionStopBtn.disabled = !running;
  const phases = (data && data.phases) || {};
  const put = phases.progress_put || {};
  const login = phases.login || {};
  const submit = phases.submit || {};
  const sweepHint =
    mode === "sweep"
      ? `扫档 ${data.currentConcurrency ?? "—"} 人 · 已完成 ${(data.steps || []).length} 档`
      : "";
  els.runSummary.innerHTML = [
    metric("状态", running ? (mode === "sweep" ? "扫档中" : "进行中") : data && data.runId ? "已结束" : "已连接"),
    metric("会话", `${data.currentConcurrency || data.sessions || "—"}`, `账号 ${data.accounts || "—"}`),
    metric("保存进度 P95", `${put.p95Ms ?? 0} ms`, `平均 ${put.avgMs ?? 0} · 失败 ${put.fail ?? 0}`, Number(put.p95Ms) >= 500 ? "warn" : ""),
    metric("登录 P95", `${login.p95Ms ?? 0} ms`, `失败 ${login.fail ?? 0}`),
    metric("交卷 P95", `${submit.p95Ms ?? 0} ms`, `已交 ${data.submits ?? 0} 张`),
    metric("请求 / 失败", `${data.total ?? 0} / ${data.failed ?? 0}`),
    metric("已用时长", `${data.elapsedSec ?? 0} s`, `设定 ${data.duration ?? "—"} s`),
    metric(mode === "sweep" ? "sweepId" : "runId", data.sweepId || data.runId || "—", sweepHint),
  ].join("");
  els.stopReason.textContent = data.stopReason
    ? `停止原因：${data.stopReason}`
    : data.error
      ? data.error
      : running
        ? mode === "sweep"
          ? `扫档进行中${data.currentConcurrency != null ? ` · 当前档 ${data.currentConcurrency} 人` : ""}。结束后会上传折线。`
          : "会话进行中。延迟折线是这一次的请求，CPU 和内存仍是服务器。"
        : "已连上本机程序。点开始跑单档，或点开始扫档跑阶梯并上传折线。";
  const counts = data.statusCounts || {};
  const rows = Object.entries(counts);
  els.statusCountsBody.innerHTML =
    rows
      .map(
        ([k, v]) => `
      <tr>
        <td class="mono">${k}</td>
        <td>${v}</td>
      </tr>`
      )
      .join("") || `<tr><td colspan="2">暂无请求统计</td></tr>`;
}

async function refreshSession() {
  if (!els.localUrlInput) return;
  let base;
  try {
    base = localAgentBase();
  } catch (err) {
    sessionLive = null;
    sessionHistory = [];
    if (els.localStatusHint) els.localStatusHint.textContent = err instanceof Error ? err.message : String(err);
    return;
  }
  try {
    const response = await fetch(`${base}/api/status`, { cache: "no-store" });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error((data && data.error) || `HTTP ${response.status}`);
    const finishedSweep = sessionWasSweepRunning && !data.running;
    sessionWasSweepRunning = Boolean(data.running && data.mode === "sweep");
    sessionLive = data;
    sessionHistory = (data.history || []).slice(-180);
    if (els.localStatusHint) {
      if (data.running && data.mode === "sweep") {
        els.localStatusHint.textContent = `已连接 ${base} · 扫档中 · 当前档 ${data.currentConcurrency ?? "—"} · ${(data.steps || []).length} 档完成`;
      } else if (data.running) {
        els.localStatusHint.textContent = `已连接 ${base} · 进行中 · runId ${data.runId || ""}`;
      } else {
        els.localStatusHint.textContent = `已连接 ${base}。填人数点开始，或填阶梯点开始扫档；流量从这台电脑发出。`;
      }
    }
    renderSession(data);
    drawAllCharts();
    if (finishedSweep) {
      refreshSweep().catch(() => {});
    }
  } catch (err) {
    sessionLive = null;
    sessionWasSweepRunning = false;
    sessionHistory = [];
    if (els.sessionStartBtn) els.sessionStartBtn.disabled = false;
    if (els.sessionSweepStartBtn) els.sessionSweepStartBtn.disabled = false;
    if (els.sessionStopBtn) els.sessionStopBtn.disabled = true;
    if (els.localStatusHint) {
      els.localStatusHint.textContent = "还没连上。在你的电脑上执行 python3 session_load.py --serve ，并保持这个窗口开着。";
    }
  }
}

function renderRun(status) {
  if (sessionLive) return;
  const running = Boolean(status && status.running);
  const sweepActive = Boolean(status && status.sweep && status.sweep.active);
  if (typeof status.generatorEnabled === "boolean") generatorEnabled = status.generatorEnabled;
  if (els.startBtn) els.startBtn.disabled = !generatorEnabled || running || sweepActive;
  els.stopBtn.disabled = !running;
  if (status && status.thresholds) thresholds = status.thresholds;
  if (status && status.sweep) renderSweep(status.sweep);

  const stats = (status && status.stats) || {};
  const cfg = (status && status.config) || {};
  els.runSummary.innerHTML = [
    metric("状态", running ? "进行中" : stats.finishedAt ? "已结束" : "空闲"),
    metric("成功 / 失败", `${stats.requestsOk ?? 0} / ${stats.requestsFail ?? 0}`),
    metric("累计 RPS", `${stats.achievedRps ?? 0}`, `目标 ${cfg.rps ?? "—"}`),
    metric("近5秒 RPS", `${stats.windowRps ?? 0}`, cfg.keepAlive ? "Keep-Alive" : ""),
    metric(
      "P95 / P99",
      `${stats.p95LatencyMs ?? 0} / ${stats.p99LatencyMs ?? 0} ms`,
      `平均 ${stats.avgLatencyMs ?? 0} · 最大 ${stats.maxLatencyMs ?? 0}`,
      Number(stats.p95LatencyMs) >= (thresholds.latencyCriticalMs || 1500)
        ? "danger"
        : Number(stats.p95LatencyMs) >= (thresholds.latencyWarnMs || 500)
          ? "warn"
          : ""
    ),
    metric("已用时长", `${stats.elapsedSec ?? 0} s`, `设定 ${cfg.durationSec ?? "—"} s`),
    metric("并发", `${cfg.workers ?? "—"}`, cfg.corpSlug ? `slug ${String(cfg.corpSlug).slice(0, 12)}…` : (cfg.targets || []).map((t) => t.id).join(", ") || "—"),
  ].join("");

  els.stopReason.textContent = stats.stopReason
    ? `停止原因：${stats.stopReason}`
    : running
      ? "压测进行中…"
      : "尚未开始或已空闲。";

  renderLatestReport(stats.latestReport || null);
  if (
    stats.latestReport &&
    (stats.latestReport.detailFilename || stats.latestReport.filename) &&
    (stats.latestReport.detailFilename || stats.latestReport.filename) !== lastReportName
  ) {
    lastReportName = stats.latestReport.detailFilename || stats.latestReport.filename;
    openReportPair({
      id: stats.latestReport.id || "",
      detailFilename: stats.latestReport.detailFilename || stats.latestReport.filename,
      briefFilename: stats.latestReport.briefFilename || "",
      kind: "brief",
    });
    refreshReports();
  }

  const counts = stats.statusCounts || {};
  const rows = Object.entries(counts);
  els.statusCountsBody.innerHTML =
    rows
      .map(
        ([k, v]) => `
      <tr>
        <td class="mono">${k}</td>
        <td>${v}</td>
      </tr>`
      )
      .join("") || `<tr><td colspan="2">暂无请求统计</td></tr>`;

  loadHistory = (stats.history || []).slice(-180);
  drawAllCharts();
}

async function refreshLive() {
  try {
    const sample = await apiFetch("/api/metrics/live");
    // Do not clearError() every tick — otherwise start/sweep failures vanish in ~1s
    // and the page looks like "点了没反应".
    renderLive(sample);
    if (sample.loadtest) renderRun(sample.loadtest);
    await refreshSession();
    await refreshOpenRuns(false);
    els.lastUpdated.textContent = `更新于 ${new Date().toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}`;
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

function renderScaleCatalog(scales) {
  const el = els.scaleCatalogHint;
  if (!el) return;
  el.replaceChildren();
  if (!Array.isArray(scales) || !scales.length) {
    el.textContent = "当前没有配置用来测试的量表。";
    return;
  }
  const intro = document.createElement("span");
  intro.textContent = "当前测试量表（按作答顺序）：";
  el.appendChild(intro);
  const list = document.createElement("ul");
  list.className = "safe-list";
  scales.forEach((item, index) => {
    const name = String((item && (item.title || item.id)) || "未命名量表");
    const count = Number(item && item.questionCount) || 0;
    const li = document.createElement("li");
    li.textContent = item && item.published === false
      ? `${index + 1}. ${name}，未发布，不会计入作答`
      : `${index + 1}. ${name}，${count} 题`;
    list.appendChild(li);
  });
  el.appendChild(list);
  const first = Number(scales[0] && scales[0].questionCount) || 0;
  const total = scales.reduce((sum, item) => sum + (Number(item && item.questionCount) || 0), 0);
  const note = document.createElement("span");
  note.textContent = `交上第一张时，每人整场秒数填 ${first * 4 + 15}（${first} 题 × 4 再加 15 秒）。做完全部 ${total} 题时填 0。`;
  el.appendChild(note);
}

async function bootstrap() {
  try {
    meta = await apiFetch("/api/loadtest/meta");
    generatorEnabled = Boolean(meta.generatorEnabled);
    const defaults = meta.defaultTargetIds || (meta.targets || []).filter((t) => t.hotPath).map((t) => t.id);
    selectedTargets = new Set(defaults.length ? defaults : ["corp-site"]);
    if (generatorEnabled) renderTargets(meta.targets || []);
    const limits = meta.limits || {};
    if (meta.status && meta.status.thresholds) thresholds = meta.status.thresholds;
    const slugHint = meta.corpSlug ? `专用企业 ${meta.corpSlug}` : "";
    if (generatorEnabled) {
      if (els.onboxForm) els.onboxForm.hidden = false;
      if (els.presetRow) els.presetRow.hidden = false;
      if (els.targetList) els.targetList.hidden = false;
      els.limitsHint.textContent = `本机发压已临时打开。上限：workers≤${limits.maxWorkers ?? 80} · RPS≤${limits.maxRps ?? 120} · 时长≤${limits.maxDurationSec ?? 600}s${slugHint ? ` · ${slugHint}` : ""}`;
      if (els.workersInput) els.workersInput.max = String(limits.maxWorkers ?? 80);
      if (els.rpsInput) els.rpsInput.max = String(limits.maxRps ?? 120);
      if (els.durationInput) els.durationInput.max = String(limits.maxDurationSec ?? 600);
    } else {
      els.limitsHint.textContent = `本机发压已关闭。${slugHint ? `${slugHint}。` : ""}请先准备账号，再在自己的电脑上运行 session-load。主机熔断：CPU≥${limits.cpuStopPct ?? 90}% · 内存≥${limits.memStopPct ?? 90}% · MemAvail<${Math.round((limits.memAvailableStopBytes ?? 2147483648) / 1024 / 1024)}MB · majfault≥${limits.majfaultStopPerSec ?? 180}/s。`;
    }
    if (meta.status) renderRun(meta.status);
    renderScaleCatalog(meta.scales || []);
    const presets = meta.presets || {};
    els.presetRow.querySelectorAll("[data-preset]").forEach((btn) => {
      const key = btn.getAttribute("data-preset");
      const cfg = presets[key];
      if (cfg) {
        btn.textContent =
          key === "corp"
            ? `定制化高频 · ${cfg.workers} 用户 / ${cfg.rps} RPS`
            : key === "light"
              ? `闲时 · ${cfg.workers} 用户 / ${cfg.rps} RPS`
              : key === "medium"
                ? `高峰 · ${cfg.workers} 用户 / ${cfg.rps} RPS`
                : `测评峰值 · ${cfg.workers} 用户 / ${cfg.rps} RPS`;
      }
    });
    renderReportsList(meta.reports || []);
    if ((meta.reports || [])[0]) {
      const first = meta.reports[0];
      await openReportPair({
        id: first.id,
        detailFilename: first.detailFilename || first.filename,
        briefFilename: first.briefFilename || "",
        kind: first.briefFilename ? "brief" : "detail",
      });
    }
    await refreshSweep();
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
  await refreshLive();
}

els.targetList.addEventListener("change", (event) => {
  const target = event.target;
  if (!(target instanceof HTMLInputElement)) return;
  const id = target.dataset.target;
  if (!id) return;
  if (target.checked) selectedTargets.add(id);
  else selectedTargets.delete(id);
});

els.presetRow.addEventListener("click", (event) => {
  const btn = event.target instanceof Element ? event.target.closest("[data-preset]") : null;
  if (!(btn instanceof HTMLElement)) return;
  const key = btn.dataset.preset;
  const cfg = (meta && meta.presets && meta.presets[key]) || null;
  if (!cfg) return;
  els.workersInput.value = String(cfg.workers);
  els.rpsInput.value = String(cfg.rps);
  els.durationInput.value = String(cfg.durationSec);
  if (key === "corp" && meta && Array.isArray(meta.defaultTargetIds)) {
    selectedTargets = new Set(meta.defaultTargetIds);
    renderTargets(meta.targets || []);
  }
  els.presetRow.querySelectorAll("[data-preset]").forEach((el) => el.classList.remove("btn-ok"));
  btn.classList.add("btn-ok");
  btn.classList.remove("btn-muted");
});

document.addEventListener("click", (event) => {
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const loadSweepBtn = target.closest("[data-load-sweep]");
  if (loadSweepBtn instanceof HTMLElement) {
    const id = loadSweepBtn.getAttribute("data-load-sweep");
    if (id) loadSweepById(id);
    return;
  }
  const downloadBtn = target.closest("[data-download-report]");
  if (downloadBtn instanceof HTMLElement) {
    const name = downloadBtn.getAttribute("data-download-report");
    if (name) downloadReport(name);
    return;
  }
  const openBtn = target.closest("[data-open-report-id], [data-open-report]");
  if (openBtn instanceof HTMLElement) {
    if (openBtn.hasAttribute("data-open-report-id") || openBtn.hasAttribute("data-open-brief")) {
      openReportPair({
        id: openBtn.getAttribute("data-open-report-id") || "",
        detailFilename: openBtn.getAttribute("data-open-detail") || "",
        briefFilename: openBtn.getAttribute("data-open-brief") || "",
        kind: openBtn.getAttribute("data-open-kind") || "brief",
      });
      return;
    }
    const name = openBtn.getAttribute("data-open-report");
    if (name) openReport(name);
  }
});

if (els.refreshSweepBtn) {
  els.refreshSweepBtn.addEventListener("click", () => refreshSweep());
}
if (els.sweepSeriesFilter) {
  els.sweepSeriesFilter.addEventListener("change", () => {
    sweepSeriesFilter = els.sweepSeriesFilter.value || "overall";
    drawSweepCharts();
  });
}
if (els.startSweepBtn) {
  els.startSweepBtn.addEventListener("click", async () => {
    if (!generatorEnabled) {
      showError("本机扫档已关闭。请在自己的电脑上运行 session-load。");
      return;
    }
    try {
      clearError();
      const levels = parseSweepLevels(els.sweepLevelsInput && els.sweepLevelsInput.value);
      if (levels.length < 2) {
        showError("请至少填写 2 个不同并发档位，例如 20,30,40,50");
        return;
      }
      const targetIds = [...selectedTargets];
      if (!targetIds.length) {
        showError("请至少勾选一个 Test 服务");
        return;
      }
      const bwRaw = els.sweepBackendWorkersInput && String(els.sweepBackendWorkersInput.value || "").trim();
      let backendWorkers = null;
      if (bwRaw) {
        const n = Number(bwRaw);
        if (!Number.isFinite(n) || n < 1 || n > 32) {
          showError("Backend workers 标注须为 1–32 的整数，或留空");
          return;
        }
        backendWorkers = Math.round(n);
      }
      const body = {
        targetIds,
        concurrencyLevels: levels,
        durationSec: Number((els.sweepDurationInput && els.sweepDurationInput.value) || 30),
        rpsFactor: Number((els.sweepRpsFactorInput && els.sweepRpsFactorInput.value) || 1.25),
        backendWorkers,
        label: backendWorkers != null ? `backend workers=${backendWorkers}` : "连续扫档",
      };
      els.startSweepBtn.disabled = true;
      if (els.stopSweepBtn) els.stopSweepBtn.disabled = false;
      const data = await apiFetch("/api/loadtest/sweep/start", { method: "POST", body });
      sweepCompareDocs = [];
      renderSweep(data);
    } catch (err) {
      if (els.startSweepBtn) els.startSweepBtn.disabled = !generatorEnabled;
      if (els.stopSweepBtn) els.stopSweepBtn.disabled = true;
      showError(err instanceof Error ? err.message : String(err));
    }
  });
}
if (els.stopSweepBtn) {
  els.stopSweepBtn.addEventListener("click", async () => {
    try {
      clearError();
      const data = await apiFetch("/api/loadtest/sweep/stop", { method: "POST", body: {} });
      renderSweep(data);
    } catch (err) {
      showError(err instanceof Error ? err.message : String(err));
    }
  });
}

if (els.refreshReportsBtn) {
  els.refreshReportsBtn.addEventListener("click", () => {
    refreshReports();
  });
}

if (els.reportTabBrief) {
  els.reportTabBrief.addEventListener("click", () => {
    openReportPair({ ...activeReport, kind: "brief" });
  });
}
if (els.reportTabDetail) {
  els.reportTabDetail.addEventListener("click", () => {
    openReportPair({ ...activeReport, kind: "detail" });
  });
}
if (els.downloadBriefBtn) {
  els.downloadBriefBtn.addEventListener("click", () => {
    if (activeReport.briefFilename) downloadReport(activeReport.briefFilename);
  });
}
if (els.downloadDetailBtn) {
  els.downloadDetailBtn.addEventListener("click", () => {
    if (activeReport.detailFilename) downloadReport(activeReport.detailFilename);
  });
}

if (els.startBtn) els.startBtn.addEventListener("click", async () => {
  if (!generatorEnabled) {
    showError("本机发压已关闭。请在自己的电脑上运行 session-load。");
    return;
  }
  try {
    clearError();
    const targetIds = [...selectedTargets];
    if (!targetIds.length) {
      showError("请至少勾选一个 Test 服务");
      return;
    }
    const body = {
      targetIds,
      workers: Number(els.workersInput.value || 20),
      rps: Number(els.rpsInput.value || 25),
      durationSec: Number(els.durationInput.value || 120),
    };
    const status = await apiFetch("/api/loadtest/start", { method: "POST", body });
    renderRun(status);
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
});

async function startLocalSession(body) {
  let base;
  try {
    base = localAgentBase();
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
    return;
  }
  if (els.sessionStartBtn) els.sessionStartBtn.disabled = true;
  if (els.sessionSweepStartBtn) els.sessionSweepStartBtn.disabled = true;
  try {
    clearError();
    const response = await fetch(`${base}/api/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...body,
        supervisor: "https://tech.ji-psy.com",
        supervisorToken: getToken(),
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error((data && data.error) || `HTTP ${response.status}`);
    sessionLive = data;
    sessionHistory = (data.history || []).slice(-180);
    renderSession(data);
    drawAllCharts();
  } catch (err) {
    if (els.sessionStartBtn) els.sessionStartBtn.disabled = false;
    if (els.sessionSweepStartBtn) els.sessionSweepStartBtn.disabled = false;
    showError(err instanceof Error ? err.message : String(err));
  }
}

if (els.sessionStartBtn) {
  els.sessionStartBtn.addEventListener("click", async () => {
    const sessions = Number(els.sessionCountInput && els.sessionCountInput.value);
    const accounts = Number(els.sessionAccountsInput && els.sessionAccountsInput.value);
    const duration = Number(els.sessionDurationInput && els.sessionDurationInput.value);
    if (!Number.isFinite(sessions) || sessions < 1 || sessions > 1000) {
      showError("同时会话须为 1–1000");
      return;
    }
    if (!Number.isFinite(accounts) || accounts < 1) {
      showError("请先准备账号。准备成功后，这里会显示服务器返回的实际人数。");
      return;
    }
    if (accounts < sessions || accounts > 1000) {
      showError(`同时会话不能超过已准备的 ${accounts} 个账号`);
      return;
    }
    await startLocalSession({ sessions, accounts, duration });
  });
}

if (els.sessionSweepStartBtn) {
  els.sessionSweepStartBtn.addEventListener("click", async () => {
    const levels = parseSweepLevels(els.sessionSweepLevelsInput && els.sessionSweepLevelsInput.value, 1000);
    if (!levels || levels.length < 2) {
      showError("扫档至少需要 2 个不同档位（1–1000）");
      return;
    }
    const accounts = Number(els.sessionAccountsInput && els.sessionAccountsInput.value);
    const duration = Number(els.sessionDurationInput && els.sessionDurationInput.value);
    const settleSec = Number(els.sessionSweepSettleInput && els.sessionSweepSettleInput.value);
    if (!Number.isFinite(accounts) || accounts < 1) {
      showError("请先准备账号。准备成功后，这里会显示服务器返回的实际人数。");
      return;
    }
    if (accounts < Math.max(...levels) || accounts > 1000) {
      showError(`最高档 ${Math.max(...levels)} 不能超过已准备的 ${accounts} 个账号`);
      return;
    }
    if (!Number.isFinite(settleSec) || settleSec < 0 || settleSec > 600) {
      showError("档间冷却须为 0–600 秒");
      return;
    }
    await startLocalSession({
      concurrencyLevels: levels,
      accounts,
      duration,
      settleSec,
      label: "session-load",
    });
  });
}

if (els.sessionStopBtn) {
  els.sessionStopBtn.addEventListener("click", async () => {
    let base;
    try {
      base = localAgentBase();
    } catch (err) {
      showError(err instanceof Error ? err.message : String(err));
      return;
    }
    try {
      clearError();
      const response = await fetch(`${base}/api/stop`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error((data && data.error) || `HTTP ${response.status}`);
      sessionLive = data;
      renderSession(data);
    } catch (err) {
      showError(err instanceof Error ? err.message : String(err));
    }
  });
}

if (els.provisionBtn) {
  els.provisionBtn.addEventListener("click", async () => {
    const accounts = Number(els.provisionAccountsInput && els.provisionAccountsInput.value);
    if (!Number.isFinite(accounts) || accounts < 1 || accounts > 1000) {
      showError("账号数须为 1–1000");
      return;
    }
    els.provisionBtn.disabled = true;
    try {
      clearError();
      const data = await apiFetch("/api/loadtest/provision", { method: "POST", body: { accounts } });
      const prepared = Number(data.accountCount);
      if (!Number.isFinite(prepared) || prepared < 1) {
        throw new Error("服务器没有返回已准备的账号数");
      }
      if (els.sessionAccountsInput) {
        els.sessionAccountsInput.value = String(prepared);
      }
      const scales = (data.assessmentIds || []).join("、") || "—";
      if (els.provisionResult) {
        els.provisionResult.textContent = `已准备 ${prepared} 个账号 ${data.usernameFrom}–${data.usernameTo}。量表：${scales}。下面的账号数已填为 ${prepared}，同时会话不要超过这个数。`;
      }
    } catch (err) {
      showError(err instanceof Error ? err.message : String(err));
    } finally {
      els.provisionBtn.disabled = false;
    }
  });
}

function renderOpenRuns(items) {
  const select = els.cleanupRunSelect;
  if (!select) return;
  const previous = select.value;
  select.innerHTML = "";
  if (!items.length) {
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "暂无待清理的运行";
    select.appendChild(empty);
    select.disabled = true;
    if (els.cleanupBtn) els.cleanupBtn.disabled = true;
    return;
  }
  select.disabled = false;
  if (els.cleanupBtn) els.cleanupBtn.disabled = false;
  items.forEach((item) => {
    const option = document.createElement("option");
    option.value = item.runId;
    const parts = [item.runId];
    if (item.progressRows) parts.push(`进度 ${item.progressRows} 行`);
    if (item.reports) parts.push(`答卷 ${item.reports} 份`);
    option.textContent = parts.join(" · ");
    select.appendChild(option);
  });
  const stillThere = cleanupPinned && items.some((item) => item.runId === previous);
  select.value = stillThere ? previous : items[0].runId;
}

async function refreshOpenRuns(force) {
  if (!els.cleanupRunSelect) return;
  const now = Date.now();
  if (!force && now - openRunsAt < 5000) return;
  openRunsAt = now;
  try {
    const data = await apiFetch("/api/loadtest/runs");
    renderOpenRuns(data.items || []);
  } catch (err) {
    if (els.cleanupRunSelect.options.length === 0) {
      renderOpenRuns([]);
    }
  }
}

if (els.cleanupRunSelect) {
  els.cleanupRunSelect.addEventListener("change", () => {
    cleanupPinned = true;
  });
}

if (els.cleanupBtn) {
  els.cleanupBtn.addEventListener("click", async () => {
    const runId = (els.cleanupRunSelect && els.cleanupRunSelect.value || "").trim();
    if (!runId) {
      showError("当前没有待清理的运行");
      return;
    }
    els.cleanupBtn.disabled = true;
    try {
      clearError();
      const data = await apiFetch("/api/loadtest/cleanup", { method: "POST", body: { runId } });
      cleanupPinned = false;
      if (els.provisionResult) {
        els.provisionResult.textContent = `已清理 runId ${runId}：软删除答卷 ${data.reportsDeleted ?? 0} 份，删除进度 ${data.progressDeleted ?? 0} 行。`;
      }
      await refreshOpenRuns(true);
    } catch (err) {
      showError(err instanceof Error ? err.message : String(err));
      els.cleanupBtn.disabled = false;
    }
  });
}

if (els.stopBtn) els.stopBtn.addEventListener("click", async () => {
  try {
    clearError();
    const status = await apiFetch("/api/loadtest/stop", { method: "POST", body: {} });
    renderRun(status);
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
});

els.saveTokenBtn.addEventListener("click", () => {
  const token = els.tokenInput.value.trim();
  if (token) localStorage.setItem(TOKEN_KEY, token);
  bootstrap();
});

const saved = localStorage.getItem(TOKEN_KEY);
if (saved) els.tokenInput.value = saved;

bootstrap();
setInterval(refreshLive, POLL_MS);
window.addEventListener("resize", () => {
  if (history.length || loadHistory.length) drawAllCharts();
});
