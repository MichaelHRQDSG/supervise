const TOKEN_KEY = "supervisor_token";
const REFRESH_MS = 5000;

const els = {
  tokenInput: document.getElementById("tokenInput"),
  saveTokenBtn: document.getElementById("saveTokenBtn"),
  lastUpdated: document.getElementById("lastUpdated"),
  errorBanner: document.getElementById("errorBanner"),
  systemMetrics: document.getElementById("systemMetrics"),
  dockerSummary: document.getElementById("dockerSummary"),
  envVersions: document.getElementById("envVersions"),
  miniStacksBody: document.getElementById("miniStacksBody"),
  containersBody: document.getElementById("containersBody"),
  imagesBody: document.getElementById("imagesBody"),
  tablesBody: document.getElementById("tablesBody"),
  imageCount: document.getElementById("imageCount"),
  imagesInUse: document.getElementById("imagesInUse"),
  staleCandidateCount: document.getElementById("staleCandidateCount"),
  pruneStaleImagesBtn: document.getElementById("pruneStaleImagesBtn"),
  confirmModal: document.getElementById("confirmModal"),
  confirmTitle: document.getElementById("confirmTitle"),
  confirmMessage: document.getElementById("confirmMessage"),
  confirmDetail: document.getElementById("confirmDetail"),
  confirmCancelBtn: document.getElementById("confirmCancelBtn"),
  confirmOkBtn: document.getElementById("confirmOkBtn"),
  dbName: document.getElementById("dbName"),
  dbMeta: document.getElementById("dbMeta"),
  envModes: document.getElementById("envModes"),
  loginLimit: document.getElementById("loginLimit"),
  loginMeta: document.getElementById("loginMeta"),
  loginSeriesSummary: document.getElementById("loginSeriesSummary"),
  loginsBody: document.getElementById("loginsBody"),
  chartLoginSeries: document.getElementById("chartLoginSeries"),
  chartLoginSeriesLegend: document.getElementById("chartLoginSeriesLegend"),
  businessSummary: document.getElementById("businessSummary"),
  businessBody: document.getElementById("businessBody"),
  chartUploadsPie: document.getElementById("chartUploadsPie"),
  chartUploadsLegend: document.getElementById("chartUploadsLegend"),
  chartFileTypesPie: document.getElementById("chartFileTypesPie"),
  chartFileTypesLegend: document.getElementById("chartFileTypesLegend"),
  chartBusinessPie: document.getElementById("chartBusinessPie"),
  chartBusinessLegend: document.getElementById("chartBusinessLegend"),
  chartBusinessBar: document.getElementById("chartBusinessBar"),
  hostServicesSummary: document.getElementById("hostServicesSummary"),
  hostServicesBody: document.getElementById("hostServicesBody"),
  securitySummary: document.getElementById("securitySummary"),
  securityMeta: document.getElementById("securityMeta"),
  securityFindingsBody: document.getElementById("securityFindingsBody"),
  sshAcceptedBody: document.getElementById("sshAcceptedBody"),
  sshFailedBody: document.getElementById("sshFailedBody"),
  sshFailIps: document.getElementById("sshFailIps"),
  sshdSettings: document.getElementById("sshdSettings"),
  sshKeysBody: document.getElementById("sshKeysBody"),
  listenPortsBody: document.getElementById("listenPortsBody"),
  dockerSecurityBody: document.getElementById("dockerSecurityBody"),
};

let latestDocker = null;
let pendingConfirmAction = null;
/** @type {Map<string, { action: string, startedAt: number, baselineStatus: string }>} */
const miniStackPending = new Map();
const MINI_STACK_PENDING_TIMEOUT_MS = 120000;
/** @type {Map<string, { action: string, startedAt: number, baselineStatus: string }>} */
const hostServicePending = new Map();
const HOST_SERVICE_PENDING_TIMEOUT_MS = 120000;
let latestHostServices = null;

function miniStackKey(project, service) {
  return `${project || ""}|${service || ""}`;
}

function clearStaleMiniStackPending() {
  const now = Date.now();
  for (const [key, info] of miniStackPending.entries()) {
    if (!info || now - info.startedAt > MINI_STACK_PENDING_TIMEOUT_MS) {
      miniStackPending.delete(key);
    }
  }
}

function reconcileMiniStackPending(data) {
  clearStaleMiniStackPending();
  for (const stack of data.miniStacks || []) {
    for (const svc of stack.services || []) {
      const key = miniStackKey(stack.project, svc.service);
      const pending = miniStackPending.get(key);
      if (!pending) continue;
      const state = String(svc.state || "").toLowerCase();
      const status = String(svc.status || "");
      const elapsed = Date.now() - pending.startedAt;
      if (pending.action === "stop" && state && state !== "running") {
        miniStackPending.delete(key);
      } else if (pending.action === "start" && state === "running") {
        miniStackPending.delete(key);
      } else if (
        pending.action === "restart" &&
        state === "running" &&
        (elapsed > 2500 || status !== pending.baselineStatus)
      ) {
        miniStackPending.delete(key);
      }
    }
  }
}

function pendingActionLabel(action) {
  if (action === "start") return "启动中…";
  if (action === "stop") return "关闭中…";
  if (action === "restart") return "重启中…";
  return "处理中…";
}

function clearStaleHostServicePending() {
  const now = Date.now();
  for (const [key, info] of hostServicePending.entries()) {
    if (!info || now - info.startedAt > HOST_SERVICE_PENDING_TIMEOUT_MS) {
      hostServicePending.delete(key);
    }
  }
}

function reconcileHostServicePending(data) {
  clearStaleHostServicePending();
  for (const svc of data.services || []) {
    const key = String(svc.id || "");
    const pending = hostServicePending.get(key);
    if (!pending) continue;
    const state = String(svc.state || "").toLowerCase();
    const health = String(svc.health || "").toLowerCase();
    const elapsed = Date.now() - pending.startedAt;
    const running = state === "running" || health === "up";
    if (pending.action === "stop" && !running) {
      hostServicePending.delete(key);
    } else if (pending.action === "start" && running) {
      hostServicePending.delete(key);
    } else if (
      pending.action === "restart" &&
      running &&
      (elapsed > 2500 || state !== pending.baselineStatus)
    ) {
      hostServicePending.delete(key);
    }
  }
}

