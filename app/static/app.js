(() => {
  "use strict";

  const POLL_INTERVAL_MS = 5000;
  const MAX_BARS = 30;
  const LOGS_LIMIT = 50;
  const DEFAULT_INTERVAL_SECONDS = 600;
  const MIN_INTERVAL_MINUTES = 10;
  const MAX_INTERVAL_MINUTES = 1440;
  const INTERVAL_STEP_MINUTES = 10;

  const state = {
    checks: [],
    selectedIntervalSeconds: DEFAULT_INTERVAL_SECONDS,
    isCustomInterval: false,
    isFetching: false,
    isSubmitting: false,
    lastSyncAt: null,
    pollTimerId: null,
    pingingIds: new Set(),
    togglingIds: new Set(),
    deletingIds: new Set(),
    confirmDeleteIds: new Set(),
    openLogIds: new Set(),
    logsByCheckId: new Map(),
    loadingLogIds: new Set(),
    logErrorsByCheckId: new Map(),
  };

  // DOM References
  const els = {
    liveDot: document.getElementById("liveDot"),
    liveText: document.getElementById("liveText"),
    lastSyncText: document.getElementById("lastSyncText"),
    refreshBtn: document.getElementById("refreshBtn"),

    metricTotal: document.getElementById("metricTotal"),
    metricOperational: document.getElementById("metricOperational"),
    metricDown: document.getElementById("metricDown"),
    metricPaused: document.getElementById("metricPaused"),

    globalErrorBanner: document.getElementById("globalErrorBanner"),
    globalErrorMessage: document.getElementById("globalErrorMessage"),
    globalErrorDismiss: document.getElementById("globalErrorDismiss"),

    toggleFormBtn: document.getElementById("toggleFormBtn"),
    addCheckForm: document.getElementById("addCheckForm"),
    formErrorBanner: document.getElementById("formErrorBanner"),
    formErrorMessage: document.getElementById("formErrorMessage"),
    formErrorDismiss: document.getElementById("formErrorDismiss"),

    checkName: document.getElementById("checkName"),
    checkUrl: document.getElementById("checkUrl"),
    checkMethod: document.getElementById("checkMethod"),
    checkExpectedStatus: document.getElementById("checkExpectedStatus"),
    checkTimeout: document.getElementById("checkTimeout"),
    intervalPresets: document.getElementById("intervalPresets"),
    customIntervalWrap: document.getElementById("customIntervalWrap"),
    checkIntervalCustom: document.getElementById("checkIntervalCustom"),
    submitCheckBtn: document.getElementById("submitCheckBtn"),
    submitSpinner: document.getElementById("submitSpinner"),
    submitBtnText: document.getElementById("submitBtnText"),

    checksCountLabel: document.getElementById("checksCountLabel"),
    checksContainer: document.getElementById("checksContainer"),
    barTooltip: document.getElementById("barTooltip"),
  };

  // --- Utilities ---

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function appendCornerHandles(node) {
    for (const pos of ["tl", "tr", "bl", "br"]) {
      const handle = el("span", `annot-corner annot-corner--${pos}`);
      handle.setAttribute("aria-hidden", "true");
      node.appendChild(handle);
    }
    return node;
  }

  function buildStarburstSvg() {
    const svgNs = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNs, "svg");
    svg.setAttribute("class", "deco deco-starburst");
    svg.setAttribute("viewBox", "0 0 40 40");
    svg.setAttribute("width", "40");
    svg.setAttribute("height", "40");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("aria-hidden", "true");

    const rayCount = 10;
    const cx = 20;
    const cy = 20;
    const rInner = 5;

    for (let i = 0; i < rayCount; i += 1) {
      const angle = (i * Math.PI * 2) / rayCount - Math.PI / 2;
      const rOuter = i % 2 === 0 ? 17.5 : 12.5;
      const line = document.createElementNS(svgNs, "line");
      line.setAttribute("x1", (cx + rInner * Math.cos(angle)).toFixed(2));
      line.setAttribute("y1", (cy + rInner * Math.sin(angle)).toFixed(2));
      line.setAttribute("x2", (cx + rOuter * Math.cos(angle)).toFixed(2));
      line.setAttribute("y2", (cy + rOuter * Math.sin(angle)).toFixed(2));
      svg.appendChild(line);
    }

    return svg;
  }

  function isSafeHttpUrl(rawUrl) {
    if (typeof rawUrl !== "string") {
      return false;
    }
    try {
      const parsed = new URL(rawUrl);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch {
      return false;
    }
  }

  function parseTimestamp(iso) {
    if (!iso || typeof iso !== "string") {
      return null;
    }
    // Treat naive ISO strings from backend UTC datetimes as UTC.
    const hasZone = /([zZ]|[+-]\d{2}:?\d{2})$/.test(iso);
    const normalized = hasZone ? iso : `${iso}Z`;
    const ms = Date.parse(normalized);
    return Number.isNaN(ms) ? null : ms;
  }

  function formatExactTime(iso) {
    const ms = parseTimestamp(iso);
    if (ms === null) {
      return "—";
    }
    return new Date(ms).toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatRelativePast(iso) {
    const ms = parseTimestamp(iso);
    if (ms === null) {
      return "Never";
    }
    const diffSec = Math.max(0, Math.round((Date.now() - ms) / 1000));
    if (diffSec < 5) return "Just now";
    if (diffSec < 60) return `${diffSec}s ago`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}h ago`;
    const diffDay = Math.floor(diffHr / 24);
    return `${diffDay}d ago`;
  }

  function formatRelativeFuture(iso, isActive) {
    if (!isActive) {
      return "Paused";
    }
    const ms = parseTimestamp(iso);
    if (ms === null) {
      return "—";
    }
    const diffSec = Math.round((ms - Date.now()) / 1000);
    if (diffSec <= 0) return "Due now";
    if (diffSec < 60) return `in ${diffSec}s`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `in ${diffMin}m`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `in ${diffHr}h`;
    const diffDay = Math.floor(diffHr / 24);
    return `in ${diffDay}d`;
  }

  function formatInterval(seconds) {
    if (!Number.isFinite(seconds)) return "—";
    if (seconds < 60) return `${seconds}s`;
    if (seconds === 86400) return "24h";
    if (seconds % 86400 === 0) return `${seconds / 86400}d`;
    if (seconds % 3600 === 0) return `${seconds / 3600}h`;
    if (seconds % 60 === 0) return `${seconds / 60}m`;
    return `${seconds}s`;
  }

  function extractErrorDetail(payload, fallback) {
    if (!payload) return fallback;
    const detail = payload.detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (Array.isArray(detail) && detail.length > 0) {
      return detail
        .map((item) => {
          if (typeof item === "string") return item;
          if (item && typeof item === "object") {
            const loc = Array.isArray(item.loc)
              ? item.loc.filter((part) => part !== "body").join(".")
              : "";
            const msg = item.msg || JSON.stringify(item);
            return loc ? `${loc}: ${msg}` : msg;
          }
          return String(item);
        })
        .join(" | ");
    }
    if (detail && typeof detail === "object") {
      return JSON.stringify(detail);
    }
    return fallback;
  }

  async function apiRequest(url, options = {}) {
    const response = await fetch(url, {
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
      ...options,
    });

    if (response.status === 204) {
      return null;
    }

    let payload = null;
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }
    } else {
      const text = await response.text().catch(() => "");
      if (text) {
        payload = { detail: text };
      }
    }

    if (!response.ok) {
      const msg = extractErrorDetail(
        payload,
        `Request failed with status ${response.status}`
      );
      const err = new Error(msg);
      err.status = response.status;
      throw err;
    }

    return payload;
  }

  // --- Banners & Sync Status ---

  function showGlobalError(message) {
    els.globalErrorMessage.textContent = message;
    els.globalErrorBanner.classList.remove("hidden");
  }

  function hideGlobalError() {
    els.globalErrorBanner.classList.add("hidden");
    els.globalErrorMessage.textContent = "";
  }

  function showFormError(message) {
    els.formErrorMessage.textContent = message;
    els.formErrorBanner.classList.remove("hidden");
  }

  function hideFormError() {
    els.formErrorBanner.classList.add("hidden");
    els.formErrorMessage.textContent = "";
  }

  function updateSyncIndicator(hasError = false) {
    if (hasError) {
      els.liveDot.classList.add("is-error");
      els.liveText.textContent = "Reconnecting";
    } else {
      els.liveDot.classList.remove("is-error");
      els.liveText.textContent = "Live · 5s";
    }

    if (state.lastSyncAt) {
      const timeStr = new Date(state.lastSyncAt).toLocaleTimeString(undefined, {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
      els.lastSyncText.textContent = `Synced ${timeStr}`;
    }
  }

  // --- Tooltip for 30-Bar Strip ---

  function showBarTooltip(target, result) {
    const tooltip = els.barTooltip;
    tooltip.replaceChildren();

    const statusLine = el(
      "span",
      `bar-tooltip-line ${result.is_up ? "bar-tooltip-up" : "bar-tooltip-down"}`,
      result.is_up ? "UP" : "DOWN"
    );

    const timeLine = el(
      "span",
      "bar-tooltip-line bar-tooltip-muted",
      formatExactTime(result.checked_at)
    );

    const codeText =
      result.status_code !== null && result.status_code !== undefined
        ? `HTTP ${result.status_code}`
        : "No HTTP response";
    const latencyText =
      result.latency_ms !== null && result.latency_ms !== undefined
        ? `${result.latency_ms} ms`
        : "—";
    const detailLine = el(
      "span",
      "bar-tooltip-line",
      `${codeText} · ${latencyText}`
    );

    tooltip.appendChild(statusLine);
    tooltip.appendChild(timeLine);
    tooltip.appendChild(detailLine);

    if (result.error) {
      tooltip.appendChild(
        el("span", "bar-tooltip-line bar-tooltip-muted", result.error)
      );
    }

    tooltip.classList.remove("hidden");

    const rect = target.getBoundingClientRect();
    const tipRect = tooltip.getBoundingClientRect();
    const margin = 8;

    let left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - tipRect.width - margin));

    let top = rect.top - tipRect.height - margin;
    if (top < margin) {
      top = rect.bottom + margin;
    }

    tooltip.style.left = `${Math.round(left)}px`;
    tooltip.style.top = `${Math.round(top)}px`;
  }

  function hideBarTooltip() {
    els.barTooltip.classList.add("hidden");
    els.barTooltip.replaceChildren();
  }

  // --- Rendering ---

  function renderMetrics() {
    const checks = state.checks;
    const total = checks.length;
    const operational = checks.filter(
      (c) => c.is_active && c.last_status === "up"
    ).length;
    const down = checks.filter(
      (c) => c.is_active && c.last_status === "down"
    ).length;
    const paused = checks.filter((c) => !c.is_active).length;

    els.metricTotal.textContent = String(total);
    els.metricOperational.textContent = String(operational);
    els.metricDown.textContent = String(down);
    els.metricPaused.textContent = String(paused);
    els.checksCountLabel.textContent = `${total} ${total === 1 ? "endpoint" : "endpoints"}`;
  }

  function getStatusMeta(check) {
    if (!check.is_active) {
      return { label: "PAUSED", cls: "status-pill--paused" };
    }
    if (check.last_status === "up") {
      return { label: "UP", cls: "status-pill--up" };
    }
    if (check.last_status === "down") {
      return { label: "DOWN", cls: "status-pill--down" };
    }
    return { label: "PENDING", cls: "status-pill--pending" };
  }

  function buildUptimeStrip(check) {
    const wrap = el("div", "uptime-strip-wrap");

    const header = el("div", "uptime-strip-header");
    header.appendChild(el("span", null, "Last 30 checks (oldest → newest)"));
    const count = Array.isArray(check.recent_results)
      ? Math.min(check.recent_results.length, MAX_BARS)
      : 0;
    header.appendChild(
      el("span", null, `${count}/${MAX_BARS} recorded`)
    );
    wrap.appendChild(header);

    const strip = el("div", "uptime-strip");
    strip.setAttribute("role", "img");
    strip.setAttribute(
      "aria-label",
      `Recent uptime history for ${check.name}, ${count} of 30 checks recorded`
    );

    // IMPORTANT: check.recent_results is newest-first from the API.
    // Copy and reverse so left-to-right displays oldest -> newest (rightmost = most recent).
    const ordered = [...(check.recent_results || [])].slice(0, MAX_BARS).reverse();
    const emptySlots = Math.max(0, MAX_BARS - ordered.length);

    for (let i = 0; i < emptySlots; i += 1) {
      const emptyBar = el("div", "uptime-bar uptime-bar--empty");
      emptyBar.title = "No check data";
      strip.appendChild(emptyBar);
    }

    for (const result of ordered) {
      const bar = el(
        "div",
        `uptime-bar ${result.is_up ? "uptime-bar--up" : "uptime-bar--down"}`
      );
      bar.dataset.hasResult = "true";
      bar.tabIndex = 0;

      const summaryParts = [
        result.is_up ? "UP" : "DOWN",
        formatExactTime(result.checked_at),
        result.status_code != null ? `HTTP ${result.status_code}` : "No HTTP code",
        result.latency_ms != null ? `${result.latency_ms} ms` : null,
        result.error ? result.error : null,
      ].filter(Boolean);
      const summary = summaryParts.join(" · ");
      bar.setAttribute("aria-label", summary);
      bar.title = summary;

      bar.addEventListener("mouseenter", () => showBarTooltip(bar, result));
      bar.addEventListener("mouseleave", hideBarTooltip);
      bar.addEventListener("focus", () => showBarTooltip(bar, result));
      bar.addEventListener("blur", hideBarTooltip);

      strip.appendChild(bar);
    }

    wrap.appendChild(strip);
    return wrap;
  }

  function buildLogsDrawer(check) {
    const drawer = el("div", "logs-drawer");
    drawer.id = `logs-drawer-${check.id}`;

    const header = el("div", "logs-drawer-header");
    header.appendChild(el("span", null, `Recent check logs (up to ${LOGS_LIMIT})`));

    const refreshLogsBtn = el("button", "btn btn-ghost btn-sm", "Reload Logs");
    refreshLogsBtn.type = "button";
    refreshLogsBtn.disabled = state.loadingLogIds.has(check.id);
    refreshLogsBtn.addEventListener("click", () => fetchCheckLogs(check.id));
    header.appendChild(refreshLogsBtn);
    drawer.appendChild(header);

    const isLoading = state.loadingLogIds.has(check.id);
    const logError = state.logErrorsByCheckId.get(check.id);
    const logs = state.logsByCheckId.get(check.id);

    if (isLoading && !logs) {
      drawer.appendChild(el("div", "logs-loading", "Loading check logs…"));
      return drawer;
    }

    if (logError) {
      drawer.appendChild(el("div", "logs-error", logError));
      return drawer;
    }

    if (!logs || logs.length === 0) {
      drawer.appendChild(
        el("div", "logs-empty", "No check results recorded yet.")
      );
      return drawer;
    }

    const tableWrap = el("div", "logs-table-wrap");
    const table = el("table", "logs-table");

    const thead = el("thead");
    const headRow = el("tr");
    for (const heading of ["Timestamp", "Status", "HTTP", "Latency", "Error"]) {
      headRow.appendChild(el("th", null, heading));
    }
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = el("tbody");
    for (const row of logs) {
      const tr = el("tr");
      tr.appendChild(el("td", null, formatExactTime(row.checked_at)));

      const statusTd = el("td");
      statusTd.appendChild(
        el(
          "span",
          `log-status-tag ${row.is_up ? "log-status-tag--up" : "log-status-tag--down"}`,
          row.is_up ? "UP" : "DOWN"
        )
      );
      tr.appendChild(statusTd);

      tr.appendChild(
        el("td", null, row.status_code != null ? String(row.status_code) : "—")
      );
      tr.appendChild(
        el("td", null, row.latency_ms != null ? `${row.latency_ms} ms` : "—")
      );
      tr.appendChild(el("td", null, row.error || "—"));
      tbody.appendChild(tr);
    }

    table.appendChild(tbody);
    tableWrap.appendChild(table);
    drawer.appendChild(tableWrap);

    return drawer;
  }

  function buildCheckCard(check) {
    const card = el(
      "article",
      `check-card${check.is_active ? "" : " is-paused"}`
    );
    card.dataset.checkId = String(check.id);

    // Top Row: Identity + Actions
    const top = el("div", "check-card-top");

    const identity = el("div", "check-identity");
    const titleRow = el("div", "check-title-row");
    titleRow.appendChild(el("h3", "check-name", check.name));

    const statusMeta = getStatusMeta(check);
    titleRow.appendChild(el("span", `status-pill ${statusMeta.cls}`, statusMeta.label));
    identity.appendChild(titleRow);

    const urlBox = el("div", "annot-box check-url-box");
    appendCornerHandles(urlBox);

    const urlMain = el("div", "check-url-main");
    const safeUrl = isSafeHttpUrl(check.url);
    if (safeUrl) {
      const link = el("a", "check-url-link", check.url);
      link.href = check.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      urlMain.appendChild(link);
    } else {
      urlMain.appendChild(el("span", "check-url-text", check.url));
    }
    urlBox.appendChild(urlMain);

    const urlMeta = el("div", "check-url-meta");
    urlMeta.appendChild(el("span", "method-badge", check.method || "GET"));
    urlMeta.appendChild(
      el("span", "meta-badge", `Every ${formatInterval(check.interval_seconds)}`)
    );
    urlMeta.appendChild(
      el("span", "meta-badge", `Expect ${check.expected_status}`)
    );

    if (safeUrl) {
      const openLink = el("a", "check-open-link", "Open");
      openLink.href = check.url;
      openLink.target = "_blank";
      openLink.rel = "noopener noreferrer";
      urlMeta.appendChild(openLink);
    }

    urlBox.appendChild(urlMeta);
    identity.appendChild(urlBox);
    top.appendChild(identity);

    // Action Buttons
    const actions = el("div", "check-actions");

    const isPinging = state.pingingIds.has(check.id);
    const pingBtn = el(
      "button",
      `btn btn-secondary btn-sm${isPinging ? " is-loading" : ""}`,
      isPinging ? "Pinging…" : "Ping Now"
    );
    pingBtn.type = "button";
    pingBtn.disabled = isPinging || state.deletingIds.has(check.id);
    pingBtn.addEventListener("click", () => handlePingNow(check.id));
    actions.appendChild(pingBtn);

    const isToggling = state.togglingIds.has(check.id);
    const toggleBtn = el(
      "button",
      "btn btn-ghost btn-sm",
      isToggling ? "Saving…" : check.is_active ? "Pause" : "Resume"
    );
    toggleBtn.type = "button";
    toggleBtn.disabled = isToggling || state.deletingIds.has(check.id);
    toggleBtn.addEventListener("click", () =>
      handleToggleActive(check.id, !check.is_active)
    );
    actions.appendChild(toggleBtn);

    const isLogsOpen = state.openLogIds.has(check.id);
    const logsBtn = el(
      "button",
      "btn btn-ghost btn-sm",
      isLogsOpen ? "Hide Logs" : "Logs"
    );
    logsBtn.type = "button";
    logsBtn.setAttribute("aria-expanded", String(isLogsOpen));
    logsBtn.setAttribute("aria-controls", `logs-drawer-${check.id}`);
    logsBtn.addEventListener("click", () => handleToggleLogs(check.id));
    actions.appendChild(logsBtn);

    const isDeleting = state.deletingIds.has(check.id);
    const isConfirming = state.confirmDeleteIds.has(check.id);

    if (isConfirming) {
      const confirmBtn = el(
        "button",
        "btn btn-danger btn-sm",
        isDeleting ? "Deleting…" : "Confirm Delete"
      );
      confirmBtn.type = "button";
      confirmBtn.disabled = isDeleting;
      confirmBtn.addEventListener("click", () => handleDeleteCheck(check.id));
      actions.appendChild(confirmBtn);

      const cancelBtn = el("button", "btn btn-ghost btn-sm", "Cancel");
      cancelBtn.type = "button";
      cancelBtn.disabled = isDeleting;
      cancelBtn.addEventListener("click", () => {
        state.confirmDeleteIds.delete(check.id);
        renderChecks();
      });
      actions.appendChild(cancelBtn);
    } else {
      const deleteBtn = el("button", "btn btn-danger-ghost btn-sm", "Delete");
      deleteBtn.type = "button";
      deleteBtn.disabled = isDeleting;
      deleteBtn.addEventListener("click", () => {
        state.confirmDeleteIds.add(check.id);
        renderChecks();
      });
      actions.appendChild(deleteBtn);
    }

    top.appendChild(actions);
    card.appendChild(top);

    // Optional Error Banner inside Card when Down with an Error
    if (check.last_status === "down" && check.last_error) {
      const errorNote = el(
        "div",
        "check-error-note annot-box annot-box--danger",
        check.last_error
      );
      appendCornerHandles(errorNote);
      card.appendChild(errorNote);
    }

    // 30-bar Visual Uptime History Strip
    card.appendChild(buildUptimeStrip(check));

    // Card Stats Footer
    const stats = el("div", "check-stats");

    const uptimeVal =
      check.uptime_pct !== null && check.uptime_pct !== undefined
        ? `${Number(check.uptime_pct).toFixed(1)}%`
        : "—";
    const latencyVal =
      check.last_latency_ms !== null && check.last_latency_ms !== undefined
        ? `${check.last_latency_ms} ms`
        : "—";
    const codeVal =
      check.last_code !== null && check.last_code !== undefined
        ? String(check.last_code)
        : "—";

    const statItems = [
      { label: "Uptime", value: uptimeVal },
      { label: "Latency", value: latencyVal },
      { label: "Last HTTP", value: codeVal },
      {
        label: "Last Checked",
        value: formatRelativePast(check.last_checked_at),
        title: formatExactTime(check.last_checked_at),
      },
      {
        label: "Next Check",
        value: formatRelativeFuture(check.next_run_at, check.is_active),
        title: check.is_active ? formatExactTime(check.next_run_at) : "Check is paused",
      },
    ];

    for (const item of statItems) {
      const stat = el("div", "stat-item");
      stat.appendChild(el("span", "stat-label", item.label));
      const valNode = el("span", "stat-value", item.value);
      if (item.title) {
        valNode.title = item.title;
      }
      stat.appendChild(valNode);
      stats.appendChild(stat);
    }

    card.appendChild(stats);

    // Expandable Logs Drawer
    if (isLogsOpen) {
      card.appendChild(buildLogsDrawer(check));
    }

    return card;
  }

  function renderChecks() {
    hideBarTooltip();
    const container = els.checksContainer;
    container.replaceChildren();

    if (state.checks.length === 0) {
      const empty = el("div", "empty-state grid-surface");
      const box = el("div", "annot-box empty-annot");
      appendCornerHandles(box);
      box.appendChild(buildStarburstSvg());
      box.appendChild(el("p", "empty-title", "No health checks configured yet"));
      box.appendChild(
        el(
          "p",
          "empty-subtitle",
          "Add an endpoint above to start monitoring uptime, status codes, and response latency."
        )
      );
      empty.appendChild(box);
      container.appendChild(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const check of state.checks) {
      fragment.appendChild(buildCheckCard(check));
    }
    container.appendChild(fragment);
  }

  function renderAll() {
    renderMetrics();
    renderChecks();
  }

  // --- Data Actions ---

  function upsertCheck(updatedCheck) {
    const idx = state.checks.findIndex((c) => c.id === updatedCheck.id);
    if (idx === -1) {
      state.checks.unshift(updatedCheck);
    } else {
      state.checks[idx] = updatedCheck;
    }
  }

  async function fetchChecks({ silent = false } = {}) {
    if (state.isFetching) return;
    state.isFetching = true;
    if (!silent) {
      els.refreshBtn.classList.add("is-loading");
      els.refreshBtn.disabled = true;
    }

    try {
      const data = await apiRequest("/api/checks");
      state.checks = Array.isArray(data) ? data : [];
      state.lastSyncAt = Date.now();
      hideGlobalError();
      updateSyncIndicator(false);

      // Clean up stale per-ID UI state for deleted checks
      const existingIds = new Set(state.checks.map((c) => c.id));
      for (const id of [...state.openLogIds]) {
        if (!existingIds.has(id)) {
          state.openLogIds.delete(id);
          state.logsByCheckId.delete(id);
          state.logErrorsByCheckId.delete(id);
        }
      }
      for (const id of [...state.confirmDeleteIds]) {
        if (!existingIds.has(id)) {
          state.confirmDeleteIds.delete(id);
        }
      }

      renderAll();

      // Keep any open logs drawers up to date on refresh
      for (const openId of state.openLogIds) {
        fetchCheckLogs(openId, { silent: true });
      }
    } catch (err) {
      updateSyncIndicator(true);
      showGlobalError(`Unable to fetch health checks: ${err.message}`);
    } finally {
      state.isFetching = false;
      els.refreshBtn.classList.remove("is-loading");
      els.refreshBtn.disabled = false;
    }
  }

  async function fetchCheckLogs(checkId, { silent = false } = {}) {
    if (state.loadingLogIds.has(checkId)) return;
    state.loadingLogIds.add(checkId);
    state.logErrorsByCheckId.delete(checkId);
    if (!silent) {
      renderChecks();
    }

    try {
      const rows = await apiRequest(`/api/checks/${checkId}/results?limit=${LOGS_LIMIT}`);
      state.logsByCheckId.set(checkId, Array.isArray(rows) ? rows : []);
    } catch (err) {
      state.logErrorsByCheckId.set(checkId, `Failed to load logs: ${err.message}`);
    } finally {
      state.loadingLogIds.delete(checkId);
      if (state.openLogIds.has(checkId)) {
        renderChecks();
      }
    }
  }

  async function handlePingNow(checkId) {
    if (state.pingingIds.has(checkId)) return;
    state.pingingIds.add(checkId);
    renderChecks();

    try {
      const updated = await apiRequest(`/api/checks/${checkId}/run`, {
        method: "POST",
      });
      upsertCheck(updated);
      hideGlobalError();
      if (state.openLogIds.has(checkId)) {
        fetchCheckLogs(checkId, { silent: true });
      }
    } catch (err) {
      showGlobalError(`Ping failed: ${err.message}`);
    } finally {
      state.pingingIds.delete(checkId);
      renderAll();
    }
  }

  async function handleToggleActive(checkId, nextActive) {
    if (state.togglingIds.has(checkId)) return;
    state.togglingIds.add(checkId);
    renderChecks();

    try {
      const updated = await apiRequest(`/api/checks/${checkId}`, {
        method: "PATCH",
        body: JSON.stringify({ is_active: nextActive }),
      });
      upsertCheck(updated);
      hideGlobalError();
    } catch (err) {
      showGlobalError(`Update failed: ${err.message}`);
    } finally {
      state.togglingIds.delete(checkId);
      renderAll();
    }
  }

  function handleToggleLogs(checkId) {
    if (state.openLogIds.has(checkId)) {
      state.openLogIds.delete(checkId);
      renderChecks();
      return;
    }
    state.openLogIds.add(checkId);
    renderChecks();
    fetchCheckLogs(checkId);
  }

  async function handleDeleteCheck(checkId) {
    if (state.deletingIds.has(checkId)) return;
    state.deletingIds.add(checkId);
    renderChecks();

    try {
      await apiRequest(`/api/checks/${checkId}`, {
        method: "DELETE",
      });
      state.checks = state.checks.filter((c) => c.id !== checkId);
      state.confirmDeleteIds.delete(checkId);
      state.openLogIds.delete(checkId);
      state.logsByCheckId.delete(checkId);
      state.logErrorsByCheckId.delete(checkId);
      hideGlobalError();
    } catch (err) {
      showGlobalError(`Delete failed: ${err.message}`);
    } finally {
      state.deletingIds.delete(checkId);
      renderAll();
    }
  }

  // --- Form & Interval Presets ---

  function selectIntervalPreset(secondsOrCustom) {
    const chips = els.intervalPresets.querySelectorAll(".preset-chip");
    for (const chip of chips) {
      const isMatch = chip.dataset.seconds === String(secondsOrCustom);
      chip.classList.toggle("is-selected", isMatch);
    }

    if (secondsOrCustom === "custom") {
      state.isCustomInterval = true;
      els.customIntervalWrap.classList.remove("hidden");
      els.checkIntervalCustom.focus();
    } else {
      state.isCustomInterval = false;
      state.selectedIntervalSeconds = Number(secondsOrCustom);
      els.checkIntervalCustom.value = String(Math.round(state.selectedIntervalSeconds / 60));
      els.customIntervalWrap.classList.add("hidden");
    }
  }

  async function handleCreateSubmit(event) {
    event.preventDefault();
    if (state.isSubmitting) return;

    hideFormError();

    const name = els.checkName.value.trim();
    const url = els.checkUrl.value.trim();
    const method = els.checkMethod.value;
    const expectedStatus = Number.parseInt(els.checkExpectedStatus.value, 10);
    const timeoutSeconds = Number.parseInt(els.checkTimeout.value, 10);
    let intervalSeconds;

    if (!name) {
      showFormError("Name is required.");
      els.checkName.focus();
      return;
    }
    if (!url) {
      showFormError("Endpoint URL is required.");
      els.checkUrl.focus();
      return;
    }
    if (state.isCustomInterval) {
      const rawMinutes = els.checkIntervalCustom.value.trim();
      const customMinutes = /^\d+$/.test(rawMinutes) ? Number(rawMinutes) : Number.NaN;
      if (
        !Number.isInteger(customMinutes) ||
        customMinutes < MIN_INTERVAL_MINUTES ||
        customMinutes > MAX_INTERVAL_MINUTES ||
        customMinutes % INTERVAL_STEP_MINUTES !== 0
      ) {
        showFormError(
          `Check interval must be in ${INTERVAL_STEP_MINUTES}-minute increments between ${MIN_INTERVAL_MINUTES} and ${MAX_INTERVAL_MINUTES} minutes (24h).`
        );
        els.checkIntervalCustom.focus();
        return;
      }
      intervalSeconds = customMinutes * 60;
    } else {
      intervalSeconds = state.selectedIntervalSeconds;
      if (
        !Number.isInteger(intervalSeconds) ||
        intervalSeconds < MIN_INTERVAL_MINUTES * 60 ||
        intervalSeconds > MAX_INTERVAL_MINUTES * 60
      ) {
        showFormError(
          `Check interval must be between ${MIN_INTERVAL_MINUTES} and ${MAX_INTERVAL_MINUTES} minutes (24h).`
        );
        return;
      }
    }
    if (!Number.isInteger(expectedStatus) || expectedStatus < 100 || expectedStatus > 599) {
      showFormError("Expected status must be an HTTP status code between 100 and 599.");
      els.checkExpectedStatus.focus();
      return;
    }
    if (!Number.isInteger(timeoutSeconds) || timeoutSeconds < 1 || timeoutSeconds > 30) {
      showFormError("Timeout must be between 1 and 30 seconds.");
      els.checkTimeout.focus();
      return;
    }

    state.isSubmitting = true;
    els.submitCheckBtn.disabled = true;
    els.submitSpinner.classList.remove("hidden");
    els.submitBtnText.textContent = "Adding…";

    try {
      const created = await apiRequest("/api/checks", {
        method: "POST",
        body: JSON.stringify({
          name,
          url,
          method,
          interval_seconds: intervalSeconds,
          timeout_seconds: timeoutSeconds,
          expected_status: expectedStatus,
        }),
      });

      upsertCheck(created);
      renderAll();
      els.checkName.value = "";
      els.checkUrl.value = "";
      hideFormError();
    } catch (err) {
      showFormError(err.message);
    } finally {
      state.isSubmitting = false;
      els.submitCheckBtn.disabled = false;
      els.submitSpinner.classList.add("hidden");
      els.submitBtnText.textContent = "Add Health Check";
    }
  }

  // --- Polling & Event Wiring ---

  function restartPolling() {
    if (state.pollTimerId !== null) {
      window.clearInterval(state.pollTimerId);
    }
    state.pollTimerId = window.setInterval(() => {
      if (!document.hidden) {
        fetchChecks({ silent: true });
      }
    }, POLL_INTERVAL_MS);
  }

  function init() {
    els.refreshBtn.addEventListener("click", () => {
      fetchChecks();
      restartPolling();
    });

    els.globalErrorDismiss.addEventListener("click", hideGlobalError);
    els.formErrorDismiss.addEventListener("click", hideFormError);

    els.toggleFormBtn.addEventListener("click", () => {
      const isHidden = els.addCheckForm.classList.toggle("hidden");
      els.toggleFormBtn.textContent = isHidden ? "Expand" : "Collapse";
      els.toggleFormBtn.setAttribute("aria-expanded", String(!isHidden));
    });

    els.intervalPresets.addEventListener("click", (event) => {
      const chip = event.target.closest(".preset-chip");
      if (!chip) return;
      selectIntervalPreset(chip.dataset.seconds);
    });

    els.addCheckForm.addEventListener("submit", handleCreateSubmit);

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        fetchChecks({ silent: true });
      }
    });

    window.addEventListener("scroll", hideBarTooltip, { passive: true });

    fetchChecks();
    restartPolling();
  }

  init();
})();
