import test from 'node:test';
import assert from 'node:assert/strict';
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
  assert.equal(resetRemaining('2026-09-11T03:00:00Z',now), '即将重置');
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

test('every update phase maps to an explicit action and busy guard', () => {
  for (const [phase, action, disabled] of [
    ['idle','check',false], ['checking','check',true], ['latest','check',false],
    ['available','download',false], ['downloading','download',true],
    ['ready','install',false], ['installing','install',true],
    ['check_error','check',false], ['download_error','download',false], ['install_error','download',false],
  ]) {
    const model = updateModel({phase});
    assert.equal(model.action, action, phase);
    assert.equal(model.disabled, disabled, phase);
    assert.ok(model.label && model.title);
  }
});
test('pending update survives failed checks and indeterminate downloads', () => {
  const model = updateModel({phase:'check_error',available:true,error:'网络暂不可用'});
  assert.equal(model.pending, true);
  assert.equal(model.action, 'download');
  assert.equal(model.description, '网络暂不可用');
  assert.equal(updateModel({received:100}).percent, null);
  assert.equal(updateModel({received:25,total:100}).percent, 25);
  assert.equal(updateModel({received:200,total:100}).percent, 100);
  assert.equal(updateModel().pending, false);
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
    assert.equal(model.antigravitySyncing, true);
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
  assert.equal(availabilityLabel('probe_failed'), '检测超时，请重试');
});