function requestHostServiceControl({ serviceId, label, unit, action, baselineStatus }) {
  if (!serviceId || !action) return;
  if (serviceId === "zhongjian-corp-prod") {
    showError("禁止操作生产 corp 主机服务");
    return;
  }
  const labels = { start: "启动", stop: "关闭", restart: "重启" };
  openConfirmModal({
    title: `${labels[action] || action}主机服务`,
    message: `将对 ${label || serviceId}${unit ? `（${unit}）` : ""} 执行「${labels[action] || action}」。`,
    detail:
      action === "stop"
        ? "关闭后该 corp 站点将停止对外提供；可稍后再次启动。"
        : action === "restart"
          ? "重启过程中会有短暂不可用。"
          : "将启动已停止的 systemd 服务。",
    onConfirm: async () => {
      hostServicePending.set(serviceId, {
        action,
        startedAt: Date.now(),
        baselineStatus: baselineStatus || "",
      });
      if (latestHostServices) {
        renderHostServices(latestHostServices);
      }
      try {
        await apiFetch("/api/host-services/control", {
          method: "POST",
          body: { serviceId, action },
        });
      } catch (err) {
        hostServicePending.delete(serviceId);
        throw err;
      } finally {
        await refreshAll();
      }
    },
  });
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

function formatUptime(seconds) {
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return `${d}天 ${h}时 ${m}分`;
}

function pctBadge(pct) {
  if (pct >= 90) return "danger";
  if (pct >= 75) return "warn";
  return "ok";
}

function metric(label, value, sub = "") {
  return `
    <div class="metric">
      <div class="metric-label">${label}</div>
      <div class="metric-value">${value}</div>
      ${sub ? `<div class="metric-sub">${sub}</div>` : ""}
    </div>`;
}

function getToken() {
  return (els.tokenInput.value || localStorage.getItem(TOKEN_KEY) || "").trim();
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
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
  if (!res.ok) {
    throw new Error(formatApiError(data, res.status));
  }
  return data;
}

function closeConfirmModal() {
  pendingConfirmAction = null;
  if (!els.confirmModal) return;
  els.confirmModal.classList.add("hidden");
  els.confirmDetail.classList.add("hidden");
  els.confirmDetail.textContent = "";
  els.confirmOkBtn.disabled = false;
}

function openConfirmModal({ title, message, detail, onConfirm }) {
  pendingConfirmAction = onConfirm;
  els.confirmTitle.textContent = title || "确认删除";
  els.confirmMessage.textContent = message || "";
  if (detail) {
    els.confirmDetail.textContent = detail;
    els.confirmDetail.classList.remove("hidden");
  } else {
    els.confirmDetail.textContent = "";
    els.confirmDetail.classList.add("hidden");
  }
  els.confirmModal.classList.remove("hidden");
}

function renderSystem(data) {
  const mem = data.memory || {};
  const load = data.load || {};
  els.systemMetrics.innerHTML = [
    ...(data.disks || []).map((disk) => {
      if (disk.error) {
        return metric(disk.mount, "不可用", disk.error);
      }
      return metric(
        `磁盘 ${disk.mount}`,
        `${disk.usedPercent}%`,
        `${formatBytes(disk.freeBytes)} 可用 / ${formatBytes(disk.totalBytes)}`
      );
    }),
    metric("内存使用", formatBytes(mem.usedBytes), `${formatBytes(mem.availableBytes)} 可用`),
    metric("内存总量", formatBytes(mem.totalBytes), `Swap ${formatBytes(mem.swapTotalBytes)}`),
    metric("负载 1/5/15", `${load["1m"]} / ${load["5m"]} / ${load["15m"]}`, `${data.cpuCount || 0} CPU`),
    metric("主机 uptime", formatUptime(data.uptimeSeconds || 0)),
  ].join("");
}

function renderDockerSummary(data) {
  latestDocker = data;
  if (data.error) {
    els.dockerSummary.innerHTML = metric("Docker API", "失败", data.error);
  }
  const s = data.summary || {};
  els.dockerSummary.innerHTML = [
    ...(data.error ? [metric("Docker API", "失败", data.error)] : []),
    metric("容器总数", s.containerCount ?? 0, `运行中 ${s.runningContainerCount ?? 0}`),
    metric("镜像总数", s.imageCount ?? 0, `Mini 栈 ${s.miniImageCount ?? 0}`),
    metric("使用中镜像", s.imagesInUseCount ?? 0, `运行中引用 ${s.imagesRunningCount ?? 0}`),
    metric("未使用镜像", s.danglingCandidates ?? 0, `长期未用候选 ${s.staleCandidateCount ?? 0}`),
  ].join("");

  els.imageCount.textContent = String(s.imageCount ?? 0);
  els.imagesInUse.textContent = String(s.imagesInUseCount ?? 0);
  if (els.staleCandidateCount) {
    els.staleCandidateCount.textContent = String(s.staleCandidateCount ?? 0);
  }
  if (els.pruneStaleImagesBtn) {
    els.pruneStaleImagesBtn.disabled = !(s.staleCandidateCount > 0);
  }

  els.envVersions.innerHTML = Object.entries(data.envVersions || {})
    .map(([name, env]) => {
      const sha = env.appVersion || "—";
      return `
        <div class="env-block">
          <strong>${name}</strong>
          <div class="sha">APP_VERSION: ${sha}</div>
          <div class="muted">${env.envFileExists ? env.envFile : "env 文件不存在"}</div>
        </div>`;
    })
    .join("");

  reconcileMiniStackPending(data);
  const stackRows = [];
  const stacks = [...(data.miniStacks || [])].sort((a, b) =>
    String(a.project || "").localeCompare(String(b.project || ""))
  );
  for (const stack of stacks) {
    const services = [...(stack.services || [])].sort((a, b) =>
      String(a.service || a.name || "").localeCompare(String(b.service || b.name || ""))
    );
    for (const svc of services) {
      const key = miniStackKey(stack.project, svc.service);
      const pending = miniStackPending.get(key);
      const state = String(svc.state || "").toLowerCase();
      const running = state === "running";
      const stateBadge = running
        ? '<span class="badge ok">running</span>'
        : `<span class="badge warn">${escapeHtml(state || "stopped")}</span>`;
      let actionCell = '<span class="muted">—</span>';
      if (pending) {
        actionCell = `<span class="badge warn pending-badge">${pendingActionLabel(pending.action)}</span>`;
      } else if (svc.controllable && svc.env) {
        const env = escapeHtml(svc.env);
        const service = escapeHtml(svc.service || "");
        const project = escapeHtml(stack.project || "");
        const startDisabled = running ? "disabled" : "";
        const stopDisabled = running ? "" : "disabled";
        actionCell = `
          <div class="btn-row">
            <button type="button" class="btn-ok btn-small" data-action="mini-stack" data-op="start"
              data-env="${env}" data-service="${service}" data-project="${project}" ${startDisabled}>启动</button>
            <button type="button" class="btn-muted btn-small" data-action="mini-stack" data-op="restart"
              data-env="${env}" data-service="${service}" data-project="${project}" ${stopDisabled}>重启</button>
            <button type="button" class="btn-danger btn-small" data-action="mini-stack" data-op="stop"
              data-env="${env}" data-service="${service}" data-project="${project}" ${stopDisabled}>关闭</button>
          </div>`;
      }
      stackRows.push(`
        <tr data-mini-key="${escapeHtml(key)}">
          <td>${escapeHtml(stack.project)}</td>
          <td class="mono">${escapeHtml(svc.name || "—")}<div class="metric-sub">${escapeHtml(svc.service || "")}</div></td>
          <td class="mono">${escapeHtml(svc.image || "—")}</td>
          <td class="sha">${escapeHtml(svc.sha || "—")}</td>
          <td>${svc.memoryBytes != null ? formatBytes(svc.memoryBytes) : "—"}</td>
          <td>${stateBadge}<div class="metric-sub">${escapeHtml(svc.status || "")}</div></td>
          <td>${actionCell}</td>
        </tr>`);
    }
  }
  els.miniStacksBody.innerHTML = stackRows.join("") || `<tr><td colspan="7">无 mini-* 容器</td></tr>`;

  els.containersBody.innerHTML = (data.containers || [])
    .map(
      (c) => `
      <tr>
        <td class="mono">${escapeHtml(c.name || "—")}</td>
        <td>${escapeHtml(c.project || "—")}</td>
        <td class="mono">${escapeHtml(c.image || "—")}</td>
        <td class="sha">${escapeHtml(c.sha || "—")}</td>
        <td>${c.memoryBytes != null ? formatBytes(c.memoryBytes) : "—"}</td>
        <td><span class="badge ${(c.state || "").toLowerCase() === "running" ? "ok" : "warn"}">${escapeHtml(c.state || "—")}</span></td>
      </tr>`
    )
    .join("");

  els.imagesBody.innerHTML = (data.images || [])
    .slice(0, 200)
    .map((img) => {
      const canDelete = Boolean(img.canDelete) && !img.running;
      const shaLabel = img.sha || img.tag || "—";
      const commit = img.commitSubject || (img.sha ? "（无 commit 信息）" : "—");
      const rowClass = canDelete ? "row-deletable" : "row-protected";
      const action = canDelete
        ? `<button type="button" class="btn-danger btn-small" data-action="delete-image" data-ref="${escapeHtml(img.ref || "")}" data-image-id="${escapeHtml(img.imageId || "")}">删除</button>`
        : `<span class="muted">受保护</span>`;
      return `
      <tr class="${rowClass}" data-ref="${escapeHtml(img.ref || "")}" data-image-id="${escapeHtml(img.imageId || "")}" data-can-delete="${canDelete ? "1" : "0"}">
        <td class="mono">${escapeHtml(img.repository || "—")}</td>
        <td class="sha">${escapeHtml(shaLabel)}</td>
        <td>${escapeHtml(commit)}</td>
        <td>${escapeHtml(img.size || "—")}</td>
        <td>${img.inUse ? '<span class="badge ok">是</span>' : '<span class="badge warn">否</span>'}</td>
        <td>${img.running ? '<span class="badge ok">是</span>' : "—"}</td>
        <td>${action}</td>
      </tr>`;
    })
    .join("");
}

function requestDeleteImage(ref, imageId) {
  if (!ref) return;
  openConfirmModal({
    title: "确认删除镜像",
    message: `将删除非运行中镜像：${ref}`,
    detail: "运行中的镜像不会被删除。若仍被已停止容器引用，Docker 可能拒绝删除。",
    onConfirm: async () => {
      await apiFetch("/api/docker/images/delete", {
        method: "POST",
        body: { ref, imageId: imageId || "" },
      });
      await refreshAll();
    },
  });
}

function requestPruneStaleImages() {
  const stale = (latestDocker && latestDocker.staleCandidates) || [];
  if (!stale.length) {
    showError("当前没有可清理的长期未用镜像");
    return;
  }
  const preview = stale
    .slice(0, 30)
    .map((item) => `${item.ref}${item.commitSubject ? `  # ${item.commitSubject}` : ""}`)
    .join("\n");
  const more = stale.length > 30 ? `\n… 另有 ${stale.length - 30} 个` : "";
  openConfirmModal({
    title: "一键删除长期未用镜像",
    message: `将删除 ${stale.length} 个「距当前使用中版本超过 2 代」且非运行、未使用的 mini SHA 镜像。运行中/使用中镜像一律保留。`,
    detail: preview + more,
    onConfirm: async () => {
      const result = await apiFetch("/api/docker/images/prune-stale", {
        method: "POST",
        body: { confirm: true },
      });
      await refreshAll();
      els.lastUpdated.textContent =
        `更新于 ${new Date().toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}` +
        ` · 清理删除 ${result.deletedCount ?? 0} / 跳过 ${result.skippedCount ?? 0}`;
    },
  });
}

function requestMiniStackControl({ env, service, project, action, baselineStatus }) {
  if (!env || !service || !action) return;
  if (env === "production") {
    showError("禁止操作 production 环境");
    return;
  }
  const labels = { start: "启动", stop: "关闭", restart: "重启" };
  openConfirmModal({
    title: `${labels[action] || action}服务`,
    message: `将对 ${project || env} / ${service} 执行「${labels[action] || action}」。`,
    detail:
      action === "stop"
        ? "关闭后该环境对应服务将停止对外提供；可稍后再次启动。"
        : action === "restart"
          ? "重启过程中会有短暂不可用。"
          : "将启动已停止的容器（不重建镜像）。",
    onConfirm: async () => {
      const key = miniStackKey(project, service);
      miniStackPending.set(key, {
        action,
        startedAt: Date.now(),
        baselineStatus: baselineStatus || "",
      });
      if (latestDocker) {
        renderDockerSummary(latestDocker);
      }
      try {
        await apiFetch("/api/docker/mini-stacks/control", {
          method: "POST",
          body: { env, service, action },
        });
      } catch (err) {
        miniStackPending.delete(key);
        throw err;
      } finally {
        await refreshAll();
      }
    },
  });
}

function modeBadge(key, label) {
  const cls =
    key === "real" || key === "ok" || key === "key_on"
      ? "ok"
      : key === "mock_allowed" || key === "simulated" || key === "warn"
        ? "warn"
        : key === "off"
          ? "warn"
          : "danger";
  return `<span class="badge ${cls}">${label}</span>`;
}

const CHART_COLORS = [
  "#3d8bfd",
  "#3ecf8e",
  "#f5a623",
  "#ff6b6b",
  "#a78bfa",
  "#22d3ee",
  "#f472b6",
  "#84cc16",
  "#fb923c",
  "#94a3b8",
];

function clearCanvas(canvas) {
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  return ctx;
}

function drawPieChart(canvas, legendEl, items, valueKey, labelKey) {
  const ctx = clearCanvas(canvas);
  const usable = (items || []).filter((item) => Number(item[valueKey] || 0) > 0);
  const total = usable.reduce((sum, item) => sum + Number(item[valueKey] || 0), 0);
  const cx = canvas.width / 2;
  const cy = canvas.height / 2 - 4;
  const radius = Math.min(cx, cy) - 18;

  if (!usable.length || total <= 0) {
    ctx.fillStyle = "#8b98a8";
    ctx.font = "14px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("暂无数据", cx, cy);
    if (legendEl) legendEl.innerHTML = "";
    return;
  }

  let start = -Math.PI / 2;
  usable.forEach((item, idx) => {
    const value = Number(item[valueKey] || 0);
    const angle = (value / total) * Math.PI * 2;
    ctx.beginPath();
    ctx.moveTo(cx, cy);
    ctx.arc(cx, cy, radius, start, start + angle);
    ctx.closePath();
    ctx.fillStyle = CHART_COLORS[idx % CHART_COLORS.length];
    ctx.fill();
    start += angle;
  });

  // donut hole
  ctx.beginPath();
  ctx.arc(cx, cy, radius * 0.48, 0, Math.PI * 2);
  ctx.fillStyle = "#111821";
  ctx.fill();
  ctx.fillStyle = "#e8edf2";
  ctx.font = "bold 13px sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(typeof formatPieCenter === "function" ? formatPieCenter(total, valueKey) : String(total), cx, cy);

  if (legendEl) {
    legendEl.innerHTML = usable
      .map((item, idx) => {
        const value = Number(item[valueKey] || 0);
        const pct = ((value / total) * 100).toFixed(1);
        const label = item[labelKey] || item.label || item.ext || item.env || "—";
        const display =
          valueKey === "bytes" ? `${formatBytes(value)} (${pct}%)` : `${value.toLocaleString("zh-CN")} (${pct}%)`;
        return `<div class="chart-legend-item"><span class="chart-swatch" style="background:${CHART_COLORS[idx % CHART_COLORS.length]}"></span><span>${label} · ${display}</span></div>`;
      })
      .join("");
  }
}

function formatPieCenter(total, valueKey) {
  if (valueKey === "bytes") return formatBytes(total);
  return total.toLocaleString("zh-CN");
}

function drawBarChart(canvas, items, valueKey, labelKey) {
  const ctx = clearCanvas(canvas);
  const rows = items || [];
  const padL = 36;
  const padR = 16;
  const padT = 16;
  const padB = 36;
  const w = canvas.width - padL - padR;
  const h = canvas.height - padT - padB;
  const max = Math.max(...rows.map((r) => Number(r[valueKey] || 0)), 1);

  ctx.strokeStyle = "#2a3441";
  ctx.beginPath();
  ctx.moveTo(padL, padT);
  ctx.lineTo(padL, padT + h);
  ctx.lineTo(padL + w, padT + h);
  ctx.stroke();

  if (!rows.length) {
    ctx.fillStyle = "#8b98a8";
    ctx.font = "14px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("暂无数据", canvas.width / 2, canvas.height / 2);
    return;
  }

  const gap = 12;
  const barW = Math.max(18, (w - gap * (rows.length + 1)) / rows.length);
  rows.forEach((row, idx) => {
    const value = Number(row[valueKey] || 0);
    const barH = (value / max) * h;
    const x = padL + gap + idx * (barW + gap);
    const y = padT + h - barH;
    ctx.fillStyle = CHART_COLORS[idx % CHART_COLORS.length];
    ctx.fillRect(x, y, barW, barH);
    ctx.fillStyle = "#e8edf2";
    ctx.font = "11px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(String(value), x + barW / 2, Math.max(padT + 10, y - 6));
    ctx.fillStyle = "#8b98a8";
    ctx.fillText(String(row[labelKey] || row.env || ""), x + barW / 2, padT + h + 16);
  });
}

function renderKeyLoginBlock(title, block) {
  if (!block) {
    return `<div class="login-block"><div class="login-block-title">${title}</div><div class="muted">未配置</div></div>`;
  }
  return `
    <div class="login-block">
      <div class="login-block-title">${title}</div>
      <div class="mode-row"><span class="label">状态</span>${modeBadge(block.statusKey, block.status)}</div>
      <div class="mode-row"><span class="label">密钥</span><code class="key-value">${block.accessKey || "—"}</code></div>
      <div class="mode-row"><span class="label">登录码</span><code class="key-value">${block.loginCode || "—"}</code></div>
    </div>`;
}

function renderModes(data) {
  const envs = data.environments || [];
  if (!envs.length) {
    els.envModes.innerHTML = `<div class="muted">未读取到环境配置</div>`;
    return;
  }
  els.envModes.innerHTML = envs
    .map((env) => {
      const sms = env.smsMock ? "短信模拟" : "短信真实";
      const mini = env.miniLogin || {
        status: env.loginMode,
        statusKey: env.loginModeKey,
        detail: "",
      };
      const backendKeyGate =
        env.loginFlags && env.loginFlags.ALLOW_ACCESS_KEY_LOGIN === false
          ? modeBadge("warn", "后端 ALLOW_ACCESS_KEY_LOGIN=关")
          : modeBadge("ok", "后端密钥登录门闸=开");
      return `
        <div class="mode-card mode-card-wide">
          <h3>${env.env}</h3>
          <div class="mode-row"><span class="label">支付</span>${modeBadge(env.paymentModeKey, env.paymentMode)}</div>
          <div class="mode-row"><span class="label">短信</span><span class="badge ${env.smsMock ? "warn" : "ok"}">${sms}</span></div>
          <div class="mode-row"><span class="label">后端密钥门闸</span>${backendKeyGate}</div>

          <div class="login-block">
            <div class="login-block-title">小程序登录</div>
            <div class="mode-row"><span class="label">状态</span>${modeBadge(mini.statusKey, mini.status)}</div>
            <div class="metric-sub">${mini.detail || ""}</div>
          </div>

          ${renderKeyLoginBlock("管理后台密钥登录", env.adminLogin)}
          ${renderKeyLoginBlock("EAP 密钥登录", env.eapLogin)}

          <div class="metric-sub">APP_VERSION: ${env.appVersion || "—"}</div>
        </div>`;
    })
    .join("");
}

function niceCeil(value) {
  const n = Math.max(1, Number(value) || 1);
  const exp = Math.floor(Math.log10(n));
  const base = Math.pow(10, exp);
  const frac = n / base;
  const nice = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
  return nice * base;
}

function shortLoginAxisLabel(label, prevLabel) {
  const text = String(label || "");
  const parts = text.split(/\s+/);
  if (parts.length >= 2) {
    const day = parts[0];
    const time = parts[1];
    const prevDay = String(prevLabel || "").split(/\s+/)[0];
    if (!prevDay || day !== prevDay) return `${day}\n${time}`;
    return time;
  }
  return text;
}

function ensureLoginSeriesTooltip(canvas) {
  const host = canvas.parentElement || document.body;
  if (getComputedStyle(host).position === "static") host.style.position = "relative";
  let tip = host.querySelector(".login-series-tooltip");
  if (!tip) {
    tip = document.createElement("div");
    tip.className = "login-series-tooltip hidden";
    tip.setAttribute("role", "tooltip");
    host.appendChild(tip);
  }
  return tip;
}

function prepareLoginSeriesCanvas(canvas) {
  const cssW = Math.max(640, Math.floor(canvas.clientWidth || canvas.width || 960));
  const cssH = Math.max(260, Math.floor(canvas.clientHeight || 300));
  const dpr = Math.min(2.5, window.devicePixelRatio || 1);
  canvas.width = Math.floor(cssW * dpr);
  canvas.height = Math.floor(cssH * dpr);
  canvas.style.width = `${cssW}px`;
  canvas.style.height = `${cssH}px`;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);
  return { ctx, width: cssW, height: cssH };
}

function fillRoundRect(ctx, x, y, w, h, r) {
  const radius = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.arcTo(x + w, y, x + w, y + h, radius);
  ctx.arcTo(x + w, y + h, x, y + h, radius);
  ctx.arcTo(x, y + h, x, y, radius);
  ctx.arcTo(x, y, x + w, y, radius);
  ctx.closePath();
  ctx.fill();
  ctx.stroke();
}

function drawLoginSeriesChart(canvas, legendEl, series) {
  if (!canvas) return;
  const { ctx, width, height } = prepareLoginSeriesCanvas(canvas);
  const labels = (series && series.labels) || [];
  const buckets = (series && series.bucketsBeijing) || labels;
  const total = (series && series.total) || [];
  const byEnv = (series && series.byEnv) || {};
  const summary = (series && series.summary) || {};
  const envStyle = {
    production: { label: "production", color: "#38bdf8" },
    test: { label: "test", color: "#34d399" },
    dev: { label: "dev", color: "#c084fc" },
  };
  const envOrder = ["production", "test", "dev"].filter((name) => Object.prototype.hasOwnProperty.call(byEnv, name));
  const lines = [
    {
      key: "total",
      label: "合计",
      color: "#f8fafc",
      fillTop: "rgba(96,165,250,0.30)",
      fillBottom: "rgba(96,165,250,0.02)",
      width: 2.6,
      values: total,
      primary: true,
    },
    ...envOrder.map((name) => ({
      key: name,
      label: envStyle[name]?.label || name,
      color: envStyle[name]?.color || "#94a3b8",
      width: 1.6,
      values: byEnv[name] || [],
      primary: false,
    })),
  ];

  const padL = 52;
  const padR = 22;
  const padT = 28;
  const padB = 46;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const rawMax = Math.max(1, ...lines.flatMap((line) => (line.values || []).map((v) => Number(v) || 0)));
  const maxY = niceCeil(rawMax * 1.15);
  const gridSteps = 4;
  const hoverIdx = canvas._loginHover;

  const bg = ctx.createLinearGradient(0, padT, 0, padT + plotH);
  bg.addColorStop(0, "rgba(30,41,59,0.38)");
  bg.addColorStop(1, "rgba(15,23,42,0.04)");
  ctx.fillStyle = bg;
  ctx.fillRect(padL, padT, plotW, plotH);

  ctx.font = "11px ui-sans-serif, system-ui, sans-serif";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= gridSteps; i += 1) {
    const ratio = i / gridSteps;
    const y = padT + plotH - plotH * ratio;
    ctx.strokeStyle = i === 0 ? "rgba(148,163,184,0.38)" : "rgba(51,65,85,0.55)";
    ctx.lineWidth = i === 0 ? 1.2 : 1;
    ctx.setLineDash(i === 0 ? [] : [4, 6]);
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + plotW, y);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#94a3b8";
    ctx.textAlign = "right";
    ctx.fillText(String(Math.round(maxY * ratio)), padL - 10, y);
  }

  ctx.save();
  ctx.fillStyle = "#64748b";
  ctx.translate(14, padT + plotH / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText("登录次数 / 5 分钟", 0, 0);
  ctx.restore();

  if (!labels.length) {
    ctx.fillStyle = "#94a3b8";
    ctx.font = "14px ui-sans-serif, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("暂无 5 分钟登录采样", width / 2, height / 2);
    if (legendEl) legendEl.innerHTML = "";
    canvas.onmousemove = null;
    canvas.onmouseleave = null;
    return;
  }

  const xAt = (idx) => padL + (labels.length <= 1 ? plotW / 2 : (plotW * idx) / (labels.length - 1));
  const yAt = (value) => padT + plotH - (plotH * Math.max(0, Number(value) || 0)) / maxY;

  const strokeLine = (line, { fill = false } = {}) => {
    if (!line.values.length) return;
    ctx.beginPath();
    line.values.forEach((value, idx) => {
      const x = xAt(idx);
      const y = yAt(value);
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    if (fill) {
      ctx.lineTo(xAt(line.values.length - 1), padT + plotH);
      ctx.lineTo(xAt(0), padT + plotH);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
      grad.addColorStop(0, line.fillTop || "rgba(96,165,250,0.28)");
      grad.addColorStop(1, line.fillBottom || "rgba(96,165,250,0.01)");
      ctx.fillStyle = grad;
      ctx.fill();
      return;
    }
    ctx.strokeStyle = line.color;
    ctx.lineWidth = line.width;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.stroke();
  };

  const totalLine = lines.find((line) => line.key === "total");
  if (totalLine) strokeLine(totalLine, { fill: true });
  lines.filter((line) => !line.primary).forEach((line) => strokeLine(line));
  if (totalLine) strokeLine(totalLine);

  const peakCount = Number(summary.peakBucketLogins || 0);
  let peakIdx = -1;
  if (peakCount > 0 && total.length) {
    peakIdx = total.findIndex((v) => Number(v) === peakCount);
    if (peakIdx < 0) {
      peakIdx = total.reduce((best, v, i) => (Number(v) > Number(total[best] || 0) ? i : best), 0);
    }
  }
  if (peakIdx >= 0) {
    const px = xAt(peakIdx);
    const py = yAt(total[peakIdx]);
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(251,191,36,0.5)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(px, padT);
    ctx.lineTo(px, padT + plotH);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.fillStyle = "#fbbf24";
    ctx.arc(px, py, 4.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#0f172a";
    ctx.stroke();
    const peakText = `峰值 ${peakCount}`;
    ctx.font = "600 11px ui-sans-serif, system-ui, sans-serif";
    const tw = ctx.measureText(peakText).width;
    const boxX = Math.min(Math.max(padL, px - tw / 2 - 8), padL + plotW - tw - 16);
    const boxY = Math.max(padT + 4, py - 28);
    ctx.fillStyle = "rgba(15,23,42,0.92)";
    ctx.strokeStyle = "rgba(251,191,36,0.55)";
    ctx.lineWidth = 1;
    fillRoundRect(ctx, boxX, boxY, tw + 16, 20, 6);
    ctx.fillStyle = "#fde68a";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(peakText, boxX + 8, boxY + 10);
  }

  ctx.fillStyle = "#94a3b8";
  ctx.font = "10px ui-sans-serif, system-ui, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  const tickEvery = Math.max(1, Math.ceil(labels.length / 7));
  labels.forEach((label, idx) => {
    if (idx % tickEvery !== 0 && idx !== labels.length - 1) return;
    const pretty = shortLoginAxisLabel(label, idx > 0 ? labels[idx - 1] : "");
    pretty.split("\n").forEach((line, lineIdx) => {
      ctx.fillText(line, xAt(idx), padT + plotH + 8 + lineIdx * 12);
    });
  });

  if (hoverIdx != null && hoverIdx >= 0 && hoverIdx < labels.length) {
    const hx = xAt(hoverIdx);
    ctx.strokeStyle = "rgba(226,232,240,0.35)";
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(hx, padT);
    ctx.lineTo(hx, padT + plotH);
    ctx.stroke();
    ctx.setLineDash([]);
    lines.forEach((line) => {
      const value = Number((line.values || [])[hoverIdx] || 0);
      const hy = yAt(value);
      ctx.beginPath();
      ctx.fillStyle = line.color;
      ctx.arc(hx, hy, line.primary ? 4 : 3, 0, Math.PI * 2);
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = "#0f172a";
      ctx.stroke();
    });
  }

  if (legendEl) {
    legendEl.className = "chart-legend login-series-legend";
    legendEl.innerHTML = [
      ...lines.map(
        (line) =>
          `<div class="chart-legend-item login-legend-pill"><span class="chart-swatch" style="background:${line.color}"></span><span>${line.label}</span></div>`
      ),
      peakIdx >= 0
        ? `<div class="chart-legend-item login-legend-pill"><span class="chart-swatch" style="background:#fbbf24"></span><span>峰值 ${buckets[peakIdx] || labels[peakIdx]} · ${peakCount} 次</span></div>`
        : "",
    ].join("");
  }

  const tip = ensureLoginSeriesTooltip(canvas);
  canvas.style.cursor = "crosshair";
  canvas._loginSeriesMeta = { padL, padT, plotW, plotH, width, height, labels, buckets, lines };
  canvas.onmousemove = (event) => {
    const meta = canvas._loginSeriesMeta;
    if (!meta) return;
    const rect = canvas.getBoundingClientRect();
    const x = ((event.clientX - rect.left) / rect.width) * meta.width;
    const y = ((event.clientY - rect.top) / rect.height) * meta.height;
    if (x < meta.padL || x > meta.padL + meta.plotW || y < meta.padT || y > meta.padT + meta.plotH) {
      tip.classList.add("hidden");
      if (canvas._loginHover != null) {
        canvas._loginHover = null;
        drawLoginSeriesChart(canvas, legendEl, series);
      }
      return;
    }
    const idx =
      meta.labels.length <= 1
        ? 0
        : Math.max(
            0,
            Math.min(meta.labels.length - 1, Math.round(((x - meta.padL) / meta.plotW) * (meta.labels.length - 1)))
          );
    const changed = canvas._loginHover !== idx;
    canvas._loginHover = idx;
    if (changed) drawLoginSeriesChart(canvas, legendEl, series);
    tip.innerHTML = `<div class="login-tip-title">${meta.buckets[idx] || meta.labels[idx]}</div>${meta.lines
      .map((line) => {
        const value = Number((line.values || [])[idx] || 0);
        return `<div class="login-tip-row"><span class="chart-swatch" style="background:${line.color}"></span><span>${line.label}</span><strong>${value}</strong></div>`;
      })
      .join("")}`;
    tip.classList.remove("hidden");
    tip.style.left = `${Math.min(rect.width - 168, Math.max(8, event.clientX - rect.left + 14))}px`;
    tip.style.top = `${Math.max(8, event.clientY - rect.top - 10)}px`;
  };
  canvas.onmouseleave = () => {
    tip.classList.add("hidden");
    if (canvas._loginHover != null) {
      canvas._loginHover = null;
      drawLoginSeriesChart(canvas, legendEl, series);
    }
  };
}

function renderLogins(data) {
  if (els.loginLimit) els.loginLimit.textContent = String(data.limit ?? 30);
  const byEnv = data.byEnv || {};
  const series = data.series || {};
  const summary = series.summary || {};
  const envBits = Object.entries(byEnv).map(([name, info]) => {
    if (info.error) return `${name}: 失败`;
    return `${name}: ${info.count ?? 0} 条`;
  });
  if (els.loginMeta) {
    els.loginMeta.textContent = [
      `只读 · 时区 ${data.timezone || "Asia/Shanghai"}`,
      envBits.join(" · ") || "无数据源",
      series.bucketMinutes ? `折线采样 ${series.bucketMinutes} 分钟 · 近 ${series.hours ?? 24} 小时` : "",
    ]
      .filter(Boolean)
      .join(" · ");
  }

  if (els.loginSeriesSummary) {
    els.loginSeriesSummary.innerHTML = [
      metric("近 24h 登录合计", Number(summary.windowLogins || 0).toLocaleString("zh-CN"), "三环境 AppLoginSession"),
      metric("当前 5 分钟档", Number(summary.lastBucketLogins || 0).toLocaleString("zh-CN"), "含进行中的这一档"),
      metric(
        "峰值 5 分钟档",
        Number(summary.peakBucketLogins || 0).toLocaleString("zh-CN"),
        summary.peakBucketBeijing || "—"
      ),
      metric("采样点数", String(summary.bucketCount ?? 0), `每 ${series.bucketMinutes ?? 5} 分钟一点`),
    ].join("");
  }

  const events = data.events || [];
  if (els.loginsBody) {
    if (!events.length) {
      els.loginsBody.innerHTML = `<tr><td colspan="6">暂无登录记录</td></tr>`;
    } else {
      els.loginsBody.innerHTML = events
        .map(
          (e) => `
      <tr>
        <td class="mono">${e.createdAtBeijing || "—"}</td>
        <td>${e.env || "—"}</td>
        <td>${e.who || "—"}</td>
        <td>${e.system || "—"}</td>
        <td><span class="badge ${e.channelKey === "wechat" ? "ok" : e.channelKey === "mock" ? "warn" : "ok"}">${e.channel || "—"}</span></td>
        <td>${e.role || "—"}</td>
      </tr>`
        )
        .join("");
    }
  }

  if (els.chartLoginSeries) {
    drawLoginSeriesChart(els.chartLoginSeries, els.chartLoginSeriesLegend, series);
  }
}

function renderBusiness(data) {
  const totals = data.totals || {};
  const charts = data.charts || {};
  els.businessSummary.innerHTML = [
    metric("上传文件总数", (totals.uploadFiles ?? 0).toLocaleString("zh-CN"), `图片 ${totals.uploadImages ?? 0}`),
    metric("上传总体积", formatBytes(totals.uploadBytes || 0)),
    metric("业务行数合计", (totals.businessRows ?? 0).toLocaleString("zh-CN"), `延迟 ${data.latencyMs ?? "—"} ms`),
    metric("环境数", (data.environments || []).length, "dev / test / production"),
  ].join("");

  drawPieChart(els.chartUploadsPie, els.chartUploadsLegend, charts.uploadsByEnv || [], "bytes", "env");
  drawPieChart(
    els.chartFileTypesPie,
    els.chartFileTypesLegend,
    (charts.fileTypes || []).map((f) => ({ ...f, label: f.ext })),
    "bytes",
    "label"
  );
  drawPieChart(els.chartBusinessPie, els.chartBusinessLegend, charts.businessByGroup || [], "total", "label");
  drawBarChart(els.chartBusinessBar, charts.businessByEnv || [], "total", "env");

  els.businessBody.innerHTML = (data.environments || [])
    .map((env) => {
      const storage = env.storage || {};
      const assessData = storage["assessment-data"] || {};
      const assessAssets = storage["assessment-assets"] || {};
      const err = env.dbError ? `<div class="metric-sub">${env.dbError}</div>` : "";
      return `
        <tr>
          <td><strong>${env.env}</strong>${err}</td>
          <td>${Number(env.uploadFileCount || 0).toLocaleString("zh-CN")}</td>
          <td>${Number(env.uploadImageCount || 0).toLocaleString("zh-CN")}</td>
          <td>${formatBytes(env.uploadBytes || 0)}</td>
          <td>${formatBytes(assessData.bytes || 0)} / ${assessData.fileCount || 0} 文件</td>
          <td>${formatBytes(assessAssets.bytes || 0)} / ${assessAssets.fileCount || 0} 文件</td>
          <td>${Number(env.businessTotal || 0).toLocaleString("zh-CN")}</td>
        </tr>`;
    })
    .join("") || `<tr><td colspan="7">暂无业务数据</td></tr>`;
}

function healthBadge(health) {
  if (health === "up") return `<span class="badge ok">up</span>`;
  if (health === "degraded") return `<span class="badge warn">degraded</span>`;
  return `<span class="badge danger">${health || "down"}</span>`;
}

function severityBadge(level) {
  const key = String(level || "low").toLowerCase();
  const cls = key === "critical" || key === "high" ? "danger" : key === "medium" ? "warn" : "ok";
  return `<span class="badge ${cls}">${escapeHtml(key)}</span>`;
}

function renderSecurity(data) {
  if (!els.securitySummary) return;
  if (!data || data.error) {
    els.securitySummary.innerHTML = metric("安全扫描", "失败", (data && data.error) || "无数据");
    return;
  }
  const summary = data.summary || {};
  const counts = summary.findingCounts || {};
  els.securitySummary.innerHTML = [
    metric("风险项", summary.findingTotal ?? 0, `严重 ${counts.critical ?? 0} · 高 ${counts.high ?? 0} · 中 ${counts.medium ?? 0}`),
    metric("SSH 成功登录", summary.sshAcceptedRecent ?? 0, `失败记录 ${summary.sshFailedRecent ?? 0}`),
    metric("攻击源 IP", summary.sshFailIps ?? 0, "auth.log 统计"),
    metric("授权公钥", summary.authorizedKeyCount ?? 0, `私钥文件 ${summary.privateKeyCount ?? 0}`),
    metric("未知端口", summary.unknownListenPorts ?? 0, `Docker 风险面 ${summary.dockerRiskContainers ?? 0}`),
  ].join("");

  if (els.securityMeta) {
    els.securityMeta.textContent = [
      "只读启发式扫描",
      `延迟 ${data.latencyMs ?? "—"} ms`,
      `来源 ${(data.sshLogins && data.sshLogins.sources && data.sshLogins.sources.join(", ")) || "—"}`,
    ].join(" · ");
  }

  const findings = data.findings || [];
  els.securityFindingsBody.innerHTML =
    findings
      .map(
        (f) => `
      <tr>
        <td>${severityBadge(f.severity)}</td>
        <td>${escapeHtml(f.category || "—")}</td>
        <td>${escapeHtml(f.title || "—")}</td>
        <td>${escapeHtml(f.detail || "—")}</td>
        <td class="mono">${escapeHtml(f.path || "—")}</td>
      </tr>`
      )
      .join("") || `<tr><td colspan="5">未发现明显风险项</td></tr>`;

  const ssh = data.sshLogins || {};
  const sshSummary = ssh.summary || {};
  if (els.sshFailIps) {
    const top = sshSummary.topFailIps || [];
    els.sshFailIps.innerHTML = top.length
      ? top
          .slice(0, 10)
          .map((item) => `<span class="chip"><strong>${escapeHtml(item.ip)}</strong> ${item.count} 次失败</span>`)
          .join("")
      : `<span class="muted">暂无失败 IP 统计</span>`;
  }

  els.sshAcceptedBody.innerHTML =
    (ssh.accepted || [])
      .map(
        (e) => `
      <tr>
        <td class="mono">${escapeHtml(e.timeBeijing || "—")}</td>
        <td>${escapeHtml(e.user || "—")}</td>
        <td class="mono">${escapeHtml(e.ip || "—")}</td>
        <td><span class="badge ok">${escapeHtml(e.method || "—")}</span></td>
      </tr>`
      )
      .join("") || `<tr><td colspan="4">暂无成功登录记录</td></tr>`;

  els.sshFailedBody.innerHTML =
    (ssh.failed || [])
      .map(
        (e) => `
      <tr>
        <td class="mono">${escapeHtml(e.timeBeijing || "—")}</td>
        <td>${escapeHtml(e.user || "—")}</td>
        <td class="mono">${escapeHtml(e.ip || "—")}</td>
        <td><span class="badge danger">${escapeHtml(e.method || "—")}</span></td>
      </tr>`
      )
      .join("") || `<tr><td colspan="4">暂无失败记录</td></tr>`;

  const keys = data.sshKeys || {};
  const sshd = (keys.sshd && keys.sshd.settings) || {};
  if (els.sshdSettings) {
    const entries = Object.entries(sshd);
    els.sshdSettings.innerHTML = entries.length
      ? entries
          .map(([k, v]) => `<span class="chip"><strong>${escapeHtml(k)}</strong> ${escapeHtml(v)}</span>`)
          .join("")
      : `<span class="muted">未解析到 sshd_config 有效项</span>`;
  }

  els.sshKeysBody.innerHTML =
    (keys.users || [])
      .map((u) => {
        const dirStat = u.sshDirStat || {};
        const akStat = u.authorizedKeysStat || {};
        const authKeys = u.authorizedKeys || [];
        const authHtml = !u.sshDirExists
          ? `<span class="muted">无 .ssh</span>`
          : authKeys.length
            ? `<ul class="key-list">${authKeys
                .map(
                  (k) =>
                    `<li><span class="badge ok">${escapeHtml(k.type || "?")}</span> ${escapeHtml(k.comment || "—")}<br/><span class="mono">${escapeHtml(k.fingerprint || "—")}</span></li>`
                )
                .join("")}</ul>`
            : `<span class="muted">无 authorized_keys</span>`;
        const privHtml = (u.privateKeys || []).length
          ? `<ul class="key-list">${u.privateKeys
              .map((k) => {
                const ok = k.permissionOk;
                return `<li>${escapeHtml(k.name)} · 权限 ${(k.stat && k.stat.mode) || "—"} ${
                  ok ? '<span class="badge ok">安全</span>' : '<span class="badge danger">过宽</span>'
                }</li>`;
              })
              .join("")}</ul>`
          : `<span class="muted">无私钥文件</span>`;
        const pubHtml = [
          ...(u.publicKeys || []).map((k) => `${k.name}${(k.fingerprint && ` · ${k.fingerprint}`) || ""}`),
          ...(u.otherFiles || []).map((k) => k.name),
        ];
        return `
        <tr>
          <td><strong>${escapeHtml(u.user)}</strong><div class="metric-sub mono">${escapeHtml(u.home || "")}</div></td>
          <td>${u.sshDirExists ? `<span class="badge ok">存在</span> ${(dirStat.mode && escapeHtml(dirStat.mode)) || ""}` : '<span class="badge warn">不存在</span>'}${u.error ? `<div class="metric-sub">${escapeHtml(u.error)}</div>` : ""}</td>
          <td>${authHtml}${akStat.mode ? `<div class="metric-sub">文件权限 ${escapeHtml(akStat.mode)}</div>` : ""}</td>
          <td>${privHtml}</td>
          <td class="mono">${pubHtml.length ? escapeHtml(pubHtml.join(" · ")) : "—"}</td>
        </tr>`;
      })
      .join("") || `<tr><td colspan="5">未找到可登录用户的 SSH 目录</td></tr>`;

  els.listenPortsBody.innerHTML =
    (data.listeningPorts || [])
      .map(
        (p) => `
      <tr>
        <td class="mono">${p.port}</td>
        <td class="mono">${escapeHtml((p.binds || []).join(", ") || "—")}</td>
        <td>${p.known ? '<span class="badge ok">已知</span>' : '<span class="badge warn">未知</span>'}</td>
      </tr>`
      )
      .join("") || `<tr><td colspan="3">无法读取监听端口</td></tr>`;

  const dockerRows = (data.docker && data.docker.containers) || [];
  els.dockerSecurityBody.innerHTML =
    dockerRows
      .map((c) => {
        const risky = (c.riskyBinds || []).length > 0;
        const ns = [c.pidMode ? `pid=${c.pidMode}` : null, c.networkMode ? `net=${c.networkMode}` : null]
          .filter(Boolean)
          .join(" ");
        return `
        <tr>
          <td class="mono">${escapeHtml(c.name || c.id || "—")}</td>
          <td>${c.privileged ? '<span class="badge danger">是</span>' : '<span class="badge ok">否</span>'}</td>
          <td class="mono">${escapeHtml(ns || "—")}</td>
          <td>${risky ? `<span class="badge warn">${escapeHtml((c.riskyBinds || []).join("; "))}</span>` : "—"}</td>
        </tr>`;
      })
      .join("") || `<tr><td colspan="4">${escapeHtml((data.docker && data.docker.error) || "暂无容器")}</td></tr>`;
}

function renderHostServices(data) {
  if (!els.hostServicesSummary || !els.hostServicesBody) return;
  latestHostServices = data;
  if (data.error) {
    els.hostServicesSummary.innerHTML = metric("主机服务", "失败", data.error);
    els.hostServicesBody.innerHTML = `<tr><td colspan="9">无法读取主机服务</td></tr>`;
    return;
  }
  reconcileHostServicePending(data);
  const s = data.summary || {};
  els.hostServicesSummary.innerHTML = [
    metric("托管服务数", s.serviceCount ?? 0),
    metric("健康", s.healthyCount ?? 0, "端口监听 + 进程"),
    metric("服务内存合计", formatBytes(s.memoryBytes || 0), "cgroup / RSS"),
  ].join("");

  els.hostServicesBody.innerHTML =
    (data.services || [])
      .map((svc) => {
        const env = (svc.envFile && svc.envFile.summary) || {};
        const backend = env.BACKEND_ENV || env.CORP_ENV || "—";
        const cfgParts = [
          env.USE_REAL_COUNSELORS != null ? `真实咨询师=${env.USE_REAL_COUNSELORS}` : null,
          env.ASSESSMENT_API_BASE_URL ? `测评API覆盖` : null,
          env.MINI_API_BASE_URL ? `API覆盖` : null,
          svc.envFile && svc.envFile.exists === false ? "缺 env 文件" : null,
          svc.unitExists === false ? "缺 unit 文件" : null,
        ].filter(Boolean);
        const mem = svc.memory || {};
        const memLabel =
          mem.rssBytes != null
            ? `${formatBytes(mem.rssBytes)}${mem.processCount ? ` · ${mem.processCount} 进程` : ""}`
            : "—";
        const memSub = mem.source ? `<div class="metric-sub muted">${escapeHtml(mem.source)}</div>` : "";
        const proc = svc.process
          ? `pid ${svc.process.pid}${svc.process.comm ? ` · ${svc.process.comm}` : ""}`
          : svc.listening
            ? "端口在听"
            : "—";
        const url = svc.publicUrl
          ? `<a href="${svc.publicUrl}" target="_blank" rel="noopener">${svc.publicUrl.replace(/^https?:\/\//, "")}</a>`
          : "—";
        const serviceId = String(svc.id || "");
        const pending = hostServicePending.get(serviceId);
        const running =
          String(svc.state || "").toLowerCase() === "running" ||
          String(svc.health || "").toLowerCase() === "up";
        let actionCell = '<span class="muted">—</span>';
        if (pending) {
          actionCell = `<span class="badge warn pending-badge">${pendingActionLabel(pending.action)}</span>`;
        } else if (svc.controllable && serviceId) {
          const startDisabled = running ? "disabled" : "";
          const stopDisabled = running ? "" : "disabled";
          actionCell = `
            <div class="btn-row">
              <button type="button" class="btn-ok btn-small" data-action="host-service" data-op="start"
                data-service-id="${escapeHtml(serviceId)}" data-label="${escapeHtml(svc.label || serviceId)}"
                data-unit="${escapeHtml(svc.unit || "")}" ${startDisabled}>启动</button>
              <button type="button" class="btn-muted btn-small" data-action="host-service" data-op="restart"
                data-service-id="${escapeHtml(serviceId)}" data-label="${escapeHtml(svc.label || serviceId)}"
                data-unit="${escapeHtml(svc.unit || "")}" ${stopDisabled}>重启</button>
              <button type="button" class="btn-danger btn-small" data-action="host-service" data-op="stop"
                data-service-id="${escapeHtml(serviceId)}" data-label="${escapeHtml(svc.label || serviceId)}"
                data-unit="${escapeHtml(svc.unit || "")}" ${stopDisabled}>关闭</button>
            </div>`;
        }
        return `
        <tr data-host-service-id="${escapeHtml(serviceId)}">
          <td>
            <strong>${escapeHtml(svc.label || svc.id || "")}</strong>
            <div class="metric-sub mono">${escapeHtml(svc.unit || svc.kind || "")}</div>
          </td>
          <td class="mono">${escapeHtml(String(svc.bind || ""))}:${svc.port ?? "—"}</td>
          <td>${healthBadge(svc.health)} <span class="muted">${escapeHtml(svc.state || "")}</span></td>
          <td>${memLabel}${memSub}</td>
          <td>${escapeHtml(proc)}</td>
          <td><code>${escapeHtml(String(backend))}</code></td>
          <td>${escapeHtml(cfgParts.join(" · ") || "默认")}</td>
          <td>${url}</td>
          <td>${actionCell}</td>
        </tr>`;
      })
      .join("") || `<tr><td colspan="9">暂无主机托管服务</td></tr>`;
}

function renderDatabase(data) {
  if (data.error) {
    els.dbName.textContent = "连接失败";
    els.dbMeta.textContent = data.error;
    els.tablesBody.innerHTML = `<tr><td colspan="4">无法读取数据库</td></tr>`;
    return;
  }

  els.dbName.textContent = data.database || "—";
  const size = data.size || {};
  els.dbMeta.textContent = [
    `只读查询 · 延迟 ${data.latencyMs ?? "—"} ms`,
    `库大小 ${size.size_mb ?? "—"} MB（数据 ${size.data_mb ?? "—"} / 日志 ${size.log_mb ?? "—"}）`,
    `表数量 ${data.tableCount ?? 0}`,
  ].join(" · ");

  els.tablesBody.innerHTML = (data.tables || [])
    .map(
      (t) => `
      <tr>
        <td>${t.schema_name || "—"}</td>
        <td class="mono">${t.table_name || "—"}</td>
        <td>${Number(t.row_count || 0).toLocaleString("zh-CN")}</td>
        <td>${Number(t.total_kb || 0).toLocaleString("zh-CN")}</td>
      </tr>`
    )
    .join("");
}

function showError(message) {
  els.errorBanner.textContent = message;
  els.errorBanner.classList.remove("hidden");
}

function clearError() {
  els.errorBanner.textContent = "";
  els.errorBanner.classList.add("hidden");
}

async function refreshAll() {
  try {
    clearError();
    const [system, docker, hostServices, database, modes, logins, security, business] = await Promise.all([
      apiFetch("/api/metrics/system"),
      apiFetch("/api/metrics/docker"),
      apiFetch("/api/metrics/host-services"),
      apiFetch("/api/metrics/database"),
      apiFetch("/api/metrics/modes"),
      apiFetch("/api/metrics/logins"),
      apiFetch("/api/metrics/security"),
      apiFetch("/api/metrics/business"),
    ]);
    renderSystem(system);
    renderDockerSummary(docker);
    renderHostServices(hostServices);
    renderDatabase(database);
    renderModes(modes);
    renderLogins(logins);
    renderSecurity(security);
    renderBusiness(business);
    els.lastUpdated.textContent = `更新于 ${new Date().toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}`;
  } catch (err) {
    showError(err instanceof Error ? err.message : String(err));
  }
}

els.saveTokenBtn.addEventListener("click", () => {
  const token = els.tokenInput.value.trim();
  if (token) {
    localStorage.setItem(TOKEN_KEY, token);
  }
  refreshAll();
});

if (els.imagesBody) {
  els.imagesBody.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const button = target.closest("[data-action='delete-image']");
    if (button instanceof HTMLElement) {
      event.preventDefault();
      event.stopPropagation();
      requestDeleteImage(button.dataset.ref || "", button.dataset.imageId || "");
      return;
    }
    const row = target.closest("tr[data-can-delete='1']");
    if (row instanceof HTMLElement) {
      requestDeleteImage(row.dataset.ref || "", row.dataset.imageId || "");
    }
  });
}

if (els.pruneStaleImagesBtn) {
  els.pruneStaleImagesBtn.addEventListener("click", () => {
    requestPruneStaleImages();
  });
}

if (els.miniStacksBody) {
  els.miniStacksBody.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const button = target.closest("[data-action='mini-stack']");
    if (!(button instanceof HTMLElement)) return;
    event.preventDefault();
    event.stopPropagation();
    if (button.hasAttribute("disabled")) return;
    const env = button.dataset.env || "";
    const service = button.dataset.service || "";
    const project = button.dataset.project || "";
    const action = button.dataset.op || "";
    const row = button.closest("tr");
    const baselineStatus = row ? String(row.querySelector(".metric-sub")?.textContent || "") : "";
    // Prefer status from the status cell's metric-sub if present
    let statusText = "";
    if (row) {
      const statusSubs = row.querySelectorAll("td .metric-sub");
      if (statusSubs.length >= 2) {
        statusText = statusSubs[1].textContent || "";
      } else if (statusSubs.length === 1) {
        statusText = statusSubs[0].textContent || "";
      }
    }
    requestMiniStackControl({
      env,
      service,
      project,
      action,
      baselineStatus: statusText || baselineStatus,
    });
  });
}

