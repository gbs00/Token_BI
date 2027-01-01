import test from 'node:test';
import assert from 'node:assert/strict';
import { createPreview } from '../desktop/preview.mjs';
import {
  visibleMetrics, providerMetrics, shortCodexLabel, tier, tone,
  resetRemaining, lastSuccess, viewModel, updateModel, storedResets, availabilityLabel,
} from '../desktop/model.mjs';

test('quota thresholds apply identically to every window, including 0 and 100', () => {
  assert.deepEqual([0,25,26,50,51,75,76,99,100].map(tier), ['critical','critical','low','low','medium','medium','high','high','high']);
});
test('single window stays single; absent/unknown metrics never become 0%', () => {
  const metrics = [{metric_type:'weekly', remaining_pct:99}, {metric_type:'session',remaining_pct:null}, {metric_type:'other',remaining_pct:50}];
  assert.deepEqual(visibleMetrics(metrics), [metrics[0]]);
  assert.equal(visibleMetrics([{metric_type:'session', remaining_pct:0}]).length, 1);
});
test('known official window duration is supported and values are bounded', () => {
  assert.equal(visibleMetrics([{window_seconds:18000,remaining_pct:101}])[0].remaining_pct, 100);
  assert.equal(visibleMetrics([{window_minutes:10080,remaining_pct:-1}])[0].remaining_pct, 0);
});
test('reset time uses backend deadline and same minute rounding as dashboard', () => {
  const now = Date.parse('2026-09-12T00:00:00Z');
  assert.equal(resetRemaining('2026-09-12T03:38:00Z',now), '3h 38m');
  assert.equal(resetRemaining('2026-09-15T09:00:00Z',now), '3d 9h');
  assert.equal(resetRemaining('2026-09-12T00:01:00Z',now), '即将重置');
  assert.equal(resetRemaining('2026-09-12T00:00:00Z',now), '等待更新');
  assert.equal(resetRemaining('2026-09-11T03:00:00Z',now), '等待更新');
  assert.equal(resetRemaining(null,now), null);
});
test('last success does not advance to last attempt time', () => {
  const now = Date.parse('2026-09-12T00:12:00Z');
  assert.equal(lastSuccess({last_success_at:'2026-09-12T00:00:00Z', last_attempt_at:new Date(now).toISOString()}, now), '12 分钟前更新');
});
test('paused access hides cached account and quota', () => {
  const model = viewModel({access_enabled:false,account:{masked_email:'old'},dashboard:{account:{status:'active'},metrics:[{metric_type:'weekly',remaining_pct:80}]}});
  assert.equal(model.account, null); assert.deepEqual(model.metrics, []); assert.equal(model.authenticated, false);
});
test('authoritative empty account cannot fall back to stale console identity', () => {
  assert.equal(viewModel({account:{masked_email:'old'},dashboard:{account:null}}).account, null);
});

test('stored resets retain the count and sort individual expiry countdowns', () => {
  const now = Date.parse('2030-01-01T00:00:00Z');
  const dates = [20880, 506, 19320].map(minutes => new Date(now + minutes * 60000).toISOString());
  const result = storedResets({available_count:3, expires_at:dates}, now);
  assert.equal(result.count, 3);
  assert.equal(result.unknown, 0);
  assert.deepEqual(result.expirations.map(e=>e.label), ['8h 26m', '13d 10h', '14d 12h']);
});
test('expired resets disappear locally, unknown dates do not invent expiries', () => {
  const now = Date.parse('2030-01-01T00:00:00Z');
  const result = storedResets({available_count:4, expires_at:['2029-01-01T00:00:00Z', null, 'invalid', '2030-01-01T00:00:30Z']}, now);
  assert.equal(result.count, 3);
  assert.equal(result.unknown, 2);
  assert.deepEqual(result.expirations.map(e=>e.label), ['不足 1m']);
});
test('missing reset data is not zero, and partial details never determine total count', () => {
  for (const credits of [null, {}, {available_count:-1}, {available_count:'3'}, {available_count:true}]) assert.equal(storedResets(credits), null);
  assert.deepEqual(storedResets({available_count:0, expires_at:[]}), {count:0,unknown:0,expirations:[]});
  assert.deepEqual(storedResets({available_count:3, expires_at:null}), {count:3,unknown:3,expirations:[]});
});
test('disconnect or missing account hides reset metadata', () => {
  const dashboard = {account:{status:'active'},reset_credits:{available_count:3}};
  assert.equal(viewModel({access_enabled:false,dashboard}).resetCredits, null);
  assert.equal(viewModel({dashboard:{...dashboard,account:null}}).resetCredits, null);
  assert.equal(viewModel({dashboard}).resetCredits.available_count, 3);
});

