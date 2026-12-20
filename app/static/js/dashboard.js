(function () {
  var localPollIntervalMs = 15000;
  var fastPollIntervalMs = 1200;
  var tracker = window.TokenBIRefresh.createTracker();
  var pendingResume = false;
  var pollingFast = false;
  var timerId = null;
  var countdownTimerId = null;
  var tickTimerId = null;
  var toastTimerId = null;
  var syncing = false;
  var pageHidden = document.visibilityState === "hidden";
  var activeRequest = null;
  var requestSerial = 0;
  var layoutFrame = null;
  var lastCardKeys = {};

  var CODEX_SVG =
    '<svg viewBox="29 29 122 122" width="18" height="18" fill="currentColor">' +
      '<path d="M75.91 73.628V62.232c0-.96.36-1.68 1.199-2.16l22.912-13.194c3.119-1.8 6.838-2.639 10.676-2.639 14.394 0 23.511 11.157 23.511 23.032 0 .839 0 1.799-.12 2.758l-23.752-13.914c-1.439-.84-2.879-.84-4.318 0L75.91 73.627Zm53.499 44.383v-27.23c0-1.68-.72-2.88-2.159-3.719L97.142 69.55l9.836-5.638c.839-.48 1.559-.48 2.399 0l22.912 13.195c6.598 3.839 11.035 11.995 11.035 19.912 0 9.116-5.397 17.513-13.915 20.992v.001Zm-60.577-23.99-9.836-5.758c-.84-.48-1.2-1.2-1.2-2.16v-26.39c0-12.834 9.837-22.55 23.152-22.55 5.039 0 9.716 1.679 13.676 4.678L70.993 55.516c-1.44.84-2.16 2.039-2.16 3.719v34.787-.002Zm21.173 12.234L75.91 98.339V81.546l14.095-7.917 14.094 7.917v16.793l-14.094 7.916Zm9.056 36.467c-5.038 0-9.716-1.68-13.675-4.678l23.631-13.676c1.439-.839 2.159-2.038 2.159-3.718V85.863l9.956 5.757c.84.48 1.2 1.2 1.2 2.16v26.389c0 12.835-9.957 22.552-23.27 22.552v.001Zm-28.43-26.75L47.72 102.778c-6.599-3.84-11.036-11.996-11.036-19.913 0-9.236 5.518-17.513 14.034-20.992v27.35c0 1.68.72 2.879 2.16 3.718l29.989 17.393-9.837 5.638c-.84.48-1.56.48-2.399 0Zm-1.318 19.673c-13.555 0-23.512-10.196-23.512-22.792 0-.959.12-1.919.24-2.879l23.63 13.675c1.44.84 2.88.84 4.32 0l30.108-17.392v11.395c0 .96-.361 1.68-1.2 2.16l-22.912 13.194c-3.119 1.8-6.837 2.639-10.675 2.639Zm29.748 14.274c14.515 0 26.63-10.316 29.39-23.991 13.434-3.479 22.071-16.074 22.071-28.91 0-8.396-3.598-16.553-10.076-22.43.6-2.52.96-5.039.96-7.557 0-17.153-13.915-29.99-29.989-29.99-3.239 0-6.358.48-9.477 1.56-5.398-5.278-12.835-8.637-20.992-8.637-14.515 0-26.63 10.316-29.39 23.991-13.434 3.48-22.07 16.074-22.07 28.91 0 8.396 3.598 16.553 10.075 22.431-.6 2.519-.96 5.038-.96 7.556 0 17.154 13.915 29.989 29.99 29.989 3.238 0 6.357-.479 9.476-1.559 5.397 5.278 12.835 8.637 20.992 8.637Z"/>' +
    "</svg>";

  function pad2(value) {
    var s = String(value);
    return s.length < 2 ? "0" + s : s;
  }

  function queryParam(name) {
    var search = window.location.search || "";
    var re = new RegExp("[?&]" + name + "=([^&]*)");
    var m = search.match(re);
    return m ? decodeURIComponent(m[1].replace(/\+/g, " ")) : "";
  }

  function scheduleLayout() {
    if (layoutFrame !== null) return;
    var raf = window.requestAnimationFrame || function (cb) { return window.setTimeout(cb, 16); };
    layoutFrame = raf(function () {
      layoutFrame = null;
      var viewport = window.visualViewport;
      if (!viewport || Math.abs(viewport.scale - 1) < 0.01) {
        var height = Math.floor(viewport ? viewport.height : window.innerHeight);
        if (height > 0 && document.documentElement.style.getPropertyValue("--viewport-height") !== height + "px") {
          document.documentElement.style.setProperty("--viewport-height", height + "px");
        }
      }
    });
  }

  function bindLayout() {
    window.addEventListener("resize", scheduleLayout);
    window.addEventListener("orientationchange", scheduleLayout);
    window.addEventListener("pageshow", scheduleLayout);
    if (window.visualViewport) window.visualViewport.addEventListener("resize", scheduleLayout);
    if (window.ResizeObserver) {
      var observer = new ResizeObserver(scheduleLayout);
      var topbar = document.querySelector(".topbar");
      var main = document.querySelector(".main");
      if (topbar) observer.observe(topbar);
      if (main) observer.observe(main);
    }
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(scheduleLayout);
    scheduleLayout();
  }

  function applyStandaloneMode() {
    var isStandalone =
      (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) ||
      window.navigator.standalone === true;
    if (isStandalone) {
      document.documentElement.classList.add("standalone");
      document.body.classList.add("standalone");
    }
  }

  function formatRelativeDuration(targetDate) {
    if (!targetDate || isNaN(targetDate.getTime())) return "";
    var deltaMs = targetDate.getTime() - Date.now();
    if (deltaMs <= 0) return "等待更新";
    if (deltaMs <= 60000) return "即将重置";
    var totalMinutes = Math.floor(deltaMs / 60000);
    var days = Math.floor(totalMinutes / 1440);
    var hours = Math.floor((totalMinutes % 1440) / 60);
    var minutes = totalMinutes % 60;
    var parts = [];
    if (days > 0) parts.push(days + "d");
    if (hours > 0) parts.push(hours + "h");
    if (minutes > 0 && days === 0) parts.push(minutes + "m");
    return parts.slice(0, 2).join(" ") || "即将重置";
  }

  function formatLastSync(targetDate) {
    if (!targetDate || isNaN(targetDate.getTime())) return "等待首次同步";
    var deltaMs = Date.now() - targetDate.getTime();
    if (deltaMs < 60000) return "最近同步：刚刚";
    var deltaMinutes = Math.floor(deltaMs / 60000);
    if (deltaMinutes < 60) return "最近同步：" + deltaMinutes + " 分钟前";
    return "最近同步：" + pad2(targetDate.getHours()) + ":" + pad2(targetDate.getMinutes());
  }

  function dashboardApiUrl(forceRefresh, swr) {
    var accountId = document.body.getAttribute("data-dashboard-account-id") || queryParam("account_id") || "";
    var url = forceRefresh ? "/api/v1/dashboard/refresh" : "/api/v1/dashboard";
    if (forceRefresh) url += "?async_mode=1";
    else if (swr) url += "?swr=1";
    if (accountId) url += (url.indexOf("?") < 0 ? "?" : "&") + "account_id=" + encodeURIComponent(accountId);
    return url;
  }

  function remainingValue(metric) {
    if (!metric || metric.remaining_pct === null || metric.remaining_pct === undefined) return null;
    var remaining = Number(metric.remaining_pct);
    if (isNaN(remaining) || !isFinite(remaining)) return null;
    return Math.max(0, Math.min(100, remaining));
  }

  function getToneClass(remaining) {
    if (remaining === null || remaining === undefined || isNaN(remaining)) return "tone-unknown";
    if (remaining <= 10) return "tone-critical";
    if (remaining <= 25) return "tone-warn";
    return "tone-normal";
  }

  function sourceLabel(sourceType) {
    var labels = {
      oauth: "OAuth",
      cli_rpc: "CLI RPC",
      cli: "CLI",
      web_session: "Web Session",
      dom_fallback: "Web 页面兼容",
      local_snapshot: "本地测试数据"
    };
    return labels[sourceType] || "等待同步";
  }

  function metricMinutes(metric) {
    if (!metric) return null;
    if (metric.window_minutes !== null && metric.window_minutes !== undefined) return Number(metric.window_minutes);
    if (metric.window_seconds !== null && metric.window_seconds !== undefined) {
      return Math.max(1, Math.floor(Number(metric.window_seconds) / 60));
    }
    return null;
  }

  function normalizeCodexMetrics(metrics) {
    if (!Array.isArray(metrics)) return [];
    var seen = {};
    var result = [];
    for (var i = 0; i < metrics.length; i++) {
      var m = metrics[i];
      if (!m) continue;
      var type = String(m.metric_type || "").toLowerCase();
      var label = String(m.label || "").toLowerCase();
      var minutes = metricMinutes(m);
      var normalizedType = null;
      if (type === "session" || minutes === 300 || label.indexOf("5h") !== -1 || label.indexOf("5 h") !== -1) {
        normalizedType = "session";
      } else if (type === "weekly" || minutes === 10080 || label.indexOf("weekly") !== -1 || label.indexOf("week") !== -1 || label.indexOf("周") !== -1) {
        normalizedType = "weekly";
      }
      if (!normalizedType || seen[normalizedType]) continue;
      seen[normalizedType] = true;
      result.push({
        key: m.key || "codex:codex:" + normalizedType,
        metric_type: normalizedType,
        label: normalizedType === "session" ? "5h" : "7d",
        remaining_pct: remainingValue(m),
        reset_at: m.reset_at || null
      });
    }
    return result;
  }

  function flattenProviderGroups(provider) {
    if (!provider || !Array.isArray(provider.groups)) return [];
    var rows = [];
    for (var g = 0; g < provider.groups.length; g++) {
      var group = provider.groups[g];
      if (!group || !Array.isArray(group.metrics)) continue;
      for (var i = 0; i < group.metrics.length; i++) {
        var m = group.metrics[i];
        if (!m) continue;
        rows.push({
          key: m.key || (provider.provider_id || "provider") + ":" + (group.group_id || g) + ":" + (m.metric_type || i),
          metric_type: m.metric_type || String(i),
          label: m.label || m.metric_type || "",
          remaining_pct: remainingValue(m),
          reset_at: m.reset_at || null
        });
      }
    }
    return rows;
  }

  function formatStoredResets(credits) {
    if (!credits || typeof credits.available_count !== "number" || credits.available_count <= 0) return "";
    var list = Array.isArray(credits.expires_at) ? credits.expires_at : [];
    var now = Date.now();
    var dates = [];
    for (var i = 0; i < list.length; i++) {
      var ts = Date.parse(list[i]);
      if (!isNaN(ts) && ts > now) dates.push(ts);
    }
    dates.sort(function (a, b) { return a - b; });
    var labels = [];
    for (var j = 0; j < Math.min(dates.length, credits.available_count); j++) {
      var text = formatRelativeDuration(new Date(dates[j]));
      if (text) labels.push(text === "即将重置" ? "不足 1m" : text);
    }
    return labels.join(" · ");
  }

  function showToast(message, danger) {
    var toast = document.querySelector("[data-toast]");
    if (!toast) return;
    window.clearTimeout(toastTimerId);
    toast.textContent = message;
    toast.className = "toast show" + (danger ? " danger" : "");
    toastTimerId = window.setTimeout(function () { toast.className = "toast"; }, 2600);
  }

  function setSyncing(next) {
    syncing = next;
    var button = document.querySelector("[data-refresh-link]");
    var label = document.querySelector("[data-refresh-label]");
    if (button) button.setAttribute("aria-busy", next ? "true" : "false");
    if (label) label.textContent = next ? "同步中…" : "同步额度";
  }

  function setMessageBanner(message) {
    var main = document.querySelector(".main");
    var banner = document.querySelector("[data-message-banner]");
    if (!message) {
      if (banner && banner.parentNode) banner.parentNode.removeChild(banner);
      scheduleLayout();
      return;
    }
    if (!banner && main) {
      banner = document.createElement("div");
      banner.className = "message-banner";
      banner.setAttribute("data-message-banner", "true");
      main.insertBefore(banner, main.firstChild);
    }
    if (banner) banner.textContent = message;
    scheduleLayout();
  }

  function buildQuotaRowEl(row, includeLegacyAttr) {
    var pct = row.remaining_pct;
    var div = document.createElement("div");
    div.className = "quota-row " + getToneClass(pct);
    div.setAttribute("data-metric-key", row.key);
    if (includeLegacyAttr) div.setAttribute("data-metric-card", row.metric_type);

    var labelEl = document.createElement("span");
    labelEl.className = "row-label";
    labelEl.setAttribute("data-metric-title", "");
    labelEl.textContent = row.label;

    var cdEl = document.createElement("span");
    cdEl.className = "row-countdown num";
    cdEl.setAttribute("data-reset-copy", "");
    if (row.reset_at) {
      cdEl.setAttribute("data-reset-at", row.reset_at);
      cdEl.textContent = formatRelativeDuration(new Date(row.reset_at));
    }

    var track = document.createElement("div");
    track.className = "row-track";
    track.setAttribute("aria-hidden", "true");
    var fill = document.createElement("div");
    fill.className = "row-fill" + (pct !== null && pct > 0 && pct <= 10 ? " is-dot" : "");
    fill.style.width = (pct === null ? 0 : pct) + "%";
    track.appendChild(fill);

    var pctEl = document.createElement("span");
    pctEl.className = "row-pct num";
    pctEl.setAttribute("data-metric-percent", "");
    pctEl.textContent = pct === null ? "—" : pct + "%";

    div.appendChild(labelEl);
    div.appendChild(cdEl);
    div.appendChild(track);
    div.appendChild(pctEl);
    return div;
  }

  function buildProviderCardEl(cfg) {
    var article = document.createElement("article");
    article.className = "provider-section";
    article.setAttribute("data-provider-card", cfg.id);
    article.setAttribute("aria-label", cfg.name + " 额度");

    var head = document.createElement("div");
    head.className = "provider-head";
    var titleWrap = document.createElement("div");
    titleWrap.className = "provider-title-wrap";
    var iconWrap = document.createElement("span");
    iconWrap.className = "provider-icon";
    iconWrap.setAttribute("aria-hidden", "true");
    if (cfg.id === "codex") {
      iconWrap.innerHTML = CODEX_SVG;
    } else {
      var img = document.createElement("img");
      img.src = document.body.getAttribute("data-agy-icon-url") || "/static/img/provider-antigravity.png";
      img.width = 18;
      img.height = 18;
      img.alt = "";
      iconWrap.appendChild(img);
    }
    var nameEl = document.createElement("h2");
    nameEl.className = "provider-name";
    nameEl.textContent = cfg.name;
    var tagEl = document.createElement("span");
    tagEl.className = "provider-tag";
    tagEl.setAttribute("data-provider-tag", cfg.id);
    tagEl.textContent = cfg.tag || "";
    titleWrap.appendChild(iconWrap);
    titleWrap.appendChild(nameEl);
    titleWrap.appendChild(tagEl);
    head.appendChild(titleWrap);

    var badgeEl = document.createElement("span");
    badgeEl.className = "provider-badge";
    badgeEl.setAttribute("data-provider-badge", cfg.id);
    head.appendChild(badgeEl);
    updateBadge(head, cfg);

    var card = document.createElement("div");
    card.className = "quota-group-card";
    card.setAttribute("data-provider-body", cfg.id);

    if (cfg.rows.length > 0) {
      var rowsWrap = document.createElement("div");
      rowsWrap.className = "quota-rows";
      rowsWrap.setAttribute("data-provider-rows", cfg.id);
      for (var i = 0; i < cfg.rows.length; i++) {
        rowsWrap.appendChild(buildQuotaRowEl(cfg.rows[i], cfg.id === "codex"));
      }
      card.appendChild(rowsWrap);
      if (cfg.resetsText) {
        var resetsEl = document.createElement("div");
        resetsEl.className = "card-resets";
        resetsEl.innerHTML = '<span>存储重置</span><span class="card-resets-times num"></span>';
        resetsEl.querySelector(".card-resets-times").textContent = cfg.resetsText;
        card.appendChild(resetsEl);
      }
    } else {
      var emptyInline = document.createElement("div");
      emptyInline.className = "provider-empty-inline";
      var span = document.createElement("span");
      span.textContent = cfg.emptyText;
      emptyInline.appendChild(span);
      card.appendChild(emptyInline);
    }

    article.appendChild(head);
    article.appendChild(card);
    return article;
  }

  function updateBadge(article, cfg) {
    var badge = article.querySelector("[data-provider-badge]");
    if (badge.textContent !== cfg.badge) badge.textContent = cfg.badge;
    badge.hidden = !cfg.badge;
    badge.className = "provider-badge" + (cfg.syncing ? " syncing" : "");
  }

  function renderProviders(payload, codexSyncing, waitingForCodex) {
    var main = document.querySelector(".main");
    if (!main) return false;

    var codexRows = normalizeCodexMetrics(payload.metrics || []);
    var agy = payload.providers && payload.providers.antigravity ? payload.providers.antigravity : null;
    var showAgy = Boolean(agy && agy.enabled !== false && agy.availability !== "disabled" && agy.availability !== "not_installed");
    var verified = showAgy && agy.availability === "available" && !agy.unverified_preview;
    var agyRows = verified ? flattenProviderGroups(agy) : [];

    var cards = [];
    if (codexRows.length > 0 || codexSyncing || showAgy) {
      cards.push({
        id: "codex",
        name: "Codex",
        syncing: codexSyncing,
        tag: payload.account && payload.account.masked_email ? payload.account.masked_email : waitingForCodex ? "同步中" : "未连接",
        badge: codexSyncing ? "更新中…" : payload.state === "stale" && codexRows.length ? "上次记录" : "",
        rows: codexRows,
        resetsText: codexRows.length ? formatStoredResets(payload.reset_credits) : "",
        emptyText: waitingForCodex ? "等待同步 Codex 额度" : "未连接 Codex 账号，请在 Mac 端登录后查看额度。"
      });
    }
    if (showAgy) {
      var stale = agy.state === "stale" && agyRows.length > 0;
      var agyBadge = stale ? (agy.syncing ? "上次数据 · 更新中…" : "上次记录") : (agy.syncing ? "更新中…" : "");
      cards.push({
        id: "antigravity",
        name: "Antigravity",
        tag: (verified && agy.account_label) || "CLI",
        syncing: agy.syncing,
        badge: agyBadge,
        rows: agyRows,
        resetsText: "",
        emptyText: agy.message || "等待同步 Antigravity 额度"
      });
    }

    var existingGrid = document.querySelector("[data-provider-grid]");
    var existingEmpty = document.querySelector("[data-empty-state]");

    if (!cards.length) {
      lastCardKeys = {};
      if (existingGrid && existingGrid.parentNode) existingGrid.parentNode.removeChild(existingGrid);
      if (!existingEmpty) {
        var empty = document.createElement("div");
        empty.className = "empty-state";
        empty.setAttribute("data-empty-state", "true");
        empty.innerHTML = "<strong>等待额度数据</strong><span>完成账号登录后，Token BI 将展示官方返回的额度窗口。</span>";
        main.appendChild(empty);
      }
      return false;
    }

    if (existingEmpty && existingEmpty.parentNode) existingEmpty.parentNode.removeChild(existingEmpty);
    var grid = existingGrid;
    if (!grid) {
      grid = document.createElement("section");
      grid.setAttribute("data-provider-grid", "true");
      main.appendChild(grid);
    }
    var desiredClass = "provider-grid" + (cards.length === 1 ? " single" : "");
    if (grid.className !== desiredClass) grid.className = desiredClass;

    var desiredIds = {};
    for (var d = 0; d < cards.length; d++) desiredIds[cards[d].id] = true;
    var existingCards = grid.querySelectorAll("[data-provider-card]");
    for (var r = 0; r < existingCards.length; r++) {
      var existingId = existingCards[r].getAttribute("data-provider-card");
      if (!desiredIds[existingId]) {
        if (existingCards[r].parentNode === grid) grid.removeChild(existingCards[r]);
        delete lastCardKeys[existingId];
      }
    }

    for (var i = 0; i < cards.length; i++) {
      var cardCfg = cards[i];
      var cardKey = JSON.stringify([cardCfg.tag, cardCfg.rows, cardCfg.resetsText, cardCfg.rows.length ? "" : cardCfg.emptyText]);
      var currentCard = grid.querySelector('[data-provider-card="' + cardCfg.id + '"]');
      if (currentCard && lastCardKeys[cardCfg.id] === cardKey) {
        updateBadge(currentCard, cardCfg);
        if (grid.children[i] !== currentCard) {
          grid.insertBefore(currentCard, grid.children[i] || null);
        }
        continue;
      }
      var built = buildProviderCardEl(cardCfg);
      if (currentCard && currentCard.parentNode === grid) {
        grid.replaceChild(built, currentCard);
      } else {
        grid.insertBefore(built, grid.children[i] || null);
      }
      lastCardKeys[cardCfg.id] = cardKey;
    }

  }

  function updateDashboard(payload) {
    if (!payload) return false;
    if (payload.account && payload.account.account_id) {
      document.body.setAttribute("data-dashboard-account-id", payload.account.account_id);
    } else {
      document.body.removeAttribute("data-dashboard-account-id");
    }
    var providers = payload.providers || {};
    var codexSyncing = Boolean(providers.codex && providers.codex.syncing);
    var waitingForCodex = codexSyncing && payload.state !== "reauth_required" && payload.state !== "source_changed";
    var accountName = document.querySelector("[data-account-name]");
    if (accountName) accountName.textContent = payload.account && payload.account.masked_email ? payload.account.masked_email : waitingForCodex ? "同步中" : "未登录";
    var sourceLabelNode = document.querySelector("[data-source-label]");
    if (sourceLabelNode) sourceLabelNode.textContent = sourceLabel(payload.summary && payload.summary.source_type);
    var sourceDetailNode = document.querySelector("[data-source-detail]");
    if (sourceDetailNode) {
      sourceDetailNode.textContent = payload.state === "ready" ? "已连接" : "待同步";
    }
    var sourceDot = document.querySelector("[data-source-dot]");
    if (sourceDot) sourceDot.className = "health-dot state-" + (payload.state || "empty");
    var lastSync = document.querySelector("[data-last-sync]");
    if (lastSync) {
      var lastSuccessAt = payload.summary && (payload.summary.last_success_at || payload.summary.updated_at);
      if (lastSuccessAt) {
        lastSync.setAttribute("data-updated-at", lastSuccessAt);
        lastSync.textContent = formatLastSync(new Date(lastSuccessAt));
      } else {
        lastSync.removeAttribute("data-updated-at");
        lastSync.textContent = "等待首次同步";
      }
    }
    setMessageBanner(payload.message || "");
    renderProviders(payload, codexSyncing, waitingForCodex);
    var nextSyncAt = payload.summary && payload.summary.next_sync_at;
    if (nextSyncAt) startCountdown(new Date(nextSyncAt).getTime(), "");
    else {
      window.clearInterval(countdownTimerId);
      var countdown = document.querySelector("[data-refresh-countdown]");
      if (countdown) countdown.textContent = "--:--";
    }
    scheduleLayout();
    return Boolean(codexSyncing || (providers.antigravity && providers.antigravity.syncing));
  }

  function tickResets() {
    var nodes = document.querySelectorAll("[data-reset-at]");
    for (var i = 0; i < nodes.length; i++) {
      var raw = nodes[i].getAttribute("data-reset-at");
      if (!raw) continue;
      var next = formatRelativeDuration(new Date(raw));
      if (nodes[i].textContent !== next) nodes[i].textContent = next;
    }
  }

  function isPageHidden() {
    return pageHidden || document.visibilityState === "hidden";
  }

  function tickClockLabels() {
    var lastSync = document.querySelector("[data-last-sync][data-updated-at]");
    if (lastSync) {
      var nextSyncText = formatLastSync(new Date(lastSync.getAttribute("data-updated-at")));
      if (lastSync.textContent !== nextSyncText) lastSync.textContent = nextSyncText;
    }
    tickResets();
  }

  function startTickTimer() {
    if (tickTimerId || isPageHidden()) return;
    tickTimerId = window.setInterval(tickClockLabels, 1000);
  }

  function startCountdown(deadlineMs, prefix) {
    var countdownNode = document.querySelector("[data-refresh-countdown]");
    if (!countdownNode) return;
    function renderCountdown() {
      var remainingMs = Math.max(deadlineMs - Date.now(), 0);
      var totalSeconds = Math.ceil(remainingMs / 1000);
      countdownNode.textContent = (prefix || "") + pad2(Math.floor(totalSeconds / 60)) + ":" + pad2(totalSeconds % 60);
    }
    if (countdownTimerId) {
      window.clearInterval(countdownTimerId);
      countdownTimerId = null;
    }
    renderCountdown();
    if (!isPageHidden()) {
      countdownTimerId = window.setInterval(renderCountdown, 1000);
    }
  }

  function scheduleRefresh(delayMs) {
    if (timerId) {
      window.clearTimeout(timerId);
      timerId = null;
    }
    if (isPageHidden()) return;
    timerId = window.setTimeout(function () { fetchDashboard(); }, delayMs);
  }

  function pauseTimers() {
    pageHidden = true;
    pendingResume = false;
    if (timerId) {
      window.clearTimeout(timerId);
      timerId = null;
    }
    if (countdownTimerId) {
      window.clearInterval(countdownTimerId);
      countdownTimerId = null;
    }
    if (tickTimerId) {
      window.clearInterval(tickTimerId);
      tickTimerId = null;
    }
    if (activeRequest && !activeRequest.forceRefresh) {
      activeRequest.cancel();
      activeRequest = null;
    }
  }

  function resumeTimers() {
    if (!pageHidden) return;
    pageHidden = false;
    startTickTimer();
    tickClockLabels();
    fetchDashboard({ resume: true });
  }

  function sendJsonRequest(url, method, timeoutMs, onDone, onFail) {
    var settled = false;
    var controller = typeof window.AbortController === "function" ? new window.AbortController() : null;
    var xhr = null;
    var timeoutId = window.setTimeout(function () {
      if (settled) return;
      settled = true;
      if (controller) controller.abort();
      if (xhr) xhr.abort();
      onFail(new Error("请求超时"));
    }, timeoutMs);

    function finish(err, data) {
      if (settled) return;
      settled = true;
      window.clearTimeout(timeoutId);
      if (err) onFail(err);
      else onDone(data);
    }

    if (typeof window.fetch === "function") {
      window.fetch(url, {
        method: method,
        headers: { Accept: "application/json" },
        cache: "no-store",
        signal: controller ? controller.signal : undefined
      }).then(function (response) {
        if (!response.ok) throw new Error("Dashboard refresh failed: " + response.status);
        return response.json();
      }).then(function (json) {
        finish(null, json);
      }, function (err) {
        finish(err || new Error("网络请求失败"));
      });
    } else {
      xhr = new window.XMLHttpRequest();
      xhr.open(method, url, true);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) return;
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            finish(null, JSON.parse(xhr.responseText));
          } catch (parseErr) {
            finish(parseErr);
          }
        } else {
          finish(new Error("Dashboard refresh failed: " + xhr.status));
        }
      };
      xhr.onerror = function () { finish(new Error("网络请求失败")); };
      xhr.send(null);
    }

    return function cancel() {
      if (settled) return;
      settled = true;
      window.clearTimeout(timeoutId);
      if (controller) controller.abort();
      if (xhr) xhr.abort();
    };
  }

  function afterRequest() {
    if (pendingResume && !isPageHidden()) {
      pendingResume = false;
      fetchDashboard({ resume: true });
    } else scheduleRefresh(pollingFast ? fastPollIntervalMs : localPollIntervalMs);
  }

  function fetchDashboard(options) {
    var forceRefresh = Boolean(options && options.forceRefresh);
    var isResume = Boolean(options && options.resume);
    if (isPageHidden() && !forceRefresh && !isResume) return;
    if (forceRefresh && syncing) { showToast("正在同步，请稍候"); return; }
    if (activeRequest) {
      if (!forceRefresh && !isResume) return;
      if (activeRequest.forceRefresh) { pendingResume = isResume; return; }
      activeRequest.cancel();
    }
    window.clearTimeout(timerId);
    timerId = null;
    var serial = ++requestSerial;
    var timeoutMs = forceRefresh ? 50000 : 8000;
    if (forceRefresh) {
      setSyncing(true);
      showToast("正在更新额度…");
    }

    var cancelFn = sendJsonRequest(
      dashboardApiUrl(forceRefresh, isResume),
      forceRefresh ? "POST" : "GET",
      timeoutMs,
      function (payload) {
        if (serial !== requestSerial) return;
        activeRequest = null;
        if (forceRefresh) setSyncing(false);
        if (!payload || !payload.state || !Array.isArray(payload.metrics)) {
          handleFetchError(forceRefresh);
          afterRequest();
          return;
        }
        pollingFast = updateDashboard(payload);
        if (forceRefresh && payload.refresh_requests) {
          showToast(tracker.begin(payload.refresh_requests));
        } else if (forceRefresh) {
          tracker.reset();
          var legacy = window.TokenBIRefresh.legacyFeedback(
            payload, payload.reset_credits, sourceLabel(payload.summary && payload.summary.source_type)
          );
          showToast(legacy.message, legacy.danger);
        }
        var outcome = tracker.settle(payload);
        if (outcome) showToast(outcome.message, outcome.danger);
        afterRequest();
      },
      function () {
        if (serial !== requestSerial) return;
        activeRequest = null;
        if (forceRefresh) setSyncing(false);
        handleFetchError(forceRefresh);
        afterRequest();
      }
    );

    activeRequest = { cancel: cancelFn, forceRefresh: forceRefresh };
  }

  function handleFetchError(forceRefresh) {
    pollingFast = false;
    var cards = document.querySelectorAll("[data-provider-card]");
    for (var i = 0; i < cards.length; i++) {
      var card = cards[i];
      if (card.querySelector("[data-provider-badge].syncing")) {
        updateBadge(card, { syncing: false, badge: card.querySelector("[data-metric-key]") ? "上次记录" : "" });
      }
    }
    var toast = document.querySelector("[data-toast]");
    if (toast && (toast.textContent === "正在更新额度…" || toast.textContent === "正在同步，请稍候")) {
      toast.className = "toast";
      toast.textContent = "";
    }
    setMessageBanner("连接中断，Token BI 会自动重试并保留上次成功数据。");
    var sourceDot = document.querySelector("[data-source-dot]");
    var sourceDetail = document.querySelector("[data-source-detail]");
    if (sourceDot) sourceDot.className = "health-dot state-stale";
    if (sourceDetail) sourceDetail.textContent = "连接中断";
    if (forceRefresh) showToast("同步失败，已保留上次成功数据", true);
  }

  function bindRefreshButton() {
    var refreshButton = document.querySelector("[data-refresh-link]");
    if (!refreshButton) return;
    refreshButton.addEventListener("click", function () { fetchDashboard({ forceRefresh: true }); });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") pauseTimers();
    else if (document.visibilityState === "visible") resumeTimers();
  });
  window.addEventListener("pagehide", function () { pauseTimers(); });
  window.addEventListener("online", function () {
    fetchDashboard();
  });
  window.addEventListener("pageshow", function (event) {
    if (event.persisted || pageHidden) resumeTimers();
  });

  applyStandaloneMode();
  bindLayout();
  bindRefreshButton();
  tickClockLabels();
  if (!isPageHidden()) {
    startTickTimer();
    fetchDashboard({ resume: true });
  }
})();
