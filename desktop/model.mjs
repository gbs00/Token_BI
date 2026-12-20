export function visibleMetrics(metrics = []) {
  return metrics.filter(m => {
    const minutes = m.window_minutes ?? (m.window_seconds == null ? null : Math.floor(m.window_seconds / 60));
    return (['session', 'weekly'].includes(m.metric_type) || [300, 10080].includes(minutes)) &&
      typeof m.remaining_pct === 'number' && Number.isFinite(m.remaining_pct);
  }).map(m => ({ ...m, remaining_pct: Math.max(0, Math.min(100, m.remaining_pct)) }));
}

export function providerMetrics(provider) {
  if (!provider || !Array.isArray(provider.groups)) return [];
  const rows = [];
  for (const group of provider.groups) {
    if (!group || !Array.isArray(group.metrics)) continue;
    for (const m of group.metrics) {
      if (!m || typeof m !== 'object') continue;
      const validPct = typeof m.remaining_pct === 'number' && Number.isFinite(m.remaining_pct);
      rows.push({
        ...m,
        key: m.key || `${provider.provider_id || 'provider'}:${group.group_id || 'group'}:${m.metric_type || rows.length}`,
        group_id: m.group_id || group.group_id || '',
        remaining_pct: validPct ? Math.max(0, Math.min(100, m.remaining_pct)) : null,
      });
    }
  }
  return rows;
}

export function shortCodexLabel(metric) {
  const minutes = metric?.window_minutes ?? (metric?.window_seconds == null ? null : Math.floor(metric.window_seconds / 60));
  if (metric?.metric_type === 'session' || minutes === 300) return '5h';
  if (metric?.metric_type === 'weekly' || minutes === 10080) return '7d';
  return metric?.label || '';
}

export function tier(value) {
  return value > 75 ? 'high' : value > 50 ? 'medium' : value > 25 ? 'low' : 'critical';
}

export function tone(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'unknown';
  return value <= 10 ? 'critical' : value <= 25 ? 'warn' : 'normal';
}

export function resetRemaining(resetAt, now = Date.now()) {
  const target = Date.parse(resetAt);
  if (!Number.isFinite(target)) return null;
  if (target <= now) return '等待更新';
  if (target - now <= 60000) return '即将重置';
  const minutes = Math.floor((target - now) / 60000);
  const days = Math.floor(minutes / 1440), hours = Math.floor(minutes % 1440 / 60), remainder = minutes % 60;
  return [days && `${days}d`, hours && `${hours}h`, !days && remainder && `${remainder}m`].filter(Boolean).slice(0, 2).join(' ');
}

export function lastSuccess(summary = {}, now = Date.now()) {
  const target = Date.parse(summary.last_success_at || summary.updated_at);
  if (!Number.isFinite(target)) return '等待首次同步';
  const minutes = Math.max(0, Math.floor((now - target) / 60000));
  return minutes < 1 ? '刚刚更新' : minutes < 60 ? `${minutes} 分钟前更新` : `${new Date(target).toLocaleString('zh-CN', {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})} 更新`;
}

export function storedResets(credits, now = Date.now()) {
  if (!Number.isSafeInteger(credits?.available_count) || credits.available_count < 0) return null;
  const dates = (Array.isArray(credits.expires_at) ? credits.expires_at : [])
    .map(value => Date.parse(value)).filter(Number.isFinite).sort((a, b) => a - b).slice(0, credits.available_count);
  const expired = dates.filter(date => date <= now).length;
  return {
    count: Math.max(0, credits.available_count - expired),
    unknown: Math.max(0, credits.available_count - dates.length),
    expirations: dates.filter(date => date > now).map(date => {
      const minutes = Math.floor((date - now) / 60000);
      const days = Math.floor(minutes / 1440), hours = Math.floor(minutes % 1440 / 60);
      const label = minutes < 1 ? '不足 1m' : [days && `${days}d`, hours && `${hours}h`, !days && minutes % 60 && `${minutes % 60}m`].filter(Boolean).join(' ');
      return { at: new Date(date).toISOString(), label };
    }),
  };
}

export const sources = {
  oauth: 'OAuth',
  cli_rpc: 'CLI RPC',
  cli: 'CLI',
  web_session: 'Web Session',
  dom_fallback: 'Web 页面兼容',
  local_snapshot: '本地测试数据',
};

export function availabilityLabel(availability, cliVersion) {
  const ver = cliVersion ? `v${cliVersion}` : '';
  const map = {
    available: ver ? `${ver} · 已连接` : '已连接',
    detecting: '检测中…',
    probe_failed: '暂未确认账号，请重试',
    logging_in: '等待浏览器完成登录…',
    not_installed: '未检测到 agy CLI',
    unsupported_version: ver ? `${ver}（需 ≥ 1.5.22）` : '版本过低（需 ≥ 1.5.22）',
    not_logged_in: '未登录 Google 账号',
    reauth_required: '登录已失效',
    api_key: 'API Key 模式（无订阅额度）',
    disabled: '已关闭',
  };
  return map[availability] || availability || '未知状态';
}