test('every update phase maps to an explicit action, valid icons, and busy guard', () => {
  for (const [phase, action, disabled, icon, actionIcon] of [
    ['idle', 'check', false, 'refresh-cw', 'refresh-cw'],
    ['checking', 'check', true, 'refresh-cw', 'refresh-cw'],
    ['latest', 'check', false, 'check', 'refresh-cw'],
    ['available', 'download', false, 'download', 'download'],
    ['downloading', 'download', true, 'download', 'download'],
    ['ready', 'install', false, 'arrow-up-to-line', 'arrow-up-to-line'],
    ['installing', 'install', true, 'refresh-cw', 'refresh-cw'],
    ['check_error', 'check', false, 'triangle-alert', 'refresh-cw'],
    ['download_error', 'download', false, 'triangle-alert', 'download'],
    ['install_error', 'download', false, 'triangle-alert', 'download'],
  ]) {
    const model = updateModel({phase});
    assert.equal(model.action, action, phase);
    assert.equal(model.disabled, disabled, phase);
    assert.equal(model.icon, icon, phase);
    assert.equal(model.actionIcon, actionIcon, phase);
    assert.ok(model.label && model.title);
  }
});
test('pending update survives failed checks and indeterminate downloads', () => {
  const model = updateModel({phase:'check_error',available:true,error:'网络暂不可用'});
  assert.equal(model.pending, true);
  assert.equal(model.action, 'download');
  assert.equal(model.icon, 'triangle-alert');
  assert.equal(model.actionIcon, 'download');
  assert.equal(model.description, '网络暂不可用');
  assert.equal(updateModel({received:100}).percent, null);
  assert.equal(updateModel({received:25,total:100}).percent, 25);
  assert.equal(updateModel({received:200,total:100}).percent, 100);
  assert.equal(updateModel().pending, false);
});

test('background checks and check errors preserve the pending version and primary action', () => {
  for (const [phase, action, expectedIcon] of [['available', 'download', 'download'], ['ready', 'install', 'arrow-up-to-line']]) {
    const snapshot = {phase, available:true, package_ready:phase === 'ready', version:'1.3.0', revision:'12'};
    const checking = updateModel({...snapshot, checking:true});
    assert.equal(checking.action, action);
    assert.equal(checking.icon, expectedIcon);
    assert.equal(checking.actionIcon, expectedIcon);
    assert.equal(checking.revision, '12');
    assert.equal(checking.disabled, false);
    assert.equal(checking.recheck, true);
    assert.equal(checking.checking, true);
    assert.match(checking.title, /1\.3\.0/);
    const failed = updateModel({...snapshot, error:'网络超时'});
    assert.equal(failed.phase, phase);
    assert.equal(failed.action, action);
    assert.equal(failed.icon, 'triangle-alert');
    assert.equal(failed.actionIcon, expectedIcon);
    assert.equal(failed.recheck, true);
    assert.equal(failed.description, '网络超时');
    assert.equal(failed.disabled, false);
    assert.equal(failed.tone, 'error');
    const checkErr = updateModel({...snapshot, phase:'check_error', error:'清单无效'});
    assert.equal(checkErr.action, action);
    assert.equal(checkErr.icon, 'triangle-alert');
    assert.equal(checkErr.actionIcon, expectedIcon);
  }
  const installErrReady = updateModel({phase:'install_error', available:true, package_ready:true});
  assert.equal(installErrReady.action, 'install');
  assert.equal(installErrReady.icon, 'triangle-alert');
  assert.equal(installErrReady.actionIcon, 'arrow-up-to-line');
  assert.equal(updateModel({phase:'check_error', available:false}).recheck, false);
  const rechecking = updateModel({phase:'checking', checking:true, error:'上次检查失败'});
  assert.equal(rechecking.icon, 'refresh-cw');
  assert.equal(rechecking.actionIcon, 'refresh-cw');
  assert.equal(rechecking.tone, 'neutral');
  assert.equal(rechecking.description, '正在连接更新服务…');
});

