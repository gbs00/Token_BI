(function () {
  var localPollIntervalMs = 15000;
  var fastPollIntervalMs = 1200;
  var tracker = window.TokenBIRefresh.createTracker();
  var pendingResume = false;
  var deferredRetry = false;
  var pollingFast = false;
  var timerId = null;
  var uiTimerId = null;
  var toastTimerId = null;
  var nextSyncDeadlineMs = null;
  var countdownPrefix = "";
  var syncing = false;
  var disconnected = false;
  var pageHidden = document.visibilityState === "hidden";
  var activeRequest = null;
  var requestSerial = 0;
  var layoutFrame = null;
  var lastEtag = null;
  var lastEtagKey = "";
  var lastPayload = null;
  var cacheEpoch = 0;
  var access = document.body.getAttribute("data-account-access");
  var verifiedAccount = document.body.getAttribute("data-dashboard-account-id") || "";
  var initialAccount = !verifiedAccount && (access === null || access === "unknown") ? queryParam("account_id") : "";
  var generations = { codex: 0, antigravity: 0 };
  var admitted = {
    codex: !!document.querySelector("[data-metric-card]"),
    antigravity: !!document.querySelector('[data-provider-card="antigravity"]')
  };
  var unsupportedHint = "暂无可展示的 5h / 7d 额度";
  var agyWaitingHint = "等待同步 Antigravity 额度";
  var emptyHints = {
    codex: initialCodexHint(),
    antigravity: hasUnsupportedHint("antigravity") ? unsupportedHint : agyWaitingHint
  };
  var tracked = null;
  var trustedResets = null;
  var damagedResets = null;
  var resetSnapshot = null;
  var visibleStates = ["ready", "stale", "rate_limited"];
  var health = {
    ready: "已连接", stale: "上次数据", rate_limited: "受限等待", reauth_required: "需重新登录",
    empty: "等待首次同步", error: "同步错误", source_changed: "来源或身份变化"
  };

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
    try { return m ? decodeURIComponent(m[1].replace(/\+/g, " ")) : ""; }
    catch (err) { return ""; }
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
      if (resetSnapshot) fitResetLine(resetSnapshot);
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

  function accountKey() {
    return document.body.getAttribute("data-dashboard-account-id") || verifiedAccount || initialAccount;
  }

  function dashboardApiUrl(forceRefresh, swr, accountId) {
    var url = forceRefresh ? "/api/v1/dashboard/refresh" : "/api/v1/dashboard";
    if (forceRefresh) url += "?async_mode=1";
    else if (swr) url += "?swr=1";
    if (accountId) url += (url.indexOf("?") < 0 ? "?" : "&") + "account_id=" + encodeURIComponent(accountId);
    return url;
  }

  function owns(obj, key) {
    return typeof key === "string" && !!obj && Object.prototype.hasOwnProperty.call(obj, key);
  }

  function record(value) {
    return !!value && typeof value === "object" && !Array.isArray(value);
  }

  function string(value) {
    return typeof value === "string" ? value.trim() : "";
  }

  function setText(element, value) {
    if (element.textContent !== value) element.textContent = value;
  }

  function setAttr(element, key, value) {
    if (value === null) {
      if (element.hasAttribute(key)) element.removeAttribute(key);
    } else if (element.getAttribute(key) !== value) element.setAttribute(key, value);
  }

  function remove(element) {
    if (element && element.parentNode) element.parentNode.removeChild(element);
  }

  function append(parent, tag, cls, key, value) {
    var element = document.createElement(tag);
    element.className = cls;
    if (key) element.setAttribute(key, value || "");
    parent.appendChild(element);
    return element;
  }

  // Reject calendar rollover and zone-less dates before calling the shared reset formatter.
  function timeMs(value) {
    var parts = typeof value === "string" &&
      /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|([+-])(\d\d):(\d\d))$/.exec(value);
    if (!parts) return null;
    var year = +parts[1], month = +parts[2], day = +parts[3];
    var hours = +parts[4], minutes = +parts[5], seconds = +parts[6];
    var offsetHours = +(parts[10] || 0), offsetMinutes = +(parts[11] || 0);
    if (!year || month < 1 || month > 12 || day < 1 || hours > 23 || minutes > 59 || seconds > 59 ||
        offsetHours > 14 || offsetMinutes > 59 || (offsetHours === 14 && offsetMinutes)) return null;
    var date = new Date(0);
    date.setUTCFullYear(year, month - 1, day);
    if (date.getUTCMonth() !== month - 1) return null;
    date.setUTCHours(hours, minutes, seconds, +((parts[7] || "") + "000").slice(0, 3));
    var offset = (offsetHours * 60 + offsetMinutes) * (parts[9] === "-" ? -1 : 1);
    return date.getTime() - offset * 60000;
  }

  // Keep valid server spellings on DOM nodes; only the reset fingerprint needs normalized UTC.
  function validTime(value) {
    return timeMs(value) === null ? null : value;
  }

  function utcTime(value) {
    var ms = timeMs(value);
    return ms === null ? null : new Date(ms).toISOString();
  }

  function localTime(value) {
    var dt = new Date(value);
    return dt.getFullYear() + "-" + pad2(dt.getMonth() + 1) + "-" + pad2(dt.getDate()) +
      " " + pad2(dt.getHours()) + ":" + pad2(dt.getMinutes()) + ":" + pad2(dt.getSeconds());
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
    return owns(labels, sourceType) ? labels[sourceType] : "等待同步";
  }

  function legacyWindow(metric) {
    var m = metric.window_minutes, s = metric.window_seconds;
    if (m == null && s == null) {
      var label = string(metric.label).split("·").pop().trim().toLowerCase();
      if (["5h", "5 h", "5h 额度"].indexOf(label) >= 0) return "session";
      if (["7d", "7 d", "week", "weekly", "周额度"].indexOf(label) >= 0) return "weekly";
    } else if ((m == null || m === 300) && (s == null || s === 18000)) return "session";
    else if ((m == null || m === 10080) && (s == null || s === 604800)) return "weekly";
    return "";
  }

  // The slots, not the order or keys in a response, own the DOM nodes.
  function normalizeWindows(metrics) {
    var slots = { session: null, weekly: null };
    if (!Array.isArray(metrics)) return null;
    for (var pass = 0; pass < 2; pass++) {
      for (var i = 0; i < metrics.length; i++) {
        var m = metrics[i];
        if (!record(m) || (m.metric_type != null && typeof m.metric_type !== "string")) continue;
        var type = string(m.metric_type).toLowerCase();
        if (pass && !type) type = legacyWindow(m);
        if (!owns(slots, type) || slots[type]) continue;
        var value = m.remaining_pct;
        slots[type] = {
          remaining_pct: typeof value === "number" && isFinite(value) ? Math.min(100, Math.max(0, value)) : null,
          reset_at: validTime(m.reset_at)
        };
      }
    }
    return slots.session || slots.weekly ? slots : null;
  }

  function normalizeCodexMetrics(metrics) {
    var slots = normalizeWindows(metrics);
    return slots ? [{ key: "codex", name: "", slots: slots }] : [];
  }

  function normalizeAgyGroups(groups) {
    var buckets = [[], [], []], counts = Object.create(null), index = 0;
    if (!Array.isArray(groups)) return [];
    groups.forEach(function (group) {
      var slots = record(group) && normalizeWindows(group.metrics);
      if (!slots) return;
      var id = string(group.group_id);
      var key = id ? id.replace(/%/g, "%25").replace(/@/g, "%40").replace(/#/g, "%23").replace(/:/g, "%3A") : "@" + index;
      var n = counts[key] = (counts[key] || 0) + 1;
      var bucket = id === "gemini" ? 0 : id === "claude_gpt" ? 1 : 2;
      index++;
      buckets[bucket].push({
        key: key + (n > 1 ? "#" + n : ""),
        name: ["Gemini", "Claude/GPT"][bucket] || string(group.label) || "模型组 " + index,
        slots: slots
      });
    });
    return buckets[0].concat(buckets[1], buckets[2]);
  }

  function formatExactReset(targetDate) {
    if (!targetDate || isNaN(targetDate.getTime())) return "";
    return "预计 " + (targetDate.getMonth() + 1) + "月" + targetDate.getDate() + "日 " +
      pad2(targetDate.getHours()) + ":" + pad2(targetDate.getMinutes()) + " 重置";
  }

  function cleanCredits(raw) {
    // null is an explicit clear. undefined suspends display without forgetting spent credits.
    if (raw === null) return null;
    if (!record(raw)) return undefined;
    var n = raw.available_count;
    if (typeof n !== "number" || !isFinite(n) || n < 0 || Math.floor(n) !== n ||
        (owns(raw, "details_stale") && typeof raw.details_stale !== "boolean") ||
        (raw.details_updated_at != null && typeof raw.details_updated_at !== "string") ||
        (raw.expires_at != null && !Array.isArray(raw.expires_at))) return undefined;
    if (n === 0) return null;
    // Preserve the distinction before normalization: null and omitted slots are legitimate unknowns.
    var updated = utcTime(raw.details_updated_at);
    var malformedCount = 0;
    var dates = raw.expires_at ? raw.expires_at.map(function (value) {
      if (value === null) return null;
      var at = utcTime(value);
      if (at === null) malformedCount++;
      return at;
    }) : null;
    return {
      available_count: n, expires_at: dates,
      details_stale: raw.details_stale === true, details_updated_at: updated,
      malformedCount: malformedCount,
      hasMalformed: malformedCount > 0 || (raw.details_updated_at != null && updated === null)
    };
  }

  function adoptResetSeed() {
    var root = document.querySelector("[data-reset-seed]");
    if (!root) return;
    var raw = root.getAttribute("data-reset-seed"), seed = null;
    root.removeAttribute("data-reset-seed");
    try { seed = JSON.parse(raw); } catch (err) { /* discard malformed seeds */ }
    var valid = record(seed) && Object.keys(seed).length === 4 &&
      ["available_count", "details_stale", "details_updated_at", "expires_at"].every(function (key) {
        return owns(seed, key);
      });
    setCredits(valid ? cleanCredits(seed) : null);
  }

  function setCredits(credits) {
    if (credits === null) {
      trustedResets = null;
      damagedResets = null;
    }
    if (!credits) {
      resetSnapshot = null;
      updateCardResets(null);
      tickCredits();
      return;
    }

    // Match the shared formatter: sort, keep duplicates, and count missing times as unknown.
    var total = credits.available_count;
    var times = (credits.expires_at || []).filter(Boolean).map(Date.parse)
      .sort(function (a, b) { return a - b; }).slice(0, total);
    var unknown = total - times.length;
    var key = JSON.stringify([total, times, unknown]);
    var version = timeMs(credits.details_updated_at);
    var prior = trustedResets;
    var newer = version !== null && (!prior || prior.version === null || version > prior.version);
    if (credits.hasMalformed) {
      var newerDamage = !damagedResets || damagedResets.key !== key ||
        (version !== null && (damagedResets.version === null || version > damagedResets.version));
      if (newerDamage) {
        var supersedes = !prior || total > prior.total || newer;
        var now = Date.now();
        damagedResets = {
          key: key,
          version: supersedes ? version : prior.version,
          inheritsTrusted: !supersedes,
          maxSeenNow: supersedes ? now : Math.max(now, prior.maxSeenNow)
        };
      }
    } else {
      // Missing or older metadata alone cannot roll back the latest accepted revision.
      if (!prior || prior.key !== key || newer) {
        trustedResets = { key: key, times: times, total: total, version: version, maxSeenNow: Date.now() };
        damagedResets = null;
      }
    }
    if (!resetSnapshot) resetSnapshot = {};
    resetSnapshot.credits = credits;
    tickCredits();
  }

  function deductMissingExpired(credits, resets, now) {
    if (!resets.unknown) return;
    var trusted = trustedResets;

    // Match expired instants one for one. The formatter already deducted every current expiry.
    var expired = Object.create(null);
    credits.expires_at.forEach(function (value) {
      if (value === null) return;
      var time = Date.parse(value);
      if (time <= now) expired[time] = (expired[time] || 0) + 1;
    });
    var missingExpired = 0;
    for (var i = 0; i < trusted.times.length && trusted.times[i] <= now; i++) {
      var stamp = trusted.times[i];
      if (expired[stamp]) expired[stamp]--;
      else missingExpired++;
    }
    // Only malformed slots can mask a spent credit. Keep all future dates and legitimate unknowns.
    var deduct = Math.min(credits.malformedCount, missingExpired, resets.unknown);
    resets.count -= deduct;
    resets.unknown -= deduct;
  }

  function tickCredits() {
    var now = Date.now();
    if (!resetSnapshot) {
      // A broken container suspends rendering, not the clocks of previously seen snapshots.
      if (trustedResets) trustedResets.maxSeenNow = Math.max(trustedResets.maxSeenNow, now);
      if (damagedResets) damagedResets.maxSeenNow = Math.max(damagedResets.maxSeenNow, now);
      return;
    }
    var credits = resetSnapshot.credits;
    var clock = credits.hasMalformed ? damagedResets : trustedResets;
    var inherited = credits.hasMalformed && clock.inheritsTrusted ? trustedResets : null;
    now = Math.max(now, clock.maxSeenNow);
    if (inherited) {
      now = Math.max(now, inherited.maxSeenNow);
      inherited.maxSeenNow = now;
    }
    clock.maxSeenNow = now;
    var resets = window.TokenBIRefresh.formatStoredResets(credits, now);
    if (inherited && credits.malformedCount) deductMissingExpired(credits, resets, now);
    var first = resets.expirations[0];
    var left = first ? Date.parse(first.at) - now : 0;
    var nearest = left >= 3600000 ? "约" + Math.round(left / 3600000) + "h后到期" :
      left >= 60000 ? Math.floor(left / 60000) + "m后到期" : "不足 1m 后到期";
    var signature = [resets.count, resets.unknown, resets.stale, resets.updatedAt, nearest,
      resets.expirations.map(function (item) { return item.at; }).join()].join("/");
    if (signature === resetSnapshot.signature) return;
    resetSnapshot.signature = signature;
    updateCardResets(resets.count ? resets : null, nearest);
  }

  function fitResetLine(snapshot) {
    var root = snapshot.root;
    if (!root) return;
    var grid = document.querySelector("[data-provider-grid]");
    var layout = grid.getAttribute("data-layout");
    var portrait = window.matchMedia("(orientation:portrait), (max-width:519px)").matches;
    var wide = window.matchMedia("(min-width:768px) and (orientation:portrait) and (min-height:540px), " +
      "(min-width:960px) and (orientation:landscape) and (min-height:540px)").matches;
    var compact = !wide && (portrait || layout === "triple" || layout === "multi");
    var times = root.querySelector(".card-resets-times");
    var width = root.parentNode.clientWidth;
    setAttr(root, "class", "card-resets");
    setText(times, compact ? snapshot.shortText : snapshot.fullText);
    if (root.scrollWidth > width) {
      setText(times, snapshot.shortText);
      if (root.scrollWidth > width) {
        root.className = "card-resets tight";
        setText(times, snapshot.shortText.replace("部分待同步", "部分待补"));
      }
    }
  }

  function updateCardResets(resets, nearest) {
    var article = document.querySelector('[data-provider-card="codex"]');
    if (!article) return;
    var line = article.querySelector("[data-reset-line]");
    var root = line.querySelector("[data-reset-credits]");
    setAttr(article, "data-has-resets", resets ? "1" : "0");
    if (!resets) {
      remove(root);
      if (resetSnapshot) resetSnapshot.root = null;
      return;
    }
    if (!root) {
      root = append(line, "span", "card-resets", "data-reset-credits");
      root.setAttribute("role", "group");
      append(root, "span", "card-resets-count");
      append(root, "span", "card-resets-sep").textContent = "·";
      append(root, "span", "card-resets-times num");
      append(root, "span", "card-resets-stale").textContent = "上次记录";
    }
    var partial = resets.unknown && resets.expirations.length;
    var full = partial ? "部分到期时间未同步" : resets.unknown ? "到期时间暂未同步" : nearest;
    var condensed = partial ? "部分待同步" : resets.unknown && resets.stale ? "到期待同步" :
      resets.stale ? full.replace("后到期", "后") : full;
    var count = "重置 ×" + resets.count;
    var details = [count, full];
    resets.expirations.forEach(function (item) { details.push(localTime(item.at) + " 到期"); });
    if (resets.unknown) details.push(resets.unknown + " 次到期时间暂未同步");
    if (resets.stale) details.push("上次记录", resets.updatedAt ?
      "明细最后同步于 " + localTime(resets.updatedAt) : "明细最后同步时间未知");
    setText(root.querySelector(".card-resets-count"), count);
    root.querySelector(".card-resets-stale").hidden = !resets.stale;
    setAttr(root, "title", details.join(" · "));
    setAttr(root, "aria-label", details.join(" · "));
    root.hidden = false;
    resetSnapshot.root = root;
    resetSnapshot.shortText = condensed;
    resetSnapshot.fullText = full;
    fitResetLine(resetSnapshot);
  }

  function clearToast() {
    window.clearTimeout(toastTimerId);
    var toast = document.querySelector("[data-toast]");
    toast.className = "toast";
    setText(toast, "");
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
    setText(banner, message);
    scheduleLayout();
  }

  function paintWindowClock(node, value) {
    var ms = timeMs(value);
    var dt = ms === null ? null : new Date(ms);
    setAttr(node, "data-reset-at", dt ? value : null);
    setAttr(node, "title", dt ? formatExactReset(dt) : null);
    setText(node, dt ? formatRelativeDuration(dt) : "");
  }

  function buildQuotaRowEl(parent, type) {
    var row = append(parent, "div", "quota-row", "data-window-slot", type);
    var top = append(row, "div", "row-top");
    append(top, "span", "row-label");
    append(top, "span", "row-countdown num");
    var pct = append(append(row, "div", "row-hero"), "span", "row-pct num");
    append(pct, "span", "row-number");
    append(pct, "span", "row-unit");
    var track = append(row, "div", "row-track", "aria-hidden", "true");
    append(track, "div", "row-fill");
    return row;
  }

  function patchQuotaRowEl(row, provider, group, type) {
    var metric = group.slots[type];
    var pct = metric ? metric.remaining_pct : null;
    var label = type === "session" ? "5h" : "7d";
    var labelNode = row.querySelector(".row-label");
    var clock = row.querySelector(".row-countdown");
    var number = row.querySelector(".row-pct");
    var fill = row.querySelector(".row-fill");
    var agy = provider === "antigravity";
    setAttr(row, "class", "quota-row " + getToneClass(pct));
    setAttr(row, "data-placeholder", metric ? null : "1");
    setAttr(row, "data-metric-key", metric ? provider + ":" + group.key + ":" + type : null);
    setAttr(row, "data-metric-card", metric && !agy ? type : null);
    setAttr(row, "role", metric && agy ? "group" : null);
    setAttr(row, "aria-label", metric && agy ? group.name + " · " + label : null);
    setText(labelNode, label);
    setAttr(labelNode, "data-metric-title", metric ? "" : null);
    setAttr(number, "data-metric-percent", metric ? "" : null);
    setAttr(clock, "data-reset-copy", metric ? "" : null);
    paintWindowClock(clock, metric && metric.reset_at);
    setText(number.querySelector(".row-number"), pct === null ? "—" : String(pct));
    setText(number.querySelector(".row-unit"), pct === null ? "" : "%");
    setAttr(fill, "class", "row-fill" + (pct > 0 && pct <= 10 ? " is-dot" : ""));
    var width = (pct || 0) + "%";
    if (fill.style.width !== width) fill.style.width = width;
  }

  function patchColumns(rows, cfg) {
    var byKey = Object.create(null), retained = Object.create(null);
    cfg.groups.forEach(function (g) { retained[g.key] = true; });
    // Prune first so dropping the first column never detaches its surviving sibling.
    Array.prototype.slice.call(rows.children).forEach(function (node) {
      var key = node.getAttribute("data-group-key");
      if (retained[key]) byKey[key] = node;
      else remove(node);
    });
    var nextIndex = 0;
    cfg.groups.forEach(function (g) {
      var column = byKey[g.key];
      if (!column) return;
      var current = rows.children[nextIndex++];
      if (current !== column) rows.insertBefore(column, current || null);
    });
    cfg.groups.forEach(function (g, index) {
      var column = byKey[g.key];
      if (!column) {
        column = document.createElement("div");
        column.className = "quota-column";
        column.setAttribute("data-group-key", g.key);
        if (g.name) append(append(column, "div", "model-subhead"), "span", "model-name");
        var wrap = append(column, "div", "quota-slots");
        buildQuotaRowEl(wrap, "session");
        buildQuotaRowEl(wrap, "weekly");
        rows.insertBefore(column, rows.children[index] || null);
      }
      if (g.name) {
        var model = column.querySelector(".model-name");
        setText(model, g.name);
        setAttr(model, "title", g.name);
      }
      ["session", "weekly"].forEach(function (type) {
        patchQuotaRowEl(column.querySelector('[data-window-slot="' + type + '"]'), cfg.id, g, type);
      });
    });
  }

  function patchProviderCardEl(article, cfg) {
    updateBadge(article, cfg);
    setText(article.querySelector("[data-provider-tag]"), cfg.tag);
    var body = article.querySelector("[data-provider-body]");
    var rows = body.querySelector("[data-provider-rows]");
    var empty = body.querySelector(".provider-empty-inline");
    if (cfg.groups.length) {
      remove(empty);
      if (!rows) rows = append(body, "div", "quota-rows", "data-provider-rows", cfg.id);
      patchColumns(rows, cfg);
    } else {
      remove(rows);
      if (!empty) {
        empty = append(body, "div", "provider-empty-inline");
        append(empty, "span", "");
      }
      setText(empty.firstElementChild, cfg.emptyText);
    }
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
    titleWrap.appendChild(iconWrap);
    titleWrap.appendChild(nameEl);
    titleWrap.appendChild(tagEl);
    head.appendChild(titleWrap);

    var badgeEl = document.createElement("span");
    badgeEl.className = "provider-badge";
    badgeEl.setAttribute("data-provider-badge", cfg.id);
    head.appendChild(badgeEl);

    article.setAttribute("data-has-resets", "0");
    if (cfg.id === "codex") append(head, "div", "codex-subhead", "data-reset-line");

    var card = document.createElement("div");
    card.className = "quota-group-card";
    card.setAttribute("data-provider-body", cfg.id);

    article.appendChild(head);
    article.appendChild(card);
    patchProviderCardEl(article, cfg);
    return article;
  }

  function updateBadge(article, cfg) {
    var badge = article.querySelector("[data-provider-badge]");
    if (!badge) return;
    if (badge.textContent !== cfg.badge) badge.textContent = cfg.badge;
    setAttr(article, "data-has-badge", cfg.badge ? "1" : "0");
    if (badge.hidden !== !cfg.badge) badge.hidden = !cfg.badge;
    setAttr(badge, "class", "provider-badge" + (cfg.syncing ? " syncing" : ""));
  }

  function inStates(value, states) {
    return typeof value === "string" && states.indexOf(value) >= 0;
  }

  function visibleState(state) {
    return inStates(state, visibleStates);
  }

  function blockedState(state) {
    return inStates(state, ["source_changed", "reauth_required", "expired", "pending", "invalid"]);
  }

  function available(p) {
    return p && p.enabled === true && p.availability === "available" && !p.unverified_preview;
  }

  function showAgy(p) {
    return p && p.enabled === true && p.availability !== "disabled" && p.availability !== "not_installed";
  }

  function codexState(data, provider) {
    if (data.state === "source_changed" || provider.state === "source_changed") return "source_changed";
    var status = data.account && data.account.status;
    var reauth = ["reauth_required", "expired", "invalid"];
    if (inStates(status, reauth) || inStates(data.state, reauth) ||
        inStates(provider.state, reauth)) return "reauth_required";
    if (!owns(health, data.state)) return "empty";
    if (data.state === "ready" && (status !== "active" || (owns(data.providers, "codex") &&
        (!available(provider) || !visibleState(provider.state))))) return "empty";
    return data.state;
  }

  function waitingForCodex(state, syncing) {
    return syncing && state !== "source_changed" && state !== "reauth_required";
  }

  function emptyCopy(state, waiting, unsupported) {
    if (state === "source_changed") return ["账号来源已变化", "请在 Mac 端确认账号后查看额度。"];
    if (state === "reauth_required") return ["需要重新授权", "请在 Mac 端登录后查看额度。"];
    if (waiting) return ["同步中", "等待同步 Codex 额度"];
    if (unsupported) return ["暂无对应窗口", unsupportedHint];
    return ["等待额度数据", "未连接 Codex 账号，请在 Mac 端登录后查看额度。"];
  }

  function hasUnsupportedHint(id) {
    var hint = document.querySelector('[data-provider-body="' + id + '"] .provider-empty-inline');
    return hint && hint.textContent.trim() === unsupportedHint;
  }

  function initialCodexHint() {
    var dot = document.querySelector("[data-source-dot]");
    var state = dot.classList.contains("state-source_changed") ? "source_changed" :
      dot.classList.contains("state-reauth_required") ? "reauth_required" : "empty";
    return emptyCopy(state, !!document.querySelector('[data-provider-badge="codex"].syncing'),
      hasUnsupportedHint("codex"));
  }

  function providerView(id, p, verified, groups, stale, tag, emptyText) {
    var codex = id === "codex";
    var syncing = p.syncing === true;
    var hasStale = stale && groups.length;
    return {
      id: id, name: codex ? "Codex" : "Antigravity", tag: tag, groups: groups, emptyText: emptyText,
      show: codex || !!showAgy(p), verified: !!verified, syncing: syncing,
      badge: syncing ? (hasStale && !codex ? "上次数据 · 更新中…" : "更新中…") : hasStale ? "上次记录" : "",
      attempt_id: verified ? p.attempt_id : null, attempt_status: verified ? p.attempt_status : null
    };
  }

  // Cache only the projection that this page may display. Never use provider groups to refill Codex.
  function publicView(data) {
    var providers = data.providers || {}, codex = providers.codex || {}, agy = providers.antigravity || {};
    var state = codexState(data, codex);
    var authorized = data.account && data.account.status === "active" && visibleState(data.state) &&
      (!owns(providers, "codex") || (available(codex) && visibleState(codex.state)));
    var groups = authorized ? normalizeCodexMetrics(data.metrics) : [];
    var hasCodex = groups.length > 0;
    var waiting = waitingForCodex(state, codex.syncing === true);
    // A verified identity owns attempts even while no 5h/7d window is available.
    var identity = authorized ? string(data.account.account_id) : "";
    var account = hasCodex ? { account_id: identity, masked_email: string(data.account.masked_email) } : null;
    var summary = hasCodex && data.summary || {};
    var copy = emptyCopy(state, waiting, authorized && !hasCodex && data.metrics.length);
    var verified = available(agy) && !blockedState(agy.state);
    var agyGroups = verified ? normalizeAgyGroups(agy.groups) : [];
    var agyEmpty = verified && !agyGroups.length && Array.isArray(agy.groups) && agy.groups.length ?
      unsupportedHint : (verified && string(agy.message)) || agyWaitingHint;
    var credits = authorized ? cleanCredits(data.reset_credits) : null;
    return {
      identity: identity, account: account, state: state, empty: copy, waiting: waiting,
      message: hasCodex ? string(data.message) : "",
      summary: {
        source_type: string(summary.source_type), source_detail: string(summary.source_detail),
        last_success_at: validTime(summary.last_success_at) || validTime(summary.updated_at),
        next_sync_at: validTime(summary.next_sync_at)
      },
      reset_credits: hasCodex || credits === null ? credits : undefined,
      providers: {
        codex: providerView("codex", codex, authorized, groups, state === "stale",
          account && account.masked_email || (waiting ? "同步中" : "未连接"), copy[1]),
        antigravity: providerView("antigravity", agy, verified, agyGroups, agy.state === "stale",
          (verified && string(agy.account_label)) || "CLI", agyEmpty)
      }
    };
  }

  function showEmpty(copy) {
    remove(document.querySelector("[data-provider-grid]"));
    var empty = document.querySelector("[data-empty-state]");
    if (!empty) {
      empty = append(document.querySelector(".main"), "div", "empty-state", "data-empty-state");
      append(empty, "strong", "");
      append(empty, "span", "");
    }
    setText(empty.querySelector("strong"), copy[0]);
    setText(empty.querySelector("span"), copy[1]);
  }

  function setLayout(grid, show, count) {
    setAttr(grid, "class", "provider-grid" + (show ? "" : " single"));
    setAttr(grid, "data-layout", !show ? "single" : count < 2 ? "pair" : count === 2 ? "triple" : "multi");
    setAttr(grid, "data-ag-count", String(count));
  }

  function renderProviders(payload) {
    var codex = payload.providers.codex, agy = payload.providers.antigravity;
    if (!codex.groups.length && !codex.syncing && !agy.show) {
      showEmpty(payload.empty);
      return;
    }
    remove(document.querySelector("[data-empty-state]"));
    var grid = document.querySelector("[data-provider-grid]") ||
      append(document.querySelector(".main"), "section", "provider-grid", "data-provider-grid");
    setLayout(grid, agy.show, agy.groups.length);
    [codex, agy].forEach(function (cfg) {
      var existing = grid.querySelector('[data-provider-card="' + cfg.id + '"]');
      if (!cfg.show) remove(existing);
      else if (existing) patchProviderCardEl(existing, cfg);
      else grid.appendChild(buildProviderCardEl(cfg));
    });
  }

  function setHealth(state, label) {
    if (!owns(health, state)) state = "empty";
    var dot = document.querySelector("[data-source-dot]");
    setAttr(dot, "class", "health-dot state-" + state);
    setAttr(dot.parentNode, "aria-label", "同步状态，" + (label || health[state]));
  }

  function paintLastSync(node, value) {
    var ms = timeMs(value);
    setAttr(node, "data-updated-at", ms === null ? null : value);
    setText(node, ms === null ? "等待首次同步" : formatLastSync(new Date(ms)));
  }

  function updateHeader(payload) {
    var account = payload.account && payload.account.masked_email;
    var name = document.querySelector("[data-account-name]");
    setText(name, account || (payload.waiting ? "同步中" : "未登录"));
    setAttr(name, "title", account || null);
    setText(document.querySelector("[data-source-label]"), sourceLabel(payload.summary && payload.summary.source_type));
    var detail = document.querySelector("[data-source-detail]");
    var source = payload.summary.source_detail;
    var hasSource = source && source !== "unknown";
    setText(detail, hasSource ? source : payload.account && payload.state === "ready" ? "已连接" : "待同步");
    setAttr(detail, "title", hasSource ? source : null);
    setHealth(payload.state);
    paintLastSync(document.querySelector("[data-last-sync]"), payload.summary.last_success_at);
    var next = timeMs(payload.summary.next_sync_at);
    if (next !== null) startCountdown(next, "");
    else resetCountdown("--:--");
  }

  function updateDashboard(payload) {
    initialAccount = "";
    verifiedAccount = payload.identity;
    // Only retain built-in guidance, never a message from the previous account.
    emptyHints.codex = payload.empty;
    emptyHints.antigravity = payload.providers.antigravity.emptyText === unsupportedHint ? unsupportedHint : agyWaitingHint;
    setAttr(document.body, "data-account-access", payload.providers.codex.verified ? "allowed" : "denied");
    setAttr(document.body, "data-dashboard-account-id", payload.account && payload.account.account_id || null);
    updateHeader(payload);
    setMessageBanner(payload.message);
    admitted.codex = payload.providers.codex.verified;
    admitted.antigravity = payload.providers.antigravity.verified;
    renderProviders(payload);
    setCredits(payload.reset_credits);
    scheduleLayout();
    return payload.providers.codex.syncing || payload.providers.antigravity.syncing;
  }

  function resetCountdown(label) {
    nextSyncDeadlineMs = null;
    countdownPrefix = "";
    setText(document.querySelector("[data-refresh-countdown]"), label);
  }

  function renderCountdownNow() {
    if (nextSyncDeadlineMs === null) return;
    var countdownNode = document.querySelector("[data-refresh-countdown]");
    if (!countdownNode) return;
    var remainingMs = Math.max(nextSyncDeadlineMs - Date.now(), 0);
    var totalSeconds = Math.ceil(remainingMs / 1000);
    var nextText = (countdownPrefix || "") + pad2(Math.floor(totalSeconds / 60)) + ":" + pad2(totalSeconds % 60);
    if (countdownNode.textContent !== nextText) countdownNode.textContent = nextText;
  }

  function tickResets() {
    var nodes = document.querySelectorAll("[data-reset-copy][data-reset-at]");
    for (var i = 0; i < nodes.length; i++) paintWindowClock(nodes[i], nodes[i].getAttribute("data-reset-at"));
    tickCredits();
  }

  function isPageHidden() {
    return pageHidden || document.visibilityState === "hidden";
  }

  function tickClockLabels() {
    renderCountdownNow();
    var lastSync = document.querySelector("[data-last-sync][data-updated-at]");
    if (lastSync) paintLastSync(lastSync, lastSync.getAttribute("data-updated-at"));
    tickResets();
  }

  function startTickTimer() {
    if (uiTimerId || isPageHidden()) return;
    uiTimerId = window.setInterval(tickClockLabels, 1000);
  }

  function startCountdown(deadlineMs, prefix) {
    nextSyncDeadlineMs = isFinite(deadlineMs) ? deadlineMs : null;
    countdownPrefix = prefix || "";
    renderCountdownNow();
    startTickTimer();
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
    if (uiTimerId) {
      window.clearInterval(uiTimerId);
      uiTimerId = null;
    }
    if (activeRequest && !activeRequest.forceRefresh) {
      deferredRetry = activeRequest.retryUsed;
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

  function invalidateCache() {
    cacheEpoch++;
    lastPayload = null;
    lastEtag = null;
    lastEtagKey = "";
  }

  // A tracker remembers completed participants even while another source is running.
  // Re-seed it with the surviving attempt only, never replaying a withdrawn result.
  function forgetAttempt(id) {
    generations[id]++;
    if (!tracked || !tracked.requests[id]) return;
    delete tracked.requests[id];
    delete tracked.completed[id];
    tracker.reset();
    var survivor = id === "codex" ? "antigravity" : "codex";
    if (!isParticipant(tracked.requests[survivor])) tracked = null;
    else {
      tracked.isolated = survivor;
      tracker.begin(tracked.requests);
    }
  }

  function isParticipant(item) {
    return item && item.attempt_id && (item.status === "started" || item.status === "joined");
  }

  function beginAttempts(requests, excluded) {
    tracker.reset();
    var live = {}, isolated = "";
    ["codex", "antigravity"].forEach(function (id) {
      if (excluded[id]) isolated = id === "codex" ? "antigravity" : "codex";
      else if (requests[id]) live[id] = requests[id];
    });
    tracked = { requests: live, completed: {}, isolated: isolated };
    var message = tracker.begin(live);
    if (!isParticipant(live.codex) && !isParticipant(live.antigravity)) tracked = null;
    if (Object.keys(live).length) showToast(message);
    else showToast("本次同步未成功，请确认登录状态", true);
  }

  function settleAttempts(view) {
    if (!tracked) return null;
    var providers = {};
    Object.keys(tracked.requests).forEach(function (id) {
      var current = view.providers[id];
      var item = tracked.requests[id];
      var terminal = current.attempt_id !== item.attempt_id ||
        (!current.syncing && current.attempt_status !== "running");
      if (terminal && !tracked.completed[id]) {
        tracked.completed[id] = {
          attempt_id: current.attempt_id, attempt_status: current.attempt_status,
          reset_credits: id === "codex" ? view.reset_credits : null
        };
      }
      providers[id] = tracked.completed[id] || current;
    });
    var outcome = tracker.settle({ providers: providers, reset_credits: view.reset_credits });
    if (outcome) {
      if (tracked.isolated === "antigravity") {
        outcome.message = outcome.danger ? "Antigravity 同步失败" : "Antigravity 已更新";
      }
      tracked = null;
    }
    return outcome;
  }

  function manualFeedback(data, view, request) {
    var excluded = {
      codex: request.codex !== generations.codex || !view.providers.codex.verified ||
        (request.key && request.key !== view.identity),
      antigravity: request.antigravity !== generations.antigravity ||
        (owns(data.providers, "antigravity") && !view.providers.antigravity.verified)
    };
    if (record(data.refresh_requests)) {
      if (!view.identity) excluded.codex = true;
      if (!view.providers.antigravity.verified) excluded.antigravity = true;
      beginAttempts(data.refresh_requests, excluded);
      return;
    }
    tracker.reset();
    tracked = null;
    var reports = {};
    Object.keys(data.refresh_results || {}).forEach(function (name) {
      if (owns(excluded, name) && !excluded[name]) reports[name] = data.refresh_results[name];
    });
    var results = Array.isArray(data.results) ? data.results.filter(function (item) {
      var name = item && item.provider_id || "codex";
      return owns(excluded, name) && !excluded[name];
    }) : [];
    var hasReports = Object.keys(reports).length || results.length;
    if (!hasReports && (excluded.codex || (excluded.antigravity &&
        (Object.keys(data.refresh_results || {}).length || Array.isArray(data.results))))) {
      showToast("本次同步未成功，请确认登录状态", true);
      return;
    }
    var legacy = window.TokenBIRefresh.legacyFeedback({
      state: view.state, metrics: view.providers.codex.groups, ok: data.ok,
      cached: !excluded.codex && data.cached, message: excluded.codex ? "" : view.message,
      refresh_results: reports, results: results
    }, excluded.codex ? null : view.reset_credits, sourceLabel(view.summary.source_type));
    var agyReport = reports.antigravity || results[0];
    if (excluded.codex && agyReport && !agyReport.cached && agyReport.enabled !== false &&
        agyReport.availability !== "disabled" && agyReport.availability !== "not_installed") {
      legacy.message = legacy.danger ? "Antigravity 同步失败" : "Antigravity 已更新";
    }
    showToast(legacy.message, legacy.danger);
  }

  function explicitlyBlocked(provider) {
    return !record(provider) || (owns(provider, "enabled") && provider.enabled !== true) ||
      (owns(provider, "availability") && provider.availability !== "available") ||
      !!provider.unverified_preview || blockedState(provider.state);
  }

  function clearProviderData(article) {
    if (!article) return;
    remove(article.querySelector("[data-provider-rows]"));
    setText(article.querySelector("[data-provider-tag]"), "");
    updateBadge(article, { syncing: false, badge: "" });
    var message = article.querySelector(".provider-empty-inline > span");
    if (message) setText(message, "");
  }

  // This path must also work before the first GET, when the only live data is the SSR tree.
  function withdraw(data, codexLost, agyLost) {
    // Repeating the same empty state must not clear the other source's new feedback.
    var retireCodex = codexLost && (admitted.codex || verifiedAccount || initialAccount);
    var retireAgy = agyLost && admitted.antigravity;
    if (retireCodex || retireAgy) {
      invalidateCache();
      clearToast();
    }
    var grid = document.querySelector("[data-provider-grid]");
    var left = document.querySelector('[data-provider-card="codex"]');
    var right = document.querySelector('[data-provider-card="antigravity"]');
    // Erase both revoked sources before using any response value for presentation.
    if (codexLost) {
      admitted.codex = false;
      initialAccount = verifiedAccount = "";
      setAttr(document.body, "data-account-access", "denied");
      setAttr(document.body, "data-dashboard-account-id", null);
      setCredits(null);
      setMessageBanner("");
      clearProviderData(left);
      updateHeader({ state: "empty", summary: {} });
    }
    if (agyLost) {
      admitted.antigravity = false;
      clearProviderData(right);
    }
    if (retireCodex) forgetAttempt("codex");
    if (retireAgy) forgetAttempt("antigravity");

    var providers = data.providers || {};
    if (codexLost) {
      var state = codexState(data, providers.codex || {});
      // The sync keeps the frame alive even when an identity warning takes priority in the copy.
      var codexSyncing = !!providers.codex && providers.codex.syncing === true;
      var waiting = waitingForCodex(state, codexSyncing);
      emptyHints.codex = emptyCopy(state, waiting, false);
      updateHeader({ state: state === "ready" ? "empty" : state, waiting: waiting, summary: {} });
      if (left) patchProviderCardEl(left, providerView("codex", { syncing: codexSyncing }, false, [], false,
        waiting ? "同步中" : "未连接", emptyHints.codex[1]));
    }
    if (agyLost && right) {
      if (showAgy(providers.antigravity)) {
        patchProviderCardEl(right, providerView("antigravity", {}, false, [], false, "CLI", emptyHints.antigravity));
      } else {
        remove(right);
        right = null;
      }
    }
    if (!right && (codexLost || left) && !(left && left.querySelector("[data-metric-key], .syncing"))) {
      showEmpty(emptyHints.codex);
    } else if (grid) {
      setLayout(grid, !!right, right ? right.querySelectorAll("[data-group-key]").length : 0);
    }
    pollingFast = !!document.querySelector(".provider-badge.syncing");
    scheduleLayout();
  }

  // Negative evidence is authoritative even on an incomplete response. Missing siblings
  // on a truncated response do not revoke a different, independently verified provider.
  function revokeBeforeValidation(data) {
    if (!record(data)) return false;
    var providers = data.providers || {}, account = data.account;
    var codexLost = (owns(data, "account") && (!record(account) ||
      (owns(account, "status") && account.status !== "active") ||
      (verifiedAccount && string(account.account_id) !== verifiedAccount))) ||
      blockedState(data.state) || data.state === "empty" || data.state === "error" ||
      (owns(providers, "codex") && (explicitlyBlocked(providers.codex) ||
        (providers.codex.state && !visibleState(providers.codex.state))));
    var agyLost = owns(providers, "antigravity") && explicitlyBlocked(providers.antigravity);
    if (!codexLost && !agyLost) return false;
    withdraw(data, codexLost, agyLost);
    return true;
  }

  function sendJsonRequest(url, method, timeoutMs, etag, onDone) {
    var settled = false;
    var controller = typeof window.AbortController === "function" ? new window.AbortController() : null;
    var xhr = null;
    function cancel() {
      if (settled) return;
      settled = true;
      window.clearTimeout(timeoutId);
      if (controller) controller.abort();
      if (xhr) xhr.abort();
    }
    var timeoutId = window.setTimeout(function () {
      if (settled) return;
      cancel();
      onDone(0, null, null);
    }, timeoutMs);
    function finish(status, data, tag) {
      if (settled) return;
      settled = true;
      window.clearTimeout(timeoutId);
      onDone(status, data, tag);
    }
    function fail() { finish(0, null, null); }
    var headers = { Accept: "application/json" };
    if (etag) headers["If-None-Match"] = etag;
    if (typeof window.fetch === "function") {
      window.fetch(url, {
        method: method, headers: headers, cache: "no-store", signal: controller ? controller.signal : undefined
      }).then(function (response) {
        var tag = response.headers && response.headers.get("ETag");
        if (response.status === 304) finish(304, null, tag);
        else return response.json().then(function (data) { finish(response.status, data, tag); });
      }).then(null, fail);
    } else {
      xhr = new window.XMLHttpRequest();
      xhr.open(method, url, true);
      Object.keys(headers).forEach(function (name) { xhr.setRequestHeader(name, headers[name]); });
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4 || settled) return;
        var tag = null, data = null;
        try { tag = xhr.getResponseHeader("ETag"); } catch (err) { /* unavailable */ }
        if (xhr.status !== 304) {
          try { data = JSON.parse(xhr.responseText); } catch (err) { /* no usable body */ }
        }
        finish(xhr.status, data, tag);
      };
      xhr.onerror = fail;
      xhr.send(null);
    }
    return cancel;
  }

  function afterRequest() {
    if (pendingResume && !isPageHidden()) {
      pendingResume = false;
      fetchDashboard({ resume: true });
    } else scheduleRefresh(pollingFast ? fastPollIntervalMs : localPollIntervalMs);
  }

  function valid304(req, tag) {
    return req.method === "GET" && !req.retryUsed && req.sentTag &&
      req.key === accountKey() && req.key === lastEtagKey && req.epoch === cacheEpoch &&
      req.payloadRef && req.payloadRef === lastPayload && req.sentTag === lastEtag && tag === req.sentTag;
  }

  function retryUnconditional(req) {
    invalidateCache();
    var resume = pendingResume || req.resume;
    pendingResume = false;
    if (req.retryUsed) {
      handleFetchError(false);
      afterRequest();
    } else if (isPageHidden()) {
      deferredRetry = true;
    } else {
      fetchDashboard({ retryUsed: true, resume: resume });
    }
  }

  function receiveDashboard(req, status, data, tag) {
    if (req.serial !== requestSerial || activeRequest !== req) return;
    activeRequest = null;
    if (req.forceRefresh) setSyncing(false);
    if (req.key !== accountKey()) {
      var target = accountKey();
      withdraw({}, true, false);
      initialAccount = target;
      retryUnconditional(req);
      return;
    }
    if (status === 304 && !valid304(req, tag)) {
      if (req.forceRefresh) clearToast();
      retryUnconditional(req);
      return;
    }
    try {
      applyDashboardResponse(req, status, data, tag);
    } finally {
      afterRequest();
    }
  }

  function applyDashboardResponse(req, status, data, tag) {
    var recovered = disconnected, view;
    if (status === 304) {
      view = lastPayload;
    } else {
      var revoked = revokeBeforeValidation(data);
      if (status !== 200 || !data || !string(data.state) || !Array.isArray(data.metrics)) {
        if (revoked) {
          invalidateCache();
          if (req.forceRefresh) showToast("本次同步未成功，请确认登录状态", true);
        } else handleFetchError(req.forceRefresh);
        return;
      }
      view = publicView(data);
      var lostCodex = admitted.codex && !view.providers.codex.verified;
      var lostAgy = admitted.antigravity && !view.providers.antigravity.verified;
      if (lostCodex || lostAgy) withdraw(data, lostCodex, lostAgy);
      invalidateCache();
    }
    disconnected = false;
    pollingFast = updateDashboard(view);
    if (status === 200 && req.method === "GET" && tag && (!view.providers.codex.verified || view.identity)) {
      lastPayload = view;
      lastEtagKey = accountKey();
      lastEtag = tag;
    }
    if (req.forceRefresh) manualFeedback(data, view, req);
    var outcome = settleAttempts(view);
    if (outcome) showToast(outcome.message, outcome.danger);
    else if (recovered && !req.forceRefresh) showToast("连接已恢复");
  }

  function fetchDashboard(options) {
    var forceRefresh = Boolean(options && options.forceRefresh);
    var isResume = Boolean(options && options.resume);
    if (isPageHidden() && !forceRefresh && !isResume) return;
    if (forceRefresh && syncing) { showToast("正在同步，请稍候"); return; }
    if (activeRequest) {
      if (!forceRefresh && !isResume) return;
      if (activeRequest.forceRefresh) { pendingResume = isResume; return; }
      if (activeRequest.retryUsed && isResume) return;
      activeRequest.cancel();
    }
    window.clearTimeout(timerId);
    timerId = null;
    var retryUsed = deferredRetry || Boolean(options && options.retryUsed);
    deferredRetry = false;
    var key = accountKey();
    if (verifiedAccount && verifiedAccount !== key) {
      withdraw({}, true, false);
      initialAccount = key;
    }
    var req = {
      serial: ++requestSerial, method: forceRefresh ? "POST" : "GET",
      forceRefresh: forceRefresh, resume: isResume, retryUsed: retryUsed, key: key,
      epoch: cacheEpoch, payloadRef: lastPayload,
      codex: generations.codex, antigravity: generations.antigravity,
      sentTag: !forceRefresh && !retryUsed && lastPayload && lastEtagKey === key ? lastEtag : null
    };
    if (forceRefresh) {
      setSyncing(true);
      showToast("正在更新额度…");
    }
    activeRequest = req;
    req.cancel = sendJsonRequest(dashboardApiUrl(forceRefresh, isResume, key), req.method,
      forceRefresh ? 50000 : 8000, req.sentTag, function (status, data, tag) {
        receiveDashboard(req, status, data, tag);
      });
  }

  function handleFetchError(forceRefresh) {
    disconnected = true;
    pollingFast = false;
    resetCountdown("重连中");
    var cards = document.querySelectorAll("[data-provider-card]");
    var hasAnyRow = false;
    for (var i = 0; i < cards.length; i++) {
      var card = cards[i];
      var cardHasRows = Boolean(card.querySelector("[data-metric-key]"));
      if (cardHasRows) hasAnyRow = true;
      if (card.querySelector("[data-provider-badge].syncing")) {
        updateBadge(card, { syncing: false, badge: cardHasRows ? "上次记录" : "" });
      }
    }
    var toast = document.querySelector("[data-toast]");
    if (toast && (toast.textContent === "正在更新额度…" || toast.textContent === "正在同步，请稍候")) {
      toast.className = "toast";
      toast.textContent = "";
    }
    setMessageBanner(hasAnyRow
      ? "连接中断，Token BI 会自动重试并保留上次成功数据。"
      : "连接中断，Token BI 正在自动重连…");
    var sourceDetail = document.querySelector("[data-source-detail]");
    setHealth("stale", "连接中断");
    if (sourceDetail) sourceDetail.textContent = "连接中断";
    if (forceRefresh) showToast(hasAnyRow ? "同步失败，已保留上次成功数据" : "同步失败，请稍后重试", true);
  }

  function bindRefreshButton() {
    var refreshButton = document.querySelector("[data-refresh-link]");
    if (!refreshButton) return;
    refreshButton.addEventListener("click", function () { fetchDashboard({ forceRefresh: true }); });
  }

  document.addEventListener("keydown", function (event) {
    if (event.metaKey || event.ctrlKey || event.altKey || syncing || (event.key !== "r" && event.key !== "R")) return;
    var target = event.target === document ? document.activeElement : event.target;
    var tag = target && target.tagName ? target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea" || tag === "select" || (target && target.isContentEditable)) return;
    var editor = target && target.closest && target.closest("[contenteditable]");
    if (editor && editor.getAttribute("contenteditable") !== "false") return;
    if (target !== document.body && target !== document.documentElement && target !== document.querySelector("[data-refresh-link]")) return;
    event.preventDefault();
    fetchDashboard({ forceRefresh: true });
  });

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
  adoptResetSeed();
  tickClockLabels();
  if (!isPageHidden()) {
    startTickTimer();
    fetchDashboard({ resume: true });
  }
})();