export function updateModel(update = {}) {
  const phase = update.phase || 'idle', version = update.version || '';
  const ready = update.package_ready ?? phase === 'ready';
  const retry = ready ? ['重启完成更新', 'install'] : ['重新下载', 'download'];
  const entries = {
    idle: ['检查应用更新', '尚未检查', '检查更新', 'check', 'refresh-cw'],
    checking: ['正在检查更新', '正在连接更新服务…', '正在检查…', 'check', 'refresh-cw'],
    latest: ['已是最新版本', '检查完成', '检查更新', 'check', 'check'],
    available: [`发现新版本 ${version}`, '可下载并在准备好后重启安装。', '立即更新', 'download', 'download'],
    downloading: [`正在下载 ${version}`, '下载期间可继续查看额度。', '下载中…', 'download', 'download'],
    ready: [`更新已准备好 ${version}`.trim(), '安装包已通过签名校验。', '重启完成更新', 'install', 'arrow-up-to-line'],
    installing: ['正在完成更新', '正在确认版本并准备重启 Token BI…', '正在更新…', 'install', 'refresh-cw'],
    check_error: ['暂时无法检查更新', '', ...(ready ? retry : update.available ? ['立即更新', 'download'] : ['重新检查', 'check']), 'triangle-alert'],
    download_error: ['下载未完成', '', ...retry, 'triangle-alert'],
    install_error: ['安装未完成', '', ...retry, 'triangle-alert'],
  };
  const [title, description, label, action, icon] = entries[phase] || entries.idle;
  const error = phase.endsWith('_error');
  const disabled = ['checking', 'downloading', 'installing'].includes(phase);
  const checking = Boolean(update.checking) || phase === 'checking';
  const approval = update.continue;
  const canContinue = !disabled && update.available && approval?.token
    && approval.version === version
    && approval.action === (ready ? 'continue_install' : 'continue_download');
  const finalAction = canContinue ? approval.action : action;
  const activeError = !disabled && Boolean(update.error);
  const showError = error || activeError;
  const statusIcon = showError ? 'triangle-alert' : icon;
  const actionIcon = phase === 'installing'
    ? 'refresh-cw'
    : ({
      check: 'refresh-cw',
      download: 'download',
      continue_download: 'download',
      install: 'arrow-up-to-line',
      continue_install: 'arrow-up-to-line',
    }[finalAction] || 'refresh-cw');
  const recheck = !disabled && update.available && (phase === 'available' || phase === 'ready' || error);
  return { phase, title, description: showError && update.error ? update.error : (update.preparing ? '正在确认最新版本…' : description),
    label: canContinue ? `继续${ready ? '安装' : '下载'} ${version}` : label,
    action: finalAction, icon: statusIcon, actionIcon, approval: canContinue ? approval.token : undefined,
    revision: update.revision, disabled, checking, recheck, ready,
    progress: phase === 'downloading' && !update.preparing,
    pending: Boolean(update.available), tone: showError ? 'error' : phase === 'ready' || phase === 'latest' ? 'success' : update.available ? 'available' : 'neutral',
    percent: update.total > 0 ? Math.min(100, Math.floor((update.received || 0) / update.total * 100)) : null,
  };
}

function panelAntigravity(status) {
  const provider = status?.dashboard?.providers?.antigravity;
  if (!provider || provider.enabled === false || status.provider_prefs?.antigravity?.enabled === false) return null;
  if (status.healthy === false) {
    if (provider.unverified_preview || provider.availability !== 'available') return null;
    return { ...provider, syncing: false, state: 'stale', message: provider.groups?.length
      ? '本地服务暂不可用，当前显示上次成功数据。' : '本地服务暂不可用。' };
  }
  if (provider.availability === 'available' && !provider.unverified_preview) {
    return provider;
  }
  const preview = provider.unverified_preview && ['detecting', 'probe_failed'].includes(provider.availability);
  return { ...provider, account_label: null, groups: preview ? provider.groups : [] };
}

function antigravityBadge(provider, hasRows) {
  if (!provider) return '';
  if (provider.unverified_preview && hasRows) {
    return provider.availability === 'detecting' ? '历史记录 · 正在确认账号' : '历史记录 · 暂未确认账号';
  }
  if (provider.state === 'stale' && hasRows) return provider.syncing ? '上次数据 · 更新中…' : '上次记录';
  if (provider.syncing) return '更新中…';
  if (provider.availability === 'logging_in') return '登录中…';
  if (['not_logged_in', 'reauth_required'].includes(provider.availability)) return '需登录';
  return '';
}

export function viewModel(status) {
  const payload = status?.dashboard;
  const allowed = status?.access_enabled !== false;
  const account = allowed ? (payload ? payload.account : status?.account) : null;
  const metrics = allowed ? visibleMetrics(payload?.metrics) : [];
  const rawAgy = panelAntigravity(status);
  const agyPrefs = status?.provider_prefs?.antigravity || (rawAgy
    ? { enabled: rawAgy.enabled !== false, refresh_mode: rawAgy.refresh_mode || '10m' }
    : { enabled: false, refresh_mode: '10m' });
  const showAntigravity = Boolean(
    rawAgy && agyPrefs.enabled && rawAgy.enabled !== false && !['disabled', 'not_installed'].includes(rawAgy.availability),
  );
  const antigravityMetrics = showAntigravity ? providerMetrics(rawAgy) : [];
  return {
    account,
    metrics,
    resetCredits: allowed && account ? payload?.reset_credits : null,
    summary: payload?.summary || {},
    state: status?.healthy === false && metrics.length ? 'stale' : payload?.state || 'empty',
    message: status?.healthy === false ? '' : payload?.message || '',
    authenticated: Boolean(allowed && account?.status === 'active'),
    codexSyncing: Boolean(status?.healthy !== false && allowed && payload?.providers?.codex?.syncing),
    antigravityLoggingIn: Boolean(rawAgy?.enabled !== false && rawAgy?.availability === 'logging_in' && rawAgy.state !== 'error'),
    antigravity: rawAgy,
    antigravityPrefs: agyPrefs,
    showAntigravity,
    antigravityMetrics,
    antigravityBadge: antigravityBadge(rawAgy, antigravityMetrics.length > 0),
    antigravitySyncing: Boolean(rawAgy?.enabled !== false && rawAgy?.syncing),
  };
}