test('offline choices display the exact version and only send the matching approval', () => {
  for (const ready of [false, true]) {
    const action = ready ? 'continue_install' : 'continue_download';
    const expectedActionIcon = ready ? 'arrow-up-to-line' : 'download';
    const state = {phase:ready ? 'install_error' : 'download_error', available:true,
      package_ready:ready, version:'1.3.0', revision:'12',
      error:'暂时无法确认最新版本，上次发现版本为 1.3.0。',
      continue:{action, version:'1.3.0', token:'14'}};
    const model = updateModel(state);
    assert.equal(model.action, action);
    assert.equal(model.icon, 'triangle-alert');
    assert.equal(model.actionIcon, expectedActionIcon);
    assert.equal(model.label, ready ? '继续安装 1.3.0' : '继续下载 1.3.0');
    assert.equal(model.approval, '14');
    assert.equal(model.recheck, true);
    const checking = updateModel({...state, checking:true});
    assert.equal(checking.action, action);
    assert.equal(checking.label, model.label);
    assert.equal(checking.approval, '14');
    assert.equal(checking.description, state.error);
    assert.equal(checking.disabled, false);
    assert.equal(checking.checking, true);
    for (const invalid of [
      {...state, phase:'latest', available:false, version:null},
      {...state, version:'1.3.1'},
      {...state, continue:{...state.continue, action:'check'}},
      {...state, available:false},
    ]) {
      assert.equal(updateModel(invalid).approval, undefined);
      assert.notEqual(updateModel(invalid).action, action);
    }
  }
  assert.equal(updateModel({phase:'downloading', preparing:true}).progress, false);
  assert.equal(updateModel({phase:'downloading'}).progress, true);
});

test('clam tone highlights critical <=10% and warn <=25% cleanly', () => {
  assert.deepEqual([0, 2, 10, 11, 25, 26, 61, 100].map(tone), [
    'critical', 'critical', 'critical', 'warn', 'warn', 'normal', 'normal', 'normal',
  ]);
  assert.equal(tone(null), 'unknown');
  assert.equal(tone(undefined), 'unknown');
});

test('antigravity metrics flatten all four windows without metric_type deduplication', () => {
  const provider = {
    provider_id: 'antigravity',
    enabled: true,
    availability: 'available',
    groups: [
      { group_id: 'gemini', label: 'Gemini', metrics: [
        { metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 97, reset_at: '2026-12-13T12:00:00Z' },
        { metric_type: 'weekly', label: 'Gemini · 7d', remaining_pct: 2, reset_at: '2026-12-20T00:50:00Z' },
      ] },
      { group_id: 'claude_gpt', label: 'Claude/GPT', metrics: [
        { metric_type: 'session', label: 'Claude/GPT · 5h', remaining_pct: 100, reset_at: null },
        { metric_type: 'weekly', label: 'Claude/GPT · 7d', remaining_pct: null, reset_at: null },
      ] },
    ],
  };
  const rows = providerMetrics(provider);
  assert.equal(rows.length, 4);
  assert.deepEqual(rows.map(r => r.label), ['Gemini · 5h', 'Gemini · 7d', 'Claude/GPT · 5h', 'Claude/GPT · 7d']);
  assert.deepEqual(rows.map(r => r.remaining_pct), [97, 2, 100, null]);
  assert.equal(shortCodexLabel({ metric_type: 'session' }), '5h');
  assert.equal(shortCodexLabel({ metric_type: 'weekly' }), '7d');
});

test('codex logout hides codex metrics while keeping antigravity visible', () => {
  const agy = {
    provider_id: 'antigravity', enabled: true, availability: 'available', state: 'ready', cli_version: '1.5.30',
    groups: [{ group_id: 'gemini', label: 'Gemini', metrics: [{ metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 95 }] }],
  };
  const model = viewModel({
    access_enabled: false,
    dashboard: { account: null, metrics: [], providers: { antigravity: agy } },
  });
  assert.equal(model.authenticated, false);
  assert.deepEqual(model.metrics, []);
  assert.equal(model.showAntigravity, true);
  assert.equal(model.antigravityMetrics.length, 1);
  assert.equal(availabilityLabel('available', '1.5.30'), 'v1.5.30 · 已连接');
});

