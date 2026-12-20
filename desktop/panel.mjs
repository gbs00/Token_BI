import {
  viewModel, tier, tone, shortCodexLabel, resetRemaining, lastSuccess,
  sources, availabilityLabel, updateModel, storedResets,
} from './model.mjs';

const $ = id => document.getElementById(id);
const native = Boolean(window.__TAURI__?.core?.invoke);
const scenario = new URLSearchParams(location.search).get('preview');
let preview;
if (!native && scenario) preview = (await import('./preview.mjs')).createPreview(scenario);
const invoke = (command, args = {}) => native ? window.__TAURI__.core.invoke(command, args) : preview
  ? preview.invoke(command, args) : Promise.reject(new Error('请从 Token BI App 打开，或使用本地预览入口。'));
const request = (action, payload) => invoke('panel_action', payload === undefined ? { action } : { action, payload });

let status = null, boot = { phase: 'starting', visible: true }, view = 'home', kind = 'lan';
let busy = false, serial = 0, qrSerial = 0, qrURL = '', qrKey = '';
const tracker = window.TokenBIRefresh.createTracker();
let pollRunning = false, pendingPoll = false, nextRead = 0, toastTimer, pollTimer;
let reading = false, pendingRead = false, pendingSwr = false, posting = false;
let lastShow = -Infinity, fastSince = null;
let metricsKey, agyKey, resetsKey;
let sendingUpdate = false, updateNotice = '', updateNoticeTimer;

function feedback(message) {
  clearTimeout(toastTimer);
  $('feedback').textContent = message;
  $('feedback').hidden = !message;
  toastTimer = setTimeout(() => { $('feedback').hidden = true; }, 9000);
}

function buildRow(metric, displayLabel) {
  const pct = metric.remaining_pct;
  const article = document.createElement('article');
  const tierClass = pct == null ? 'tier-unknown' : `tier-${tier(pct)}`;
  article.className = `metric ${tierClass} tone-${tone(pct)}`;

  const label = document.createElement('span');
  label.className = 'metric-label';
  label.textContent = displayLabel;

  const reset = document.createElement('span');
  reset.className = 'metric-reset';
  const remaining = resetRemaining(metric.reset_at);
  if (remaining) {
    reset.dataset.reset = metric.reset_at;
    reset.textContent = remaining;
  }

  const bar = document.createElement('div');
  bar.className = 'bar';
  bar.setAttribute('aria-hidden', 'true');
  const fill = document.createElement('div');
  fill.className = `bar-fill${pct != null && pct > 0 && pct <= 10 ? ' is-dot' : ''}`;
  fill.style.width = `${pct == null ? 0 : pct}%`;
  bar.append(fill);

  const value = document.createElement('span');
  value.className = 'metric-value';
  const number = document.createElement('span');
  number.className = 'metric-number';
  const unit = document.createElement('span');
  unit.className = 'metric-unit';
  if (pct == null) {
    number.textContent = '—';
    unit.textContent = '';
  } else {
    number.textContent = String(pct);
    unit.textContent = '%';
  }
  value.append(number, unit);

  article.append(label, reset, bar, value);
  return article;
}

function setAntigravity(provider, prefs = status?.provider_prefs) {
  const dashboard = status?.dashboard;
  status = { ...status, provider_prefs: prefs, dashboard: {
    ...dashboard, providers: { ...dashboard?.providers, antigravity: provider },
  } };
}

function discardPreview() {
  if (status?.dashboard?.providers?.antigravity?.unverified_preview) setAntigravity(null);
}

