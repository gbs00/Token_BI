// Explicit preview only. No accounts, sidecars, or production endpoints are accessed.
export function createPreview(scenario) {
  let signedIn = scenario !== 'logged-out', failed = scenario === 'error';
  let agyEnabled = scenario !== 'codex-only', agyRefreshMode = '10m';
  const now = Date.now();
  const urls = { local: 'http://127.0.0.1:8787/dashboard', lan: 'http://192.168.1.20:8787/dashboard', fixed: 'http://token-bi-demo.local:8787/dashboard' };
  function status() {
    const account = signedIn ? { masked_email: 'demo****@example.com', status: 'active', account_id: 'preview' } : null;
    const codexMetrics = signedIn ? [
      { metric_type: 'session', key: 'codex:codex:session', group_id: 'codex', label: '5h 额度', remaining_pct: scenario === 'critical' ? 9 : 93, reset_at: new Date(now + 7860000 + 59000).toISOString() },
      { metric_type: 'weekly', key: 'codex:codex:weekly', group_id: 'codex', label: '周额度', remaining_pct: scenario === 'critical' ? 18 : 83, reset_at: new Date(now + 565200000 + 59000).toISOString() },
    ] : [];
    const agyGroups = agyEnabled ? [
      {
        group_id: 'gemini', label: 'Gemini', metrics: [
          { metric_type: 'session', key: 'antigravity:gemini:session', group_id: 'gemini', label: 'Gemini · 5h', remaining_pct: 97, reset_at: new Date(now + 7920000 + 59000).toISOString() },
          { metric_type: 'weekly', key: 'antigravity:gemini:weekly', group_id: 'gemini', label: 'Gemini · 7d', remaining_pct: scenario === 'critical' ? 2 : 99, reset_at: new Date(now + 594000000 + 59000).toISOString() },
        ],
      },
      {
        group_id: 'claude_gpt', label: 'Claude/GPT', metrics: [
          { metric_type: 'session', key: 'antigravity:claude_gpt:session', group_id: 'claude_gpt', label: 'Claude/GPT · 5h', remaining_pct: 100, reset_at: null },
          { metric_type: 'weekly', key: 'antigravity:claude_gpt:weekly', group_id: 'claude_gpt', label: 'Claude/GPT · 7d', remaining_pct: 100, reset_at: null },
        ],
      },
    ] : [];
    const resetCredits = signedIn ? { available_count: 3, expires_at: [506, 19320, 20880].map(minutes => new Date(now + minutes * 60000 + 59000).toISOString()) } : null;
    return {
      running: true, healthy: true, account, access_enabled: signedIn, urls, log_tail: 'Local preview. No services started.',
      provider_prefs: { antigravity: { enabled: agyEnabled, refresh_mode: agyRefreshMode } },
      dashboard: {
        account, state: signedIn ? failed ? 'stale' : 'ready' : 'empty', message: failed ? '同步失败：网络连接超时。' : '',
        summary: { source_type: 'oauth', last_success_at: new Date(now - (failed ? 720000 : 0)).toISOString() },
        reset_credits: resetCredits,
        metrics: codexMetrics,
        providers: {
          codex: {
            provider_id: 'codex', label: 'Codex', enabled: signedIn, availability: signedIn ? 'available' : 'disabled',
            state: signedIn ? (failed ? 'stale' : 'ready') : 'empty', account_label: account?.masked_email || null,
            summary: { source_type: 'oauth', last_success_at: new Date(now - (failed ? 720000 : 0)).toISOString() },
            groups: codexMetrics.length ? [{ group_id: 'codex', label: 'Codex', metrics: codexMetrics }] : [],
            reset_credits: resetCredits,
          },
          antigravity: {
            provider_id: 'antigravity', label: 'Antigravity', enabled: agyEnabled,
            availability: agyEnabled ? 'available' : 'disabled', state: agyEnabled ? 'ready' : 'empty',
            syncing: false, account_label: agyEnabled ? 'demo****@example.com' : null, cli_version: '1.5.30',
            refresh_mode: agyRefreshMode,
            summary: { source_type: 'cli', last_success_at: new Date(now - 60000).toISOString() },
            groups: agyGroups,
          },
        },
      },
    };
  }
  return {
    async invoke(command, args) {
      if (command === 'panel_state') return { phase: 'ready', visible: true, update: { phase: 'idle', current_version: '1.2.9' } };
      if (command === 'update_action') throw new Error('预览模式不会连接真实更新服务。');
      if (command === 'panel_hide' || command === 'panel_quit') return;
      if (command !== 'panel_action') throw new Error('Unknown preview command');
      const action = args.action;
      if (action === 'status' || action === 'details') return status();
      if (action === 'logout') signedIn = false;
      if (action === 'login') signedIn = true;
      if (action === 'refresh') failed = false;
      if (action === 'antigravity_settings') {
        if (typeof args.payload?.enabled === 'boolean') agyEnabled = args.payload.enabled;
        if (args.payload?.refresh_mode) agyRefreshMode = args.payload.refresh_mode;
      }
      if (action.startsWith('qr_')) {
        const kind = action.slice(3);
        const response = await fetch(`/preview-qr?kind=${kind}`);
        if (!response.ok) throw new Error('请使用 npm run desktop:preview 查看二维码');
        return response.json();
      }
      return { ok: true, message: action === 'login' ? '预览账号已登录' : '' };
    },
  };
}