test('only explicitly marked history can show before login, without the old account', () => {
  const agy = {
    enabled: true, state: 'stale', syncing: true, account_label: 'old****@example.test',
    groups: [{group_id:'gemini', metrics:[{metric_type:'session', remaining_pct:0}]}],
  };
  const model = fields => viewModel({ dashboard: { providers: { antigravity: { ...agy, ...fields } } } });
  for (const [availability, badge] of [
    ['detecting', '历史记录 · 正在确认账号'], ['probe_failed', '历史记录 · 暂未确认账号'],
  ]) {
    const preview = model({ availability, unverified_preview: true, syncing: availability === 'detecting' });
    assert.equal(preview.antigravityBadge, badge);
    assert.equal(preview.antigravity.account_label, null);
    assert.equal(preview.antigravityMetrics[0].remaining_pct, 0);
    assert.deepEqual(model({availability}).antigravityMetrics, []);
  }
  for (const availability of ['available', 'not_logged_in', 'logging_in', 'disabled', 'api_key']) {
    assert.deepEqual(model({availability, unverified_preview:true}).antigravityMetrics, []);
  }
  const verified = model({ availability: 'available' });
  assert.equal(verified.antigravityBadge, '上次数据 · 更新中…');
  assert.equal(verified.antigravity.account_label, agy.account_label);
  assert.equal(model({availability:'available', syncing:false}).antigravityBadge, '上次记录');
  assert.equal(model({availability:'available', state:'ready'}).antigravityBadge, '更新中…');
});

test('antigravity auto-hides when not_installed or disabled', () => {
  for (const availability of ['not_installed', 'disabled']) {
    const model = viewModel({
      dashboard: { providers: { antigravity: { provider_id: 'antigravity', enabled: availability !== 'disabled', availability, groups: [] } } },
    });
    assert.equal(model.showAntigravity, false);
  }
});

test('antigravity fast-polls only while syncing or actively logging in without error', () => {
  for (const state of [
    { syncing: true, availability: 'available' },
    { syncing: true, availability: 'detecting' },
    { syncing: false, availability: 'logging_in', state: 'empty' },
  ]) {
    const model = viewModel({
      dashboard: { providers: { antigravity: { provider_id: 'antigravity', enabled: true, ...state, groups: [] } } },
    });
    assert.equal(model.antigravitySyncing || model.antigravityLoggingIn, true);
  }
  for (const state of [
    { syncing: false, availability: 'available', state: 'ready' },
    { syncing: false, availability: 'detecting', state: 'empty' },
    { syncing: false, availability: 'probe_failed', state: 'error' },
    { syncing: false, availability: 'logging_in', state: 'error' },
  ]) {
    const model = viewModel({
      dashboard: { providers: { antigravity: { provider_id: 'antigravity', enabled: true, ...state, groups: [] } } },
    });
    assert.equal(model.antigravitySyncing, false);
  }
  assert.equal(availabilityLabel('probe_failed'), '暂未确认账号，请重试');
});

import '../app/static/js/refresh.js';

test('manual feedback follows only accepted attempts and latches independent outcomes', () => {
  const tracker = globalThis.TokenBIRefresh.createTracker();
  for (const [status, text] of [
    ['cooldown', '刚刚已刷新，正在显示最近数据'],
    ['backoff', '请求受限，稍后自动重试'],
    ['joined', '正在同步，请稍候'],
  ]) assert.equal(tracker.begin({ codex: { status, attempt_id: 'c' } }), text);

  assert.equal(tracker.begin({
    codex: { status: 'started', attempt_id: 'c' }, antigravity: { status: 'joined', attempt_id: 'a' },
  }), '正在更新额度…');
  const providers = {
    codex: { state: 'ready', attempt_id: 'c', attempt_status: 'success' },
    antigravity: { state: 'ready', syncing: true, attempt_id: 'a', attempt_status: 'running' },
  };
  assert.equal(tracker.settle({ providers }), null);
  providers.codex = { attempt_id: 'newer', attempt_status: 'failed' };
  providers.antigravity = { state: 'ready', attempt_id: 'a', attempt_status: 'failed' };
  assert.match(tracker.settle({ providers }).message, /部分成功/);
  assert.equal(tracker.settle({ providers }), null);
  tracker.begin({ codex: { status: 'started', attempt_id: 'c' } });
  providers.codex = { state: 'ready', attempt_id: 'different', attempt_status: 'success' };
  assert.equal(tracker.settle({ providers }).danger, true);
  tracker.begin({ antigravity: { status: 'disabled' }, codex: { status: 'started', attempt_id: 'c' } });
  providers.codex.attempt_id = 'c';
  const reset_credits = { available_count: 2, expires_at: [null, null] };
  assert.equal(tracker.settle({ providers, reset_credits }).message, '额度已更新，存储重置明细待同步');
});