function render() {
  if (boot.phase !== 'ready') {
    ++serial; // Ignore reads started before the service restarted, even after it returns.
    if (status) status = { ...status, healthy: false };
  }
  if (status?.healthy === false) {
    discardPreview();
    if (['正在更新额度…', '正在同步，请稍候'].includes($('feedback').textContent)) feedback('');
  }
  const model = viewModel(status);
  const hasMetrics = model.metrics.length > 0;

  $('codex-badge').hidden = !model.codexSyncing;
  $('codex-badge').classList.toggle('syncing', model.codexSyncing);
  $('codex-badge').textContent = model.codexSyncing ? '更新中…' : '';
  $('account').hidden = !model.account;
  $('email').textContent = model.account?.masked_email || 'Codex 账号';
  $('email').title = $('email').textContent;
  const codexFoot = [sources[model.summary.source_type], lastSuccess(model.summary)].filter(Boolean).join(' · ');
  $('source').textContent = hasMetrics ? codexFoot : '';
  $('source').hidden = !hasMetrics;

  const failing = ['stale', 'error', 'rate_limited', 'source_changed', 'reauth_required'].includes(model.state);
  const loginNeeded = ['reauth_required', 'source_changed'].includes(model.state);
  const waitingForCodex = model.codexSyncing && !hasMetrics && !loginNeeded
    && !['expired', 'invalid'].includes(model.account?.status);
  const issue = boot.phase === 'error' ? boot.message : status?.healthy === false
    ? status.health_error || '本地服务未运行，请重试。'
    : (failing ? model.message || '本次同步未成功，将自动重试。' : '');
  $('notice').hidden = !issue;
  $('notice').querySelector('[data-action="retry"]').textContent = boot.phase === 'ready' && status?.healthy !== false && loginNeeded ? '查看登录页' : '重试';
  $('notice-text').textContent = issue ? `${issue}${hasMetrics ? ' 当前显示上次成功数据。' : ''}` : '';

  $('empty').hidden = hasMetrics;
  $('metrics').hidden = !hasMetrics;
  $('login').hidden = boot.phase !== 'ready' || waitingForCodex || (model.authenticated && !loginNeeded);
  $('codex-auth-btn').hidden = waitingForCodex && !model.authenticated;
  $('empty-title').textContent = boot.phase === 'starting' ? '正在连接本地服务' : boot.phase === 'error' ? '本地服务暂不可用'
    : waitingForCodex || model.authenticated ? '等待额度数据' : '未检测到可用账号';
  $('empty-copy').textContent = boot.phase !== 'ready' ? '' : waitingForCodex ? '等待同步 Codex 额度' : !model.authenticated
    ? model.message || '登录后即可查看 Codex 使用额度' : '等待下一次同步';

  renderMetrics(model.metrics);
  renderResetCredits(model);
  renderAntigravity(model);
  renderSettings(model);

  $('diag-health').textContent = status?.healthy ? '运行中' : status?.health_error || boot.message || '等待就绪';
  $('diag-success').textContent = lastSuccess(model.summary);
  $('diag-state').textContent = model.message || ({ ready: '同步成功', empty: '等待数据', stale: '上次数据', reauth_required: '需要重新登录' }[model.state] || model.state);
  $('diag-agy').textContent = model.antigravity
    ? availabilityLabel(model.antigravity.availability, model.antigravity.cli_version)
    : '未启用';
  $('log').textContent = status?.log_tail || '暂无日志';
  $('codex-auth-btn').textContent = model.authenticated ? '退出账号' : '登录账号';

  updateButtons();
  if (view === 'qr') void updateQR();
}

function renderMetrics(metrics) {
  const key = JSON.stringify(metrics);
  if (key === metricsKey) return;
  metricsKey = key;
  const cards = metrics.map(metric => buildRow(metric, shortCodexLabel(metric)));
  $('metrics').replaceChildren(...cards);
}