if (els.hostServicesBody) {
  els.hostServicesBody.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const button = target.closest("[data-action='host-service']");
    if (!(button instanceof HTMLElement)) return;
    event.preventDefault();
    event.stopPropagation();
    if (button.hasAttribute("disabled")) return;
    const serviceId = button.dataset.serviceId || "";
    const label = button.dataset.label || "";
    const unit = button.dataset.unit || "";
    const action = button.dataset.op || "";
    const row = button.closest("tr");
    let baselineStatus = "";
    if (row) {
      const muted = row.querySelector("td .muted");
      baselineStatus = muted ? String(muted.textContent || "") : "";
    }
    requestHostServiceControl({
      serviceId,
      label,
      unit,
      action,
      baselineStatus,
    });
  });
}

if (els.confirmCancelBtn) {
  els.confirmCancelBtn.addEventListener("click", () => closeConfirmModal());
}

if (els.confirmModal) {
  els.confirmModal.addEventListener("click", (event) => {
    const target = event.target;
    if (target instanceof HTMLElement && target.dataset.modalClose === "1") {
      closeConfirmModal();
    }
  });
}

if (els.confirmOkBtn) {
  els.confirmOkBtn.addEventListener("click", async () => {
    const action = pendingConfirmAction;
    if (!action) {
      closeConfirmModal();
      return;
    }
    els.confirmOkBtn.disabled = true;
    try {
      await action();
      closeConfirmModal();
    } catch (err) {
      closeConfirmModal();
      showError(err instanceof Error ? err.message : String(err));
    } finally {
      els.confirmOkBtn.disabled = false;
    }
  });
}

const saved = localStorage.getItem(TOKEN_KEY);
if (saved) {
  els.tokenInput.value = saved;
}

refreshAll();
setInterval(refreshAll, REFRESH_MS);