test('codex sync is independent of visible metrics', () => {
  const model = viewModel({ dashboard: { providers: { codex: { syncing: true } } } });
  assert.equal(model.codexSyncing, true);
  assert.deepEqual(model.metrics, []);
  assert.equal(model.antigravitySyncing, false);
});

test('legacy feedback counts only fresh outcomes from available providers', () => {
  const { legacyFeedback } = globalThis.TokenBIRefresh;
  const ready = { state: 'ready', metrics: [{ remaining_pct: 99 }] };
  const credits = { available_count: 1, expires_at: [] };
  const codex = { ok: true, cached: true };
  const antigravity = { ok: false, availability: 'not_installed' };
  const cached = legacyFeedback({ ...ready, refresh_results: { codex, antigravity } }, credits);
  assert.deepEqual(cached, { message: 'Codex 使用最近缓存', danger: false });
  const partial = legacyFeedback({ ...ready, results: [codex, { provider_id: 'antigravity', ok: true }] }, credits);
  assert.match(partial.message, /部分成功.*Antigravity 已更新.*Codex 使用最近缓存/);
  assert.doesNotMatch(partial.message, /明细待同步/);
  const failed = legacyFeedback({ ...ready, refresh_results: { antigravity: { ok: false } } });
  assert.equal(failed.danger, true);
  assert.doesNotMatch(failed.message, /已同步|已更新/);
  assert.match(legacyFeedback({ ...ready, cached: true }).message, /缓存/);
});

test('preview joins running attempts and enforces separate 5s and 30s cooldowns', async t => {
  let time = 0;
  t.mock.method(Date, 'now', () => time++);
  const preview = createPreview();
  const refresh = () => preview.invoke('panel_action', { action: 'refresh' });
  const start = time;
  const first = (await refresh()).refresh_requests;
  for (const request of Object.values(first)) assert.equal(request.status, 'started');
  const joined = (await refresh()).refresh_requests;
  for (const name of ['codex', 'antigravity']) {
    assert.equal(joined[name].status, 'joined');
    assert.equal(joined[name].attempt_id, first[name].attempt_id);
  }
  time = start + 1000;
  const mixed = await refresh();
  assert.equal(mixed.dashboard.providers.codex.attempt_status, 'success');
  assert.deepEqual(mixed.refresh_requests.codex, { status: 'cooldown', attempt_id: null, retry_after_seconds: 4 });
  assert.equal(mixed.refresh_requests.antigravity.status, 'joined');
  time = start + 5000;
  const next = (await refresh()).refresh_requests;
  assert.equal(next.codex.status, 'started');
  assert.notEqual(next.codex.attempt_id, first.codex.attempt_id);
  assert.deepEqual(next.antigravity, { status: 'cooldown', attempt_id: null, retry_after_seconds: 25 });
  time = start + 29999;
  assert.equal((await refresh()).refresh_requests.antigravity.retry_after_seconds, 1);
  const last = (await refresh()).refresh_requests;
  assert.equal(last.antigravity.status, 'started');
  assert.notEqual(last.antigravity.attempt_id, first.antigravity.attempt_id);
  assert.equal(last.codex.status, 'joined');
});

test('preview disables and invalidates only the disconnected provider', async t => {
  t.mock.method(Date, 'now', () => 0);
  const preview = createPreview('codex-only');
  const invoke = (action, payload) => preview.invoke('panel_action', { action, payload });
  const first = await invoke('refresh');
  assert.equal(first.refresh_requests.antigravity.status, 'disabled');
  assert.equal(first.dashboard.providers.antigravity.syncing, false);
  await invoke('antigravity_settings', { enabled: true });
  const both = await invoke('refresh');
  assert.equal(both.refresh_requests.antigravity.status, 'started');
  assert.equal(both.refresh_requests.codex.status, 'joined');
  await invoke('logout');
  const agyOnly = await invoke('refresh');
  assert.equal(agyOnly.refresh_requests.codex.status, 'disabled');
  assert.equal(agyOnly.dashboard.providers.codex.syncing, false);
  assert.equal(agyOnly.refresh_requests.antigravity.attempt_id, both.refresh_requests.antigravity.attempt_id);
  await invoke('antigravity_settings', { enabled: false });
  assert.equal((await invoke('status')).dashboard.providers.antigravity.syncing, false);
  await invoke('login');
  await invoke('antigravity_settings', { enabled: true });
  const resumed = (await invoke('refresh')).refresh_requests;
  for (const name of ['codex', 'antigravity']) {
    assert.equal(resumed[name].status, 'started');
    assert.notEqual(resumed[name].attempt_id, both.refresh_requests[name].attempt_id);
  }
});