function renderAntigravity(model) {
  const section = $('antigravity-section');
  section.hidden = !model.showAntigravity;
  if (!model.showAntigravity) {
    agyKey = undefined;
    $('agy-metrics').replaceChildren();
    $('agy-tag').textContent = $('agy-tag').title = '';
    $('agy-badge').hidden = true;
    $('agy-badge').classList.remove('syncing');
    $('agy-empty-copy').textContent = '';
    $('agy-badge').textContent = $('agy-source').textContent = $('agy-notice-text').textContent = '';
    return;
  }

  const agy = model.antigravity;
  const rows = model.antigravityMetrics;
  const hasRows = rows.length > 0;
  $('agy-tag').textContent = agy.account_label || 'CLI';
  $('agy-tag').title = agy.account_label || 'Antigravity CLI';

  const badge = $('agy-badge');
  badge.textContent = model.antigravityBadge;
  badge.className = agy.syncing || model.antigravityLoggingIn ? 'status-pill syncing' : 'status-pill';
  badge.hidden = !model.antigravityBadge;

  const notice = agy.unverified_preview ? '历史额度可能属于其他账号。'
    : agy.message || (agy.state === 'stale' ? '暂时无法更新，当前显示上次成功数据。' : '');
  $('agy-notice').hidden = !hasRows || agy.syncing || !notice;
  $('agy-notice-text').textContent = $('agy-notice').hidden ? '' : notice;

  const key = JSON.stringify(rows);
  if (key !== agyKey) {
    agyKey = key;
    $('agy-metrics').replaceChildren(...rows.map(metric => buildRow(metric, metric.label || metric.metric_type)));
  }
  $('agy-metrics').hidden = !hasRows;

  const showEmpty = !hasRows;
  $('agy-empty').hidden = !showEmpty;
  if (showEmpty) {
    const needsLogin = ['not_logged_in', 'reauth_required'].includes(agy.availability);
    const needsRedetect = ['unsupported_version', 'api_key', 'probe_failed'].includes(agy.availability)
      || (agy.availability === 'available' && ['error', 'rate_limited'].includes(agy.state));
    $('agy-empty-copy').textContent = agy.message || (
      agy.availability === 'detecting' ? '正在检测 Antigravity CLI…'
      : agy.availability === 'logging_in' ? '请在浏览器完成 Google 授权，完成后自动同步。'
      : '等待同步 Antigravity 额度'
    );
    $('agy-login-btn').hidden = !needsLogin;
    $('agy-redetect-btn').hidden = !needsRedetect;
  }

  const recorded = agy.summary?.last_success_at;
  const time = agy.unverified_preview && Number.isFinite(Date.parse(recorded))
    ? '记录时间 ' + new Date(recorded).toLocaleString('zh-CN') : lastSuccess(agy.summary);
  const agyFoot = hasRows ? [sources[agy.summary?.source_type] || 'CLI', time].join(' · ') : '';
  $('agy-source').textContent = agyFoot;
  $('agy-source').hidden = !agyFoot;
}

function renderSettings(model) {
  const agy = model.antigravity;
  const prefs = model.antigravityPrefs;
  $('agy-enabled-toggle').checked = Boolean(prefs.enabled);
  $('agy-enabled-toggle').disabled = busy || boot.phase !== 'ready';
  $('agy-refresh-mode').value = prefs.refresh_mode || '10m';
  $('agy-refresh-mode').disabled = busy || boot.phase !== 'ready' || !prefs.enabled;
  $('settings-agy-redetect').disabled = busy || boot.phase !== 'ready' || !prefs.enabled;
  $('agy-setting-status').textContent = agy
    ? availabilityLabel(agy.availability, agy.cli_version)
    : (prefs.enabled ? '等待本地服务' : '已关闭');
  const notInstalled = agy && ['not_installed', 'unsupported_version'].includes(agy.availability);
  $('agy-install-hint').hidden = !notInstalled;
  const needsLogin = agy && ['not_logged_in', 'reauth_required'].includes(agy.availability);
  $('settings-agy-login').hidden = !needsLogin;
}

function renderResetCredits(model = viewModel(status)) {
  const resets = model.metrics.length ? storedResets(model.resetCredits) : null;
  const stale = Boolean(resets && model.resetCredits.details_stale);
  const updatedAt = model.resetCredits?.details_updated_at;
  const key = JSON.stringify([resets, stale, updatedAt]);
  if (key === resetsKey) return;
  resetsKey = key;
  $('reset-credits').hidden = !resets;
  $('metrics').classList.toggle('with-resets', Boolean(resets));
  $('reset-credits-stale').hidden = !stale;
  $('reset-credits-stale').title = stale && Number.isFinite(Date.parse(updatedAt))
    ? `明细最后同步于 ${new Date(updatedAt).toLocaleString('zh-CN')}` : '';
  if (!resets) { $('reset-credits-times').replaceChildren(); return; }
  const entries = resets.expirations.map(expiry => {
    const item = document.createElement('span'); item.setAttribute('role', 'listitem');
    item.textContent = expiry.label;
    item.title = `${new Date(expiry.at).toLocaleString('zh-CN')} 到期`;
    item.setAttribute('aria-label', `${expiry.label} 后到期`);
    return item;
  });
  if (resets.unknown) {
    const unknown = document.createElement('span'); unknown.setAttribute('role', 'listitem');
    unknown.textContent = '到期时间暂未同步'; entries.push(unknown);
  }
  $('reset-expirations').hidden = entries.length === 0;
  $('reset-credits-empty').hidden = entries.length > 0;
  $('reset-credits-times').replaceChildren(...entries);
}

