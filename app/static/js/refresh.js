// Shared by the ES5 dashboard and the bundled desktop panel.
(function (root) {
  function detailsPending(credits) {
    if (!credits || !credits.available_count) return false;
    var known = (credits.expires_at || []).filter(function (value) {
      return isFinite(Date.parse(value));
    });
    return credits.details_stale || known.length < credits.available_count;
  }

  // A synchronous response may carry a ready snapshot from an earlier attempt.
  function legacyFeedback(result, credits, source) {
    var reports = result.refresh_results || {};
    var rows = Object.keys(reports).map(function (name) {
      return { name: name, value: reports[name] };
    });
    if (!rows.length && Array.isArray(result.results)) {
      rows = result.results.map(function (item) {
        return { name: item && item.provider_id || "codex", value: item };
      });
    }
    if (result.ok === false) {
      return { message: result.message || "更新失败，已保留上次数据", danger: true };
    }
    if (result.cached) return { message: "正在显示最近缓存", danger: false };
    if (!rows.length) {
      // Older dashboard responses only have state/metrics. The panel also accepts {ok:true}.
      var ready = result.state ? result.state === "ready" && result.metrics && result.metrics.length : result.ok === true;
      if (!ready) return { message: result.message || "本次同步未成功，将自动重试", danger: true };
      rows.push({ name: "codex", value: { ok: true } });
    }

    var updated = [], cached = [], failed = [];
    rows.forEach(function (row) {
      var item = row.value || {};
      if (item.enabled === false || item.availability === "disabled" || item.availability === "not_installed") return;
      var label = row.name === "antigravity" ? "Antigravity" : "Codex";
      if (item.ok === false || (item.state && item.state !== "ready")) failed.push(label);
      else if (item.cached) cached.push(label);
      else if (item.ok === true || item.state === "ready") updated.push(label);
      else failed.push(label);
    });
    var codexUpdated = updated.indexOf("Codex") >= 0;
    var message = "";
    if (updated.length) {
      message = failed.length || cached.length ? "部分成功，" + updated.join("、") + " 已更新" :
        codexUpdated ? "额度已同步" + (source ? "，数据源 " + source : "") : "Antigravity 额度已同步";
    }
    if (failed.length) message += (message ? "，" : "") + failed.join("、") + " 同步失败，已保留上次数据";
    if (cached.length) message += (message ? "，" : "") + cached.join("、") + " 使用最近缓存";
    if (codexUpdated && detailsPending(credits)) message += "，存储重置明细待同步";
    return { message: message || "暂无可用数据源", danger: !updated.length && !!failed.length };
  }

  function createTracker() {
    var participants = [];

    function begin(requests) {
      var statuses = [];
      participants = [];
      ["codex", "antigravity"].forEach(function (name) {
        var request = requests[name] || {};
        statuses.push(request.status);
        if (request.attempt_id && (request.status === "started" || request.status === "joined")) {
          participants.push({ name: name, id: request.attempt_id });
        }
      });
      if (statuses.indexOf("started") >= 0) return "正在更新额度…";
      if (statuses.indexOf("joined") >= 0) return "正在同步，请稍候";
      if (statuses.indexOf("backoff") >= 0) return "请求受限，稍后自动重试";
      if (statuses.indexOf("cooldown") >= 0) return "刚刚已刷新，正在显示最近数据";
      return statuses.every(function (s) { return s === "disabled"; }) ? "数据源已关闭" : "暂无可用数据源";
    }

    function settle(dashboard) {
      if (!participants.length || !dashboard || !dashboard.providers) return null;
      var successes = 0, pending = false, incomplete = false;
      participants.forEach(function (item) {
        if (!item.done) {
          var provider = dashboard.providers[item.name] || {};
          var same = provider.attempt_id === item.id;
          if (same && (provider.syncing || provider.attempt_status === "running")) {
            pending = true;
            return;
          }
          // An invalidated or superseded job cannot claim a different attempt's ready cache.
          item.done = true;
          item.ok = same && provider.attempt_status === "success";
          item.incomplete = item.ok && item.name === "codex" &&
            detailsPending(provider.reset_credits || dashboard.reset_credits);
        }
        if (item.ok) successes++;
        if (item.incomplete) incomplete = true;
      });
      if (pending) return null;
      var total = participants.length;
      participants = [];
      var message = !successes ? "更新失败，已保留上次数据" :
        successes < total ? "部分成功，未更新的额度保留上次数据" : "额度已更新";
      if (incomplete) message += "，存储重置明细待同步";
      return { message: message, danger: !successes };
    }

    return { begin: begin, settle: settle, reset: function () { participants = []; } };
  }

  root.TokenBIRefresh = { createTracker: createTracker, detailsPending: detailsPending, legacyFeedback: legacyFeedback };
})(typeof window === "undefined" ? globalThis : window);