test('disconnected providers stop syncing and only verified quota survives', () => {
  const metric = { metric_type: 'weekly', remaining_pct: 42 };
  const offline = (fields, enabled = true) => viewModel({
    healthy: false, provider_prefs: { antigravity: { enabled } },
    dashboard: { state: 'ready', metrics: [metric], providers: {
      codex: { syncing: true },
      antigravity: { availability: 'available', syncing: true, groups: [{ metrics: [metric] }], ...fields },
    } },
  });
  const cached = offline({});
  assert.equal(cached.state, 'stale');
  assert.equal(cached.codexSyncing, false);
  assert.equal(cached.antigravity.state, 'stale');
  assert.equal(cached.antigravitySyncing, false);
  assert.equal(cached.antigravityBadge, '上次记录');
  assert.equal(offline({ groups: [] }).antigravityBadge, '');
  for (const model of [offline({ unverified_preview: true }), offline({ availability: 'logging_in' }), offline({}, false)]) {
    assert.equal(model.antigravity, null);
    assert.equal(model.antigravityLoggingIn, false);
    assert.equal(model.antigravitySyncing, false);
    assert.equal(model.showAntigravity, false);
  }
});

test('dual-source tracker never reports full success when second source is in backoff or cooldown', () => {
  const tracker = globalThis.TokenBIRefresh.createTracker();
  assert.equal(tracker.begin({
    codex: { status: 'started', attempt_id: 'c1', retry_after_seconds: 0 },
    antigravity: { status: 'backoff', attempt_id: null, retry_after_seconds: 300 },
  }), '正在更新额度…');
  const backoffOutcome = tracker.settle({
    providers: { codex: { syncing: false, attempt_id: 'c1', attempt_status: 'success' } },
  });
  assert.equal(backoffOutcome.danger, false);
  assert.ok(backoffOutcome.message.includes('部分成功'));
  assert.ok(backoffOutcome.message.includes('Antigravity 暂时受限'));
  assert.notEqual(backoffOutcome.message, '额度已更新');

  assert.equal(tracker.begin({
    codex: { status: 'started', attempt_id: 'c2', retry_after_seconds: 0 },
    antigravity: { status: 'cooldown', attempt_id: null, retry_after_seconds: 15 },
  }), '正在更新额度…');
  const cooldownOutcome = tracker.settle({
    providers: { codex: { syncing: false, attempt_id: 'c2', attempt_status: 'success' } },
  });
  assert.equal(cooldownOutcome.danger, false);
  assert.ok(cooldownOutcome.message.includes('Codex 已更新'));
  assert.ok(cooldownOutcome.message.includes('Antigravity 使用最近数据'));
});

test('shared formatStoredResets handles unknown expiry dates, stale flag, and zero count consistently', () => {
  const now = Date.parse('2026-12-27T02:00:00Z');
  const unknown = globalThis.TokenBIRefresh.formatStoredResets({
    available_count: 2, expires_at: [null, null], details_stale: true,
    details_updated_at: '2026-12-27T01:55:00Z',
  }, now);
  assert.equal(unknown.count, 2);
  assert.equal(unknown.unknown, 2);
  assert.equal(unknown.stale, true);
  assert.equal(unknown.summaryText, '到期时间暂未同步');

  const mixed = globalThis.TokenBIRefresh.formatStoredResets({
    available_count: 2, expires_at: ['2026-12-27T04:30:00Z', null],
  }, now);
  assert.equal(mixed.summaryText, '2h 30m · 到期时间暂未同步');

  const empty = globalThis.TokenBIRefresh.formatStoredResets({ available_count: 0, expires_at: [] }, now);
  assert.equal(empty.count, 0);
  assert.equal(empty.summaryText, '暂无可用重置');
  assert.equal(globalThis.TokenBIRefresh.formatStoredResets(null, now), null);
});