function updateButtons() {
  const model = viewModel(status);
  document.querySelectorAll('[data-action]').forEach(button => {
    const a = button.dataset.action;
    const needsBackend = ['refresh', 'login', 'logout', 'open_local', 'antigravity_redetect', 'antigravity_login'].includes(a);
    let disabled = (busy && ['refresh', 'retry', 'login', 'logout', 'antigravity_redetect', 'antigravity_login'].includes(a))
      || (needsBackend && boot.phase !== 'ready');
    if (a === 'antigravity_redetect' && !model.antigravityPrefs.enabled) disabled = true;
    button.disabled = disabled;
    if (['copy', 'open_selected'].includes(a)) button.disabled = !qrURL;
  });
  $('agy-enabled-toggle').disabled = busy || boot.phase !== 'ready';
  $('agy-refresh-mode').disabled = busy || boot.phase !== 'ready' || !model.antigravityPrefs.enabled;
  $('refresh-label').textContent = busy ? '处理中' : '刷新';
}

function clearUpdateNotice() {
  clearTimeout(updateNoticeTimer);
  updateNotice = '';
}

function renderUpdate() {
  const update = boot.update || {}, model = updateModel(update);
  $('update-dot').hidden = !model.pending;
  $('settings-button').setAttribute('aria-label', model.pending ? '设置，有新版本待更新' : '设置');
  $('current-version').textContent = update.current_version || '';
  $('update-title').textContent = model.title;
  $('update-description').textContent = model.phase === 'latest' && update.checked_at
    ? `上次检查：${new Date(update.checked_at * 1000).toLocaleString('zh-CN')}` : model.description;
  $('update-icon').src = `./assets/${model.icon}.svg`;
  $('update-symbol').dataset.tone = model.tone;
  $('update-action').disabled = model.disabled || sendingUpdate;
  $('update-recheck').hidden = !model.recheck;
  $('update-recheck').disabled = model.checking || sendingUpdate;
  $('update-recheck').textContent = model.checking ? '正在检查…' : '重新检查';
  $('update-notice').textContent = updateNotice;
  $('update-notice').hidden = !updateNotice;
  $('update-action').querySelector('span').textContent = model.label;
  $('update-action').querySelector('img').src = `./assets/${model.actionIcon}.svg`;
  $('release-notes').hidden = !model.pending;
  $('release-version').textContent = `${update.version || ''} 更新内容`;
  $('notes-copy').textContent = update.notes || '此版本未提供更新说明。';
  $('download-progress').hidden = !model.progress;
  if (model.percent == null) $('progress').removeAttribute('value'); else $('progress').value = model.percent;
  $('progress-label').textContent = model.percent == null ? `已下载 ${((update.received || 0) / 1048576).toFixed(1)} MiB` : `已下载 ${model.percent}%`;
  $('restart-note').hidden = !model.ready || model.disabled;
  $('update-later').hidden = !model.pending || model.phase === 'installing';
  $('update-later').textContent = model.phase === 'downloading' ? '返回额度，后台下载' : '稍后再说';
}

function navigate(next) {
  view = next;
  for (const id of ['home', 'qr', 'settings', 'diagnostics']) $(id).hidden = id !== view;
  $('subhead').hidden = view === 'home';
  $('view-title').textContent = { qr: '连接副屏', settings: '设置', diagnostics: '诊断信息' }[view] || '';
  document.querySelector('.scroll-body').scrollTop = 0;
  if (view === 'qr') void updateQR();
  if (view === 'settings') {
    clearUpdateNotice();
    renderUpdate();
    void checkUpdateIfStale();
  }
  if (boot.phase === 'ready') void readStatus();
}

async function updateQR(force = false) {
  const target = status?.urls?.[kind] || '';
  const key = `${kind}:${target}:${status?.healthy}:${boot.phase}`;
  if (key === qrKey && !force) return;
  qrKey = key; qrURL = ''; const sequence = ++qrSerial;
  $('qr-image').hidden = true; $('qr-url').textContent = target || '暂无可用地址';
  $('qr-status').textContent = !target || !status?.healthy ? '等待本地网络就绪' : '正在生成二维码';
  $('connection-note').textContent = kind === 'fixed' ? '固定入口依赖局域网名称解析，无法连接时请切换局域网。' : '副屏与 Mac 需连接同一局域网。';
  document.querySelectorAll('[data-kind]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.kind === kind)));
  updateButtons();
  if (!target || !status?.healthy || boot.phase !== 'ready') return;
  try {
    const result = await request(`qr_${kind}`);
    if (sequence !== qrSerial) return;
    if (!result.ok || !result.url || !result.svg) throw new Error(result.message || '无法生成二维码');
    qrURL = result.url; $('qr-url').textContent = qrURL;
    $('qr-image').src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(result.svg)}`;
    $('qr-image').hidden = false; $('qr-status').textContent = '';
  } catch (error) {
    if (sequence !== qrSerial) return;
    qrKey = ''; $('qr-status').textContent = String(error.message || error);
  }
  updateButtons();
}

function scheduleRead() {
  const model = viewModel(status);
  const fast = model.codexSyncing || model.antigravitySyncing || model.antigravityLoggingIn;
  const now = Date.now();
  fastSince = fast ? (fastSince ?? now) : null;
  nextRead = now + (fast ? (now - fastSince >= 15000 ? 2500 : 1000) : 15000);
  schedulePoll();
}

function schedulePoll() {
  clearTimeout(pollTimer);
  // Keep the local window/update heartbeat independent of quota reads.
  const active = boot.visible && !document.hidden && boot.phase === 'ready' && !reading && !busy && !posting;
  const delay = active ? Math.min(2000, Math.max(0, nextRead - Date.now())) : 2000;
  pollTimer = setTimeout(poll, delay);
}

function settleRefresh() {
  const outcome = tracker.settle(status?.dashboard);
  if (outcome) feedback(outcome.message);
}

async function readStatus(swr = false) {
  if (reading || busy || posting || boot.phase !== 'ready' || !boot.visible || document.hidden) {
    pendingRead = true;
    pendingSwr ||= swr;
    return;
  }
  reading = true;
  swr ||= pendingSwr;
  pendingSwr = pendingRead = false;
  const sequence = ++serial;
  const details = ['qr', 'diagnostics'].includes(view);
  try {
    const next = await request(swr ? 'status_swr' : details ? 'details' : 'status');
    if (sequence !== serial) return;
    if (swr && details) {
      next.urls ??= status?.urls;
      next.log_tail ??= status?.log_tail;
      pendingRead = true;
    }
    if (!next.healthy && status?.provider_prefs?.antigravity) {
      next.provider_prefs = { ...next.provider_prefs, antigravity: status.provider_prefs.antigravity };
    }
    if (!next.healthy && status?.dashboard) {
      const keepCodex = next.access_enabled !== false
        && next.account?.account_id
        && next.account.account_id === status.dashboard.account?.account_id;
      const prevAgy = status.dashboard.providers?.antigravity;
      if (keepCodex) {
        next.dashboard = status.dashboard;
      } else if (prevAgy) {
        next.dashboard = {
          account: null, state: 'empty', metrics: [], reset_credits: null,
          providers: { antigravity: prevAgy },
        };
      }
    }
    status = next;
    render();
    if (next.healthy) settleRefresh();
  } catch (error) {
    if (sequence !== serial) return;
    status = { ...status, healthy: false, health_error: `无法连接本地服务：${String(error.message || error)}` };
    render();
  } finally {
    reading = false;
    scheduleRead();
    if (pendingRead) void readStatus();
  }
}

async function poll() {
  if (pollRunning) { pendingPoll = true; return; }
  clearTimeout(pollTimer);
  pollRunning = true;
  try {
    const wasVisible = boot.visible && boot.phase === 'ready';
    const previousUpdate = boot.update;
    boot = await invoke('panel_state');
    if (updateNotice && ((previousUpdate?.checking && !boot.update?.checking)
      || previousUpdate?.phase !== boot.update?.phase
      || previousUpdate?.revision !== boot.update?.revision
      || previousUpdate?.checked_at !== boot.update?.checked_at
      || previousUpdate?.error !== boot.update?.error)) clearUpdateNotice();
    renderUpdate();
    if (boot.phase !== 'ready') render();
    if (!boot.visible && $('confirm-dialog').open) $('confirm-dialog').close();
    if (!boot.visible || document.hidden) {
      lastShow = -Infinity;
      fastSince = null;
      return;
    }
    if (boot.phase === 'ready') {
      if (!wasVisible) pendingSwr = pendingRead = true;
      if (pendingSwr) lastShow = Date.now();
      if (pendingRead || (!reading && Date.now() >= nextRead)) void readStatus();
    }
    if (boot.open_qr) navigate('qr');
    document.querySelectorAll('[data-reset]').forEach(el => {
      const text = resetRemaining(el.dataset.reset) || '';
      if (el.textContent !== text) el.textContent = text;
    });
    renderResetCredits();
  } catch (error) { boot = { phase: 'error', message: String(error.message || error) }; render(); }
  finally {
    pollRunning = false;
    if (pendingPoll) { pendingPoll = false; void poll(); }
    else schedulePoll();
  }
}

async function checkUpdateIfStale() {
  try { await invoke('update_action', { action: 'check_if_stale' }); }
  catch { /* Passive checks report results through panel_state. */ }
}

function shown() {
  if (view === 'settings') void checkUpdateIfStale();
  if (Date.now() - lastShow < 350) return;
  lastShow = Date.now();
  pendingRead = pendingSwr = true;
  void poll();
}

async function refresh() {
  if (posting) { feedback('正在同步，请稍候'); return; }
  posting = true;
  const sequence = ++serial;
  feedback('正在更新额度…');
  try {
    const result = await request('refresh');
    if (sequence !== serial) return;
    if (result.ok === false) {
      tracker.reset();
      throw new Error(result.message || '更新失败，已保留上次数据');
    }
    if (result.refresh_requests) {
      feedback(tracker.begin(result.refresh_requests));
      // The public refresh response intentionally omits previews. Re-read the local
      // panel immediately instead of briefly replacing history with an empty card.
      if (result.dashboard && !status?.dashboard?.providers?.antigravity?.unverified_preview) {
        status = { ...status, dashboard: result.dashboard, healthy: true };
        render();
        settleRefresh();
      } else pendingRead = true;
    } else {
      tracker.reset();
      posting = false;
      await readStatus();
      feedback(window.TokenBIRefresh.legacyFeedback(result, viewModel(status).resetCredits).message);
    }
  } catch (error) {
    if (sequence === serial) { feedback(String(error.message || error)); pendingRead = true; }
  } finally {
    posting = false;
    scheduleRead();
    if (pendingRead) void readStatus();
  }
}

async function perform(action, payload) {
  if (busy) return;
  if (action === 'refresh') return refresh();
  if (['logout', 'login'].includes(action)) tracker.reset();
  busy = true; ++serial; updateButtons();
  try {
    const result = await request(action, payload);
    if (result.ok === false && action !== 'antigravity_redetect') throw new Error(result.message || '操作未成功');
    if (action === 'antigravity_settings') {
      const prefs = result.provider_prefs?.antigravity ?? { ...viewModel(status).antigravityPrefs, ...payload };
      const provider = prefs.enabled === false ? null : result.provider ?? null;
      setAntigravity(provider, { ...status?.provider_prefs, ...result.provider_prefs, antigravity: prefs });
      render();
    }
    if (action === 'antigravity_redetect' && result.provider) {
      const provider = result.provider.enabled === false ? null : result.provider;
      setAntigravity(provider);
      render();
    }
    if (action === 'antigravity_login') {
      discardPreview();
      render();
    }
    if (action === 'logout') {
      // Logout only disconnects Codex; preserve Antigravity provider state intact.
      const prevDash = status?.dashboard || {};
      const prevProviders = prevDash.providers ? { ...prevDash.providers } : undefined;
      if (prevProviders?.codex) {
        prevProviders.codex = { ...prevProviders.codex, enabled: false, state: 'empty', groups: [], reset_credits: null, account_label: null };
      }
      status = {
        ...status,
        access_enabled: false,
        account: null,
        dashboard: {
          ...prevDash,
          account: null,
          state: 'empty',
          metrics: [],
          reset_credits: null,
          ...(prevProviders ? { providers: prevProviders } : {}),
        },
      };
      render();
    }
    if (action === 'retry_start') { boot.phase = 'starting'; render(); }
    else pendingRead = true;
    if (action === 'login' || action === 'antigravity_login') feedback(result.message || '登录请求已提交');
    if (action === 'antigravity_redetect') feedback(result.message || (result.ok ? '已检测到 Antigravity CLI' : '未检测到可用的 Antigravity CLI'));
    if (action === 'antigravity_settings') feedback('Antigravity 设置已更新');
  } catch (error) { feedback(String(error.message || error)); pendingRead = true; }
  finally {
    busy = false;
    if (pendingRead) void readStatus();
    if (action === 'retry_start') void poll();
    updateButtons();
  }
}

function confirmAction(action) {
  const quitting = action === 'quit';
  $('confirm-title').textContent = quitting ? '退出 Token BI？' : '退出当前账号？';
  $('confirm-copy').textContent = quitting
    ? '副屏将停止更新，重新打开 App 后恢复。'
    : '仅解除 Token BI 的 Codex 账号接入，不影响本机 Codex 登录态及 Antigravity 额度展示。';
  $('confirm-button').textContent = quitting ? '退出' : '退出账号';
  $('confirm-button').onclick = async () => {
    $('confirm-dialog').close();
    if (quitting) { try { await invoke('panel_quit'); } catch (error) { feedback(String(error)); } }
    else await perform('logout');
  };
  $('confirm-dialog').showModal();
}

async function handleAction(action) {
  if (action === 'qr' || action === 'settings' || action === 'diagnostics') return navigate(action);
  if (action === 'back') return navigate(view === 'diagnostics' ? 'settings' : 'home');
  if (action === 'cancel') return $('confirm-dialog').close();
  if (action === 'quit') return confirmAction('quit');
  if (action === 'logout') return viewModel(status).authenticated ? confirmAction('logout') : perform('login');
  if (action === 'copy') { await navigator.clipboard.writeText(qrURL); feedback('链接已复制'); return; }
  if (action === 'open_selected' || action === 'open_local') {
    const result = await request(action === 'open_selected' ? `open_${kind}` : action);
    if (result.ok === false) throw new Error(result.message || '无法打开看板');
    if (!native) feedback('预览模式，不打开真实看板');
    return;
  }
  if (action === 'retry') return perform(
    boot.phase === 'error' || status?.healthy === false || status?.running === false
      ? 'retry_start'
      : ['reauth_required', 'source_changed'].includes(viewModel(status).state) ? 'login' : 'refresh',
  );
  if (['refresh', 'login', 'antigravity_redetect', 'antigravity_login'].includes(action)) return perform(action);
}

document.addEventListener('click', event => {
  const segment = event.target.closest('[data-kind]');
  if (segment) { kind = segment.dataset.kind; void updateQR(); return; }
  const button = event.target.closest('[data-action]');
  if (button && !button.disabled) handleAction(button.dataset.action).catch(error => feedback(String(error.message || error)));
});

$('agy-enabled-toggle').addEventListener('change', event => {
  void perform('antigravity_settings', { enabled: Boolean(event.target.checked) });
});
$('agy-refresh-mode').addEventListener('change', event => {
  void perform('antigravity_settings', { refresh_mode: event.target.value });
});

$('toggle-notes').addEventListener('click', () => {
  $('notes-copy').hidden = !$('notes-copy').hidden;
  $('toggle-notes').textContent = $('notes-copy').hidden ? '展开' : '收起';
  $('toggle-notes').setAttribute('aria-expanded', String(!$('notes-copy').hidden));
});
$('update-later').addEventListener('click', () => navigate('home'));
async function sendUpdate(action, model = {}) {
  if (sendingUpdate) return;
  sendingUpdate = true;
  clearUpdateNotice();
  renderUpdate();
  let rejection;
  try {
    await invoke('update_action', { action, revision: model.revision, approval: model.approval });
  } catch (error) {
    rejection = String(error.message || error);
  } finally {
    await poll();
    sendingUpdate = false;
    if (rejection) {
      updateNotice = rejection;
      updateNoticeTimer = setTimeout(() => { clearUpdateNotice(); renderUpdate(); }, 9000);
    }
    renderUpdate();
  }
}
$('update-recheck').addEventListener('click', () => void sendUpdate('check'));
$('update-action').addEventListener('click', () => {
  const model = updateModel(boot.update);
  if (!model.disabled) void sendUpdate(model.action, model);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !$('confirm-dialog').open) {
    event.preventDefault(); if (view !== 'home') navigate('home'); else invoke('panel_hide').catch(error => feedback(String(error)));
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'r') { event.preventDefault(); void perform('refresh'); }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { lastShow = -Infinity; fastSince = null; }
  else shown();
});
window.addEventListener('focus', shown);
if (native && window.__TAURI__.event?.listen) {
  Promise.resolve(window.__TAURI__.event.listen('panel-shown', shown)).catch(() => { /* focus and visibility fallback */ });
}
await poll();
if (scenario === 'qr') navigate('qr');
