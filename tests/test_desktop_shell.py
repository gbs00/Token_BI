"""Exercise the bundled popover with an isolated IPC bridge, never real credentials."""
import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1] / "desktop"


@pytest.fixture
def panel(request):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        param = getattr(request, "param", 1)
        engine = getattr(runtime, param if isinstance(param, str) else "chromium")
        if not Path(engine.executable_path).exists():
            pytest.skip(f"{engine.name} not installed")
        browser = engine.launch(headless=True)
        page = browser.new_page(viewport={"width": 311, "height": 600}, device_scale_factor=param if isinstance(param, int) else 1, reduced_motion="reduce")
        def serve(route):
            urlpath = urlsplit(route.request.url).path
            previews = ROOT.parent / "docs/design-previews"
            if urlpath == "/refresh.js":
                route.fulfill(body=(ROOT.parent / "app/static/js/refresh.js").read_bytes(), content_type="text/javascript")
                return
            if urlpath in {"/comparison.html", "/design-reference.png"}:
                path = previews / ("menubar-comparison.html" if urlpath.endswith("html") else "menubar-choice-1.png")
                route.fulfill(body=path.read_bytes(), content_type="text/html" if urlpath.endswith("html") else "image/png")
                return
            path = (ROOT / urlsplit(route.request.url).path.lstrip("/")).resolve()
            if not path.is_relative_to(ROOT) or not path.is_file():
                route.abort()
                return
            route.fulfill(body=path.read_bytes(), content_type=mimetypes.guess_type(path)[0] or "text/plain")
        page.route("**/*", serve)
        page.add_init_script("""
          window.calls = []; window.visible = true;
          window.payload = {healthy:true, account:{status:'active',masked_email:'demo****@example.com'},
            dashboard:{state:'ready', account:{status:'active',masked_email:'demo****@example.com'},
              metrics:[{metric_type:'weekly',label:'周额度',remaining_pct:99}],summary:{source_type:'oauth'}}};
          window.__TAURI__ = {core:{invoke:async (command,args={}) => {
            window.calls.push([command,args.action,args]);
            if(command==='panel_state') { const open_qr=window.openQR; window.openQR=false;
              return {phase:window.phase || 'ready',message:'启动失败测试',visible:window.visible,open_qr,update:window.updateState}; }
            if(command==='update_action') {
              if (window.updateHandler) return window.updateHandler(args);
              if (args.action === 'check_if_stale') return;
              window.updateState={...window.updateState,phase:{check:'checking',download:'downloading',install:'installing',continue_download:'downloading',continue_install:'installing'}[args.action]};
            }
            if(command==='panel_action' && ['status','status_swr','details'].includes(args.action)) return window.payload;
            if(command==='panel_action' && args.action==='refresh') return {ok:false,message:'网络超时'};
            if(command==='panel_action' && args.action?.startsWith('qr_')) return window.qrPayloads[args.action.slice(3)];
            if(command==='panel_action' && args.action==='logout') window.payload={healthy:true,access_enabled:false};
            return {ok:true};
          }}};
        """)
        page.set_default_timeout(5000)
        yield page
        browser.close()


def test_single_quota_uses_threshold_color_without_fabricating_session(panel):
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#metrics .metric").count() == 1
    assert "tier-high" in panel.locator("#metrics .metric").get_attribute("class")
    assert "tone-normal" in panel.locator("#metrics .metric").get_attribute("class")
    assert panel.locator("#metrics .bar-fill").get_attribute("style") == "width: 99%;"
    assert panel.locator("#metrics .metric-value").text_content() == "99%"


def test_failed_refresh_keeps_quota_and_never_claims_success(panel):
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="refresh"]').click()
    assert "网络超时" in panel.locator("#feedback").inner_text()
    assert "额度已同步" not in panel.locator("#feedback").inner_text()
    assert panel.locator(".metric").count() == 1


@pytest.mark.parametrize("report,expected", [
    ({"results": [{"state": "ready", "ok": False}]}, "同步失败"),
    ({"results": [{"state": "ready", "ok": True, "cached": True}]}, "缓存"),
    ({"refresh_results": {"codex": {"ok": False}}}, "同步失败"),
    ({"results": [{"state": "stale"}, {"provider_id": "antigravity", "ok": True}]}, "Antigravity 已更新"),
    ({"results": [{"state": "ready"}]}, "额度已同步"),
])
def test_legacy_panel_refresh_uses_report_instead_of_ready_snapshot(panel, report, expected):
    panel.add_init_script("""
      const original = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = (cmd,args) => args?.action === 'refresh'
        ? Promise.resolve({ok:true, message:'额度已同步', ...%s}) : original(cmd,args);
    """ % json.dumps(report))
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="refresh"]').click()
    feedback = panel.locator("#feedback").inner_text()
    assert expected in feedback
    if expected != "额度已同步":
        assert "额度已同步" not in feedback
    assert panel.locator(".metric-number").inner_text() == "99"


def test_home_reads_light_status_and_diagnostics_fetches_details_on_demand(panel):
    panel.add_init_script("""
      const invoke = window.__TAURI__.core.invoke;
      window.payload.log_tail = 'diagnostic log fixture';
      window.__TAURI__.core.invoke = async (command, args = {}) => {
        const result = await invoke(command, args);
        if (command === 'panel_action' && ['status','status_swr'].includes(args.action)) {
          const {urls, log_tail, ...light} = result; return light;
        }
        return result;
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric").wait_for()
    assert panel.evaluate("calls.filter(c => c[1] === 'details').length") == 0

    panel.locator('[data-action="settings"]').click()
    panel.locator('[data-action="diagnostics"]').click()
    panel.wait_for_function("document.getElementById('log').textContent === 'diagnostic log fixture'")

    assert panel.evaluate("calls.filter(c => c[1] === 'details').length") == 1
    assert panel.locator("#diag-health").inner_text() == "运行中"


def test_uncached_sync_waits_for_identity_until_explicit_reauth(panel):
    panel.clock.install()
    panel.add_init_script("""
      payload.dashboard = {state:'empty', account:null, metrics:[], providers:{codex:{syncing:true}}};
    """)
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#empty-title").inner_text() == "等待额度数据"
    assert panel.locator("#empty-copy").inner_text() == "等待同步 Codex 额度"
    assert panel.locator("#login").is_hidden()
    assert panel.locator("#codex-auth-btn").is_hidden()
    panel.evaluate("payload.dashboard.state = 'reauth_required'")
    panel.clock.run_for(1100)
    assert panel.locator("#login").is_visible()
    assert panel.locator("#codex-auth-btn").is_visible()
    assert panel.locator('[data-action="retry"]').inner_text() == "查看登录页"


def test_corrupt_account_recovery_shows_login_without_old_metrics(panel):
    panel.add_init_script("""window.payload = {healthy:true,access_enabled:false,account:null,
      dashboard:{state:'empty',metrics:[],message:'账号配置无法读取，已隔离原文件。请在 Mac 端点击登录账号重新连接。'}};""")
    panel.goto("http://tokenbi.test/index.html")
    assert "账号配置无法读取" in panel.locator("#empty-copy").inner_text()
    assert panel.locator("#login").is_visible()
    assert panel.locator(".metric").count() == 0


@pytest.mark.parametrize("panel", [1, 2], indirect=True)
@pytest.mark.parametrize("remaining", [0, 9, 99, 100])
def test_quota_typography_separates_number_unit_and_suffix_without_overflow(panel, remaining):
    panel.add_init_script(f"window.payload.dashboard.metrics[0].remaining_pct={remaining};")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric-number").wait_for()
    assert panel.locator(".metric-number").inner_text() == str(remaining)
    assert panel.locator(".metric-unit").inner_text() == "%"
    assert panel.locator(".bar-fill").get_attribute("style") == f"width: {remaining}%;"
    sizes = panel.evaluate("""() => {
      const row = document.querySelector('.metric');
      const value = row.querySelector('.metric-value');
      const label = row.querySelector('.metric-label');
      const bar = row.querySelector('.bar');
      const r = row.getBoundingClientRect(), v = value.getBoundingClientRect(),
            l = label.getBoundingClientRect(), b = bar.getBoundingClientRect();
      return {
        fits: v.top >= r.top - 1 && v.bottom <= r.bottom + 1 && v.right <= r.right + 1,
        separated: l.right <= b.left + 1 && b.right <= v.left + 1,
        dot: row.querySelector('.bar-fill').classList.contains('is-dot')
      };
    }""")
    assert sizes["fits"] and sizes["separated"]
    assert sizes["dot"] == (0 < remaining <= 10)
    if os.getenv("TOKEN_BI_VISUAL_QA") == "1" and remaining == 100:
        panel.screenshot(path=str(ROOT.parent / "docs/design-previews/menubar-qa" / f"quota-100-dpr{panel.evaluate('devicePixelRatio')}.png"))


def test_logout_requires_confirmation_and_clears_cached_identity(panel):
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="logout"]').click()
    assert panel.locator("#confirm-dialog").is_visible()
    assert panel.evaluate("calls.filter(c=>c[1]==='logout').length") == 0
    panel.locator("#confirm-button").click()
    panel.locator("#login").wait_for(state="visible")
    assert panel.locator(".metric").count() == 0
    assert panel.locator("#account").is_hidden()


def test_hidden_panel_does_not_poll_backend_or_stop_service(panel):
    panel.add_init_script("window.visible=false")
    panel.clock.install()
    panel.goto("http://tokenbi.test/index.html")
    panel.clock.run_for(20000)
    assert panel.evaluate("calls.filter(c=>['status','status_swr'].includes(c[1])).length") == 0
    panel.evaluate("window.visible=true")
    panel.clock.run_for(2000)
    assert panel.evaluate("calls.filter(c=>['status','status_swr'].includes(c[1])).length") == 1
    panel.keyboard.press("Escape")
    assert panel.evaluate("calls.some(c=>c[0]==='panel_hide')")
    assert not panel.evaluate("calls.some(c=>c[0]==='panel_quit' || c[1]==='stop')")


def test_boot_failure_is_inline_and_retry_does_not_open_new_window(panel):
    panel.add_init_script("window.phase='error'")
    panel.goto("http://tokenbi.test/index.html")
    assert "启动失败测试" in panel.locator("#notice").inner_text()
    panel.locator('[data-action="retry"]').click()
    assert panel.evaluate("calls.some(c=>c[1]==='retry_start')")


@pytest.mark.parametrize("state,action", [("source_changed", "login"), ("reauth_required", "login"),
                                        ("stale", "refresh"), ("rate_limited", "refresh")])
def test_login_recovery_is_explicit_and_network_errors_do_not_open_login(panel, state, action):
    panel.add_init_script(f"window.payload.dashboard.state='{state}';")
    panel.goto("http://tokenbi.test/index.html")
    button = panel.locator('[data-action="retry"]')
    assert button.inner_text() == ("查看登录页" if action == "login" else "重试")
    assert not panel.evaluate("calls.some(c=>c[1]==='login')")
    button.click()
    assert panel.evaluate(f"calls.some(c=>c[1]==='{action}')")


def test_cold_tray_qr_request_survives_frontend_initialization(panel):
    panel.add_init_script("window.openQR=true")
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#qr").is_visible()
    assert panel.locator("#home").is_hidden()
    panel.locator('[data-action="back"]').click()
    panel.evaluate("window.dispatchEvent(new Event('focus'))")
    assert panel.locator("#home").is_visible()


@pytest.mark.parametrize("access_enabled,status", [
    (True, "active"), (False, "active"), (True, "pending"), (True, "expired"), (True, "invalid"),
])
def test_backend_outage_preserves_only_connected_account_snapshot(panel, access_enabled, status):
    panel.clock.install()
    panel.add_init_script("window.payload.dashboard.account.account_id='acc_current';window.payload.account.account_id='acc_current'")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric").wait_for()
    panel.evaluate("""([enabled, status]) => { window.payload={healthy:false,running:true,access_enabled:enabled,
        account:{account_id:'acc_current',status},dashboard:null,health_error:'状态接口未响应'}; }""", [access_enabled, status])
    panel.clock.run_for(16000)
    assert "状态接口未响应" in panel.locator("#notice").inner_text()
    assert panel.locator(".metric").count() == (1 if access_enabled and status == "active" else 0)


@pytest.mark.parametrize("running", [True, False])
def test_unhealthy_backend_has_restart_action(panel, running):
    panel.add_init_script(f"window.payload={{running:{str(running).lower()},healthy:false}}")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="retry"]').click()
    assert panel.evaluate("calls.some(c=>c[1]==='retry_start')")
    assert not panel.evaluate("calls.some(c=>c[1]==='refresh')")


@pytest.mark.parametrize("width,height", [(311,600),(308,480),(311,400)])
def test_compact_layout_keeps_footer_and_buttons_inside_viewport(panel,width,height):
    panel.set_viewport_size({"width":width,"height":height})
    panel.goto("http://tokenbi.test/index.html")
    assert panel.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert panel.locator("footer").bounding_box()["y"] < height - 30
    assert panel.locator(".metric-value").bounding_box()["width"] < width / 2


@pytest.mark.parametrize("panel", [1, 2], indirect=True)
@pytest.mark.parametrize("width,height", [(356, 600), (311, 600), (311, 404), (308, 388)])
def test_logical_layout_is_stable_at_both_backing_scales(panel, width, height):
    panel.set_viewport_size({"width": width, "height": height})
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric-value").wait_for()
    result = panel.evaluate("""() => {
      const box = element => element.getBoundingClientRect();
      const title = document.querySelector('.provider-name');
      const label = document.querySelector('.metric-label');
      const value = document.querySelector('.metric-value');
      return {
        panelWidth: box(document.querySelector('.panel')).width,
        titleHeight: box(title).height,
        metricHeight: box(label).height,
        separated: box(label).right <= box(value).left,
        footerFits: [...document.querySelectorAll('footer button')].every(button =>
          box(button).left >= 0 && box(button).right <= innerWidth &&
          box(button).bottom <= innerHeight && button.scrollWidth <= button.clientWidth),
        rootBackground: getComputedStyle(document.documentElement).backgroundColor,
        rootClip: getComputedStyle(document.documentElement).overflow,
        rootRadius: getComputedStyle(document.documentElement).borderTopLeftRadius
      };
    }""")
    assert result["panelWidth"] == width
    assert result["titleHeight"] < 30
    assert result["metricHeight"] < 26
    assert result["separated"] and result["footerFits"]
    assert result["rootBackground"] == "rgba(0, 0, 0, 0)"
    assert result["rootClip"] == "hidden" and result["rootRadius"] == "12px"


@pytest.mark.parametrize("count", [1, 2])
def test_311px_home_keeps_account_and_actions_visible_without_scrolling(panel, count):
    panel.add_init_script("""window.payload.account.masked_email='guob****@gmail.com';
      window.payload.dashboard.account.masked_email='guob****@gmail.com';
      window.payload.dashboard.metrics=[{metric_type:'weekly',label:'周额度',remaining_pct:100}];""")
    if count == 2:
        panel.add_init_script("window.payload.dashboard.metrics.unshift({metric_type:'session',label:'5h 额度',remaining_pct:100});")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric").last.wait_for()
    assert panel.locator(".metric").count() == count
    assert panel.evaluate("document.querySelector('#email').scrollWidth <= document.querySelector('#email').clientWidth")
    assert panel.evaluate("document.querySelector('.scroll-body').scrollHeight <= document.querySelector('.scroll-body').clientHeight + 1")
    assert panel.locator('[data-action="open_local"]').bounding_box()["y"] < 540


@pytest.mark.parametrize("kind", ["lan", "fixed"])
def test_311px_pairing_keeps_square_qr_and_actions_visible(panel, kind):
    import qrcode
    import qrcode.image.svg

    urls = {"lan": "http://192.168.31.167:8787/dashboard", "fixed": "http://gbs00MacBook-Air-M2.local:8787/dashboard"}
    payloads = {name: {"ok": True, "url": url, "svg": qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage).to_string().decode()} for name, url in urls.items()}
    panel.add_init_script(f"window.payload.urls={json.dumps(urls)};window.qrPayloads={json.dumps(payloads)};")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="qr"]').click()
    panel.locator(f'[data-kind="{kind}"]').click()
    panel.locator("#qr-image").wait_for(state="visible")
    assert panel.locator("#qr-url").inner_text() == urls[kind]
    qr = panel.locator("#qr-image").bounding_box()
    assert qr["width"] == qr["height"] == 200
    assert panel.evaluate("document.querySelector('.scroll-body').scrollHeight <= document.querySelector('.scroll-body').clientHeight + 1")
    assert panel.locator('[data-action="open_selected"]').bounding_box()["y"] < 540
    if os.getenv("TOKEN_BI_VISUAL_QA") == "1":
        panel.screenshot(path=str(ROOT.parent / "docs/design-previews/menubar-qa" / f"compact-qr-{kind}.png"))


def test_visual_evidence_matches_selected_two_window_layout(panel):
    panel.add_init_script("""
      window.payload.dashboard.metrics = [
        {metric_type:'session',label:'5h 额度',remaining_pct:82,reset_at:new Date(Date.now()+13139000).toISOString()},
        {metric_type:'weekly',label:'周额度',remaining_pct:44,reset_at:new Date(Date.now()+291659000).toISOString()}];
      window.payload.dashboard.summary.last_success_at = new Date().toISOString();
    """)
    panel.set_viewport_size({"width":800,"height":796})
    panel.goto("http://tokenbi.test/comparison.html")
    frame = panel.frame_locator("iframe")
    frame.locator(".metric").nth(1).wait_for(state="visible")
    assert frame.locator(".metric-value").all_text_contents() == ["82%", "44%"]
    assert frame.locator(".metric").nth(0).bounding_box()["height"] == frame.locator(".metric").nth(1).bounding_box()["height"]
    if os.getenv("TOKEN_BI_VISUAL_QA") != "1":
        return
    outputs = ROOT.parent / "docs/design-previews/menubar-qa"
    outputs.mkdir(exist_ok=True)
    panel.screenshot(path=str(outputs / "comparison-normal.png"))
    panel.set_viewport_size({"width":311,"height":600})
    panel.goto("http://tokenbi.test/index.html")
    panel.locator(".metric").nth(1).wait_for(state="visible")
    panel.screenshot(path=str(outputs / "normal.png"))
    panel.set_viewport_size({"width":308,"height":480})
    panel.screenshot(path=str(outputs / "compact.png"))


def test_cold_panel_marks_unverified_history_then_verified_stale_and_keeps_expired_value(panel):
    panel.clock.install()
    panel.add_init_script("""
      window.payload.dashboard.providers = {antigravity: {
        enabled: true, availability: 'detecting', unverified_preview: true, syncing: true, state: 'stale',
        account_label: 'past****@example.test', summary: {last_success_at: new Date().toISOString()},
        groups: [{group_id:'gemini', metrics:[{
          metric_type:'session', label:'Gemini · 5h', remaining_pct:12, reset_at:new Date(Date.now()+500).toISOString()
        }]}]
      }};
    """)
    panel.goto("http://tokenbi.test/index.html")
    badge = panel.locator("#agy-badge")
    assert badge.inner_text() == "历史记录 · 正在确认账号"
    assert panel.locator("#agy-tag").inner_text() == "CLI"
    assert "past****" not in panel.locator("#antigravity-section").inner_html()
    assert panel.locator("#agy-metrics .metric-value").text_content() == "12%"
    assert panel.evaluate("document.getElementById('agy-badge').getBoundingClientRect().right <= innerWidth")
    panel.evaluate("Object.assign(payload.dashboard.providers.antigravity, {availability:'probe_failed', syncing:false})")
    panel.clock.run_for(1100)
    assert badge.inner_text() == "历史记录 · 暂未确认账号"
    assert panel.locator("#agy-notice").is_visible()
    assert panel.locator("#agy-metrics .metric-reset").inner_text() == "等待更新"
    assert panel.locator("#agy-metrics .metric-value").text_content() == "12%"
    assert "past****" not in panel.locator("#antigravity-section").inner_html()
    panel.evaluate("""Object.assign(payload.dashboard.providers.antigravity,
        {availability:'available', unverified_preview:false, syncing:true})""")
    panel.clock.run_for(15100)
    assert badge.inner_text() == "上次数据 · 更新中…"
    assert panel.locator("#agy-tag").text_content() == "past****@example.test"
    panel.evaluate("Object.assign(payload.dashboard.providers.antigravity, {syncing:false, message:'离线，显示上次数据。'})")
    panel.clock.run_for(1100)
    assert badge.inner_text() == "上次记录"
    assert "离线" in panel.locator("#agy-notice").inner_text()
    panel.evaluate("Object.assign(payload.dashboard.providers.antigravity, {enabled:false, availability:'disabled'})")
    panel.clock.run_for(15100)
    assert panel.locator("#antigravity-section").is_hidden()
    assert "past****" not in panel.locator("#antigravity-section").inner_html()
    assert panel.locator("#agy-metrics .metric").count() == 0


def test_dual_provider_antigravity_renders_four_rows_and_survives_codex_logout(panel):
    panel.set_viewport_size({"width": 356, "height": 600})
    panel.add_init_script("""
      const agy = {
        provider_id: 'antigravity', label: 'Antigravity', enabled: true, availability: 'available',
        state: 'ready', syncing: false, account_label: 'demo****@example.com', cli_version: '1.5.30',
        refresh_mode: '10m', summary: { source_type: 'cli', last_success_at: new Date().toISOString() },
        groups: [
          { group_id: 'gemini', label: 'Gemini', metrics: [
            { key: 'antigravity:gemini:session', metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 97, reset_at: new Date(Date.now()+7200000).toISOString() },
            { key: 'antigravity:gemini:weekly', metric_type: 'weekly', label: 'Gemini · 7d', remaining_pct: 2, reset_at: new Date(Date.now()+32880000).toISOString() }
          ]},
          { group_id: 'claude_gpt', label: 'Claude/GPT', metrics: [
            { key: 'antigravity:claude_gpt:session', metric_type: 'session', label: 'Claude/GPT · 5h', remaining_pct: 100, reset_at: null },
            { key: 'antigravity:claude_gpt:weekly', metric_type: 'weekly', label: 'Claude/GPT · 7d', remaining_pct: 100, reset_at: null }
          ]}
        ]
      };
      window.payload.provider_prefs = { antigravity: { enabled: true, refresh_mode: '10m' } };
      window.payload.dashboard.providers = { antigravity: agy };
      const origInvoke = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (command, args = {}) => {
        if (command === 'panel_action' && args.action === 'logout') {
          window.payload = {
            healthy: true, access_enabled: false, account: null,
            provider_prefs: window.payload.provider_prefs,
            dashboard: { account: null, state: 'empty', metrics: [], providers: { antigravity: agy } }
          };
          return { ok: true };
        }
        return origInvoke(command, args);
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#agy-metrics .metric").nth(3).wait_for(state="visible")
    assert panel.locator("#agy-metrics .metric").count() == 4
    assert panel.locator("#agy-metrics .metric.tone-critical .bar-fill.is-dot").count() == 1
    assert panel.locator('#antigravity-section img[src="./assets/provider-antigravity.png"]').evaluate("img => img.complete && img.naturalWidth > 0")
    assert panel.evaluate("document.documentElement.scrollWidth <= innerWidth")

    panel.locator('[data-action="logout"]').click()
    panel.locator("#confirm-button").click()
    panel.locator("#login").wait_for(state="visible")
    assert panel.locator("#metrics .metric").count() == 0
    assert panel.locator("#antigravity-section").is_visible()
    assert panel.locator("#agy-metrics .metric").count() == 4


def test_antigravity_settings_controls_send_expected_actions_and_hide_when_uninstalled(panel):
    panel.set_viewport_size({"width": 356, "height": 600})
    panel.add_init_script("""
      window.actionPayloads = [];
      window.payload.provider_prefs = { antigravity: { enabled: true, refresh_mode: '10m' } };
      window.payload.dashboard.providers = {
        antigravity: {
          provider_id: 'antigravity', label: 'Antigravity', enabled: true,
          availability: 'not_installed', state: 'empty', groups: []
        }
      };
      const origInvoke = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (command, args = {}) => {
        if (command === 'panel_action' && args.action.startsWith('antigravity_')) {
          window.actionPayloads.push(args);
          return { ok: true };
        }
        return origInvoke(command, args);
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#antigravity-section").is_hidden()
    panel.locator("#settings-button").click()
    assert panel.locator("#agy-install-hint").is_visible()
    panel.locator("#agy-refresh-mode").select_option("5m")
    panel.wait_for_function("window.actionPayloads.some(a => a.action === 'antigravity_settings' && a.payload?.refresh_mode === '5m')")
    panel.locator("#settings-agy-redetect").click()
    panel.wait_for_function("window.actionPayloads.some(a => a.action === 'antigravity_redetect')")


def test_panel_supports_light_and_dark_themes(panel):
    panel.set_viewport_size({"width": 356, "height": 600})
    panel.goto("http://tokenbi.test/index.html?theme=light")
    light_bg = panel.evaluate("getComputedStyle(document.querySelector('.panel')).backgroundColor")
    panel.goto("http://tokenbi.test/index.html?theme=dark")
    dark_bg = panel.evaluate("getComputedStyle(document.querySelector('.panel')).backgroundColor")
    assert light_bg == "rgb(248, 248, 250)"
    assert dark_bg == "rgb(30, 31, 35)"


def test_backend_outage_preserves_antigravity_even_when_codex_is_logged_out(panel):
    panel.clock.install()
    panel.set_viewport_size({"width": 356, "height": 600})
    panel.add_init_script("""
      const agy = {
        provider_id: 'antigravity', label: 'Antigravity', enabled: true, availability: 'available',
        state: 'ready', syncing: false, account_label: 'demo****@example.com', cli_version: '1.5.30',
        refresh_mode: '10m', summary: { source_type: 'cli', last_success_at: new Date().toISOString() },
        groups: [
          { group_id: 'gemini', label: 'Gemini', metrics: [
            { key: 'antigravity:gemini:session', metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 91, reset_at: null }
          ]}
        ]
      };
      window.payload = {
        healthy: true, access_enabled: false, account: null,
        provider_prefs: { antigravity: { enabled: true, refresh_mode: '10m' } },
        dashboard: { account: null, state: 'empty', metrics: [], providers: { antigravity: agy } }
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#agy-metrics .metric").wait_for(state="visible")
    panel.evaluate("""() => {
      window.payload = {
        healthy: false, running: true, access_enabled: false, account: null,
        provider_prefs: { antigravity: { enabled: true, refresh_mode: '10m' } },
        dashboard: null, health_error: '后端暂未响应'
      };
    }""")
    panel.clock.run_for(16000)
    assert "后端暂未响应" in panel.locator("#notice").inner_text()
    assert panel.locator("#antigravity-section").is_visible()
    assert panel.locator("#agy-metrics .metric").count() == 1
    assert panel.locator("#agy-badge").inner_text() == "上次记录"
    assert "上次成功数据" in panel.locator("#agy-notice").inner_text()


def test_disabled_antigravity_disables_redetect_button(panel):
    panel.set_viewport_size({"width": 356, "height": 600})
    panel.add_init_script("""
      window.payload.provider_prefs = { antigravity: { enabled: false, refresh_mode: '10m' } };
      window.payload.dashboard.providers = {
        antigravity: {
          provider_id: 'antigravity', label: 'Antigravity', enabled: false,
          availability: 'disabled', state: 'empty', groups: []
        }
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    assert panel.locator("#settings-agy-redetect").is_disabled()


def test_open_signals_coalesce_and_queue_swr_behind_read(panel):
    panel.clock.install()
    panel.add_init_script("""
      window.__TAURI__.event = {listen: function(name, cb) { if (name === 'panel-shown') window.shown = cb; }};
      const invoke = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd,args) => {
        const response = await invoke(cmd,args);
        if (args?.action === 'status') await new Promise(resolve => window.release = resolve);
        return response;
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.clock.run_for(16000)
    assert panel.evaluate("typeof release === 'function'"), panel.evaluate("calls")
    panel.evaluate("""() => {
      shown(); window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange'));
    }""")
    assert panel.evaluate("calls.filter(c => c[1] === 'status_swr').length") == 1
    panel.evaluate("release()")
    assert panel.evaluate("calls.filter(c => c[1] === 'status_swr').length") == 2
    assert panel.evaluate("calls.filter(c => c[1] === 'status').length") == 1


def test_async_refresh_ignores_cached_ready_and_does_not_lock_panel(panel):
    panel.clock.install()
    panel.add_init_script("""
      const invoke = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd, args) => {
        if (args?.action !== 'refresh') return invoke(cmd, args);
        payload.dashboard.providers = { codex: { syncing:true, attempt_id:'c', attempt_status:'running', state:'ready' } };
        return { ok:true, async_mode:true, dashboard:payload.dashboard,
          refresh_requests: { codex:{status:'started',attempt_id:'c'}, antigravity:{status:'disabled'} } };
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="refresh"]').click()
    assert panel.locator('#feedback').inner_text() == "正在更新额度…"
    assert panel.locator('#codex-badge').is_visible()
    assert panel.locator('#codex-auth-btn').is_enabled()
    panel.evaluate("Object.assign(payload.dashboard.providers.codex, {syncing:false, attempt_status:'failed'})")
    panel.clock.run_for(1100)
    assert "失败" in panel.locator('#feedback').inner_text()
    assert panel.locator('#codex-badge').is_hidden()
    assert panel.locator('.metric-number').inner_text() == "99"


@pytest.mark.parametrize("source", ["codex", "antigravity", "login"])
def test_fast_poll_without_cards_slows_then_returns_to_idle(panel, source):
    panel.clock.install()
    provider = ({"antigravity": {"availability": "logging_in"}} if source == "login"
                else {source: {"syncing": True, "groups": []}})
    panel.add_init_script(f"window.payload.dashboard={{state:'empty',metrics:[],providers:{json.dumps(provider)}}}")
    panel.goto("http://tokenbi.test/index.html")
    panel.clock.run_for(15100)
    assert panel.evaluate("calls.filter(c => c[1] === 'status_swr').length") == 1
    assert panel.evaluate("calls.filter(c => c[1] === 'status').length") == 15
    panel.evaluate("payload.dashboard.providers={}")
    panel.clock.run_for(1800)
    assert panel.evaluate("calls.filter(c => c[1] === 'status').length") == 15
    panel.clock.run_for(1000)
    assert panel.evaluate("calls.filter(c => c[1] === 'status').length") == 16
    panel.clock.run_for(14000)
    assert panel.evaluate("calls.filter(c => c[1] === 'status').length") == 16


def open_syncing_panel(panel, preview=False):
    panel.clock.install()
    panel.add_init_script("""
      payload.provider_prefs = {antigravity:{enabled:true, refresh_mode:'10m'}};
      payload.dashboard.providers = {codex:{syncing:true}, antigravity:{
        enabled:true, availability:'available', state:'ready', syncing:true,
        account_label:'old****@example.test', summary:{last_success_at:'bad-date'},
        groups:[{metrics:[{metric_type:'session', label:'Gemini', remaining_pct:63}]}]
      }};
      if (%s) Object.assign(payload.dashboard.providers.antigravity,
        {availability:'detecting', unverified_preview:true});
    """ % json.dumps(preview))
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#agy-metrics .metric-value").text_content() == "63%"


def assert_agy_cleared(panel):
    assert panel.locator("#antigravity-section").is_hidden()
    assert not panel.locator("#agy-metrics .metric").count()
    assert panel.locator("#agy-tag").text_content() == ""
    assert panel.locator("#agy-tag").get_attribute("title") == ""
    assert not panel.locator("#agy-badge.syncing").count()
    assert panel.locator("#agy-badge").text_content() == ""


@pytest.mark.parametrize("failure", ["unhealthy", "throw"])
def test_disable_before_old_status_and_disconnect(panel, failure):
    open_syncing_panel(panel)
    panel.evaluate("""failure => {
      const invoke = __TAURI__.core.invoke;
      __TAURI__.core.invoke = async (cmd,args) => {
        if (args?.action === 'antigravity_settings') return {
          ok:true, provider_prefs:{antigravity:{enabled:false, refresh_mode:'manual'}},
          provider:{enabled:false, availability:'disabled'}
        };
        if (args?.action === 'status') {
          if (!window.release) return new Promise(resolve => window.release = () => resolve(payload));
          window.failedRead = true;
          if (failure === 'throw') throw new Error('offline');
          return {healthy:false, provider_prefs:payload.provider_prefs, dashboard:null};
        }
        return invoke(cmd,args);
      };
    }""", failure)
    panel.clock.run_for(1100)
    assert panel.evaluate("typeof release === 'function'")
    panel.evaluate("document.getElementById('agy-enabled-toggle').click()")
    assert_agy_cleared(panel)
    assert panel.locator("#agy-refresh-mode").input_value() == "manual"
    assert not panel.locator("#agy-enabled-toggle").is_checked()
    panel.evaluate("release()")
    panel.wait_for_function("window.failedRead")
    assert_agy_cleared(panel)
    assert not panel.locator("#agy-enabled-toggle").is_checked()


def test_settings_apply_verified_provider_before_next_read(panel):
    open_syncing_panel(panel, preview=True)
    panel.evaluate("""() => {
      const invoke = __TAURI__.core.invoke;
      __TAURI__.core.invoke = async (cmd,args) => {
        if (args?.action === 'antigravity_settings') return {
          ok:true, provider_prefs:{antigravity:{enabled:true, refresh_mode:'5m'}},
          provider:{enabled:true, availability:'available', account_label:'new****@example.test',
            groups:[{metrics:[{metric_type:'session', remaining_pct:35}]}]}
        };
        if (args?.action === 'status') return new Promise(() => {});
        return invoke(cmd,args);
      };
      const mode = document.getElementById('agy-refresh-mode');
      mode.value = '5m';
      mode.dispatchEvent(new Event('change'));
    }""")
    assert panel.locator("#agy-tag").text_content() == "new****@example.test"
    assert panel.locator("#agy-metrics .metric-value").text_content() == "35%"


@pytest.mark.parametrize("phase", ["starting", "error", "ready"])
def test_invalid_preview_date_and_disconnect(panel, phase):
    open_syncing_panel(panel, preview=True)
    assert "等待首次同步" in panel.locator("#agy-source").text_content()
    panel.evaluate("""phase => {
      window.phase = phase;
      if (phase === 'ready') window.payload = {healthy:false};
    }""", phase)
    panel.clock.run_for(2100)
    assert_agy_cleared(panel)


@pytest.mark.parametrize("phase", ["starting", "error"])
def test_restart_stops_sync_until_fresh_read(panel, phase):
    open_syncing_panel(panel)
    assert panel.locator("#agy-badge").inner_text() == "更新中…"
    panel.evaluate("""() => {
      const invoke = __TAURI__.core.invoke;
      __TAURI__.core.invoke = (cmd,args) => {
        if (args?.action === 'status') return new Promise(resolve => window.oldRead = () => resolve(payload));
        if (args?.action === 'status_swr') return new Promise(resolve => window.resumeRead = () => resolve(payload));
        return invoke(cmd,args);
      };
    }""")
    panel.clock.run_for(1100)
    assert panel.evaluate("typeof oldRead === 'function'")
    panel.evaluate("phase => window.phase = phase", phase)
    panel.clock.run_for(2100)
    assert panel.locator("#agy-badge").inner_text() == "上次记录"
    assert not panel.locator("#agy-badge.syncing,#codex-badge.syncing").count()
    assert panel.locator("#agy-metrics .metric-value").text_content() == "63%"
    panel.evaluate("window.phase = 'ready'")
    panel.clock.run_for(2100)
    panel.evaluate("oldRead()")
    assert panel.locator("#agy-badge").inner_text() == "上次记录"
    panel.evaluate("resumeRead()")
    assert panel.locator("#agy-badge").inner_text() == "更新中…"


@pytest.mark.parametrize("availability", ["not_logged_in", "probe_failed"])
def test_redetect_revocation_survives_immediate_disconnect(panel, availability):
    open_syncing_panel(panel)
    panel.evaluate("""availability => {
      const invoke = __TAURI__.core.invoke;
      __TAURI__.core.invoke = async (cmd, args) => {
        if (args?.action === 'antigravity_redetect') {
          window.payload = {
            healthy: false, dashboard: null,
            provider_prefs: { antigravity: { enabled: true, refresh_mode: '10m' } },
          };
          return {
            ok: false, detected: false, synced: false, message: '请重新登录',
            provider: {
              enabled: true, availability, state: 'reauth_required',
              account_label: null, groups: [],
            },
          };
        }
        if (args?.action === 'status') {
          window.failedRead = true;
          return payload;
        }
        return invoke(cmd, args);
      };
    }""", availability)
    panel.locator("#settings-button").click()
    panel.locator("#settings-agy-redetect").click()
    panel.wait_for_function("window.failedRead")
    assert_agy_cleared(panel)


@pytest.mark.parametrize("recovery", ["timer", "backend-state", "update-state", "panel-shown", "rapid-show", "missing-visible"])
def test_visible_native_panel_recovers_from_one_failed_ipc(panel, recovery):
    panel.clock.install()
    panel.add_init_script("""
      window.listeners = {};
      window.__TAURI__.event = { listen: (name, cb) => { window.listeners[name] = cb; } };
      const orig = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd, args) => {
        const result = await orig(cmd, args);
        if (cmd !== 'panel_state') return result;
        if (window.failOnce) {
          window.failOnce = false;
          throw new Error('temporary IPC failure');
        }
        if (window.omitVisibility) delete result.visible;
        return { ...result, native_events: true };
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#metrics .metric-number").inner_text() == "99"
    if recovery in ("panel-shown", "rapid-show"):
        panel.evaluate("window.visible = false; listeners['backend-state']()")
        panel.wait_for_function("calls.filter(c => c[0] === 'panel_state').length === 2")
    if recovery == "rapid-show":
        panel.evaluate("""Object.defineProperty(document, 'hidden', {get: () => !window.webVisible});
                          document.dispatchEvent(new Event('visibilitychange'));""")
    if recovery == "missing-visible":
        panel.evaluate("window.omitVisibility = true")
    panel.evaluate("""event => {
        window.payload.dashboard.metrics[0].remaining_pct = 63;
        window.failOnce = true;
        window.visible = true;
        listeners[event]();
    }""", "panel-shown" if recovery in ("panel-shown", "rapid-show") else "backend-state")
    panel.locator("#notice-text").filter(has_text="temporary IPC failure").wait_for()
    if recovery == "rapid-show":
        panel.evaluate("window.webVisible = true; document.dispatchEvent(new Event('visibilitychange'))")
    before = panel.evaluate("calls.length")
    if recovery not in ("backend-state", "update-state"):
        panel.clock.run_for(1000)
        assert panel.evaluate("calls.length") == before
        panel.clock.run_for(1100)
    else:
        panel.evaluate("event => listeners[event]()", recovery)
    assert panel.evaluate("calls.length") > before
    assert panel.locator("#notice").is_hidden()
    assert panel.locator("#metrics .metric-number").inner_text() == "63"
    panel.evaluate("window.payload.dashboard.metrics[0].remaining_pct = 44")
    panel.clock.run_for(15100)
    assert panel.locator("#metrics .metric-number").inner_text() == "44"


def test_native_panel_hidden_suspends_polling_until_shown_even_with_inflight_read(panel):
    panel.clock.install()
    panel.add_init_script("""
      window.listeners = {};
      window.__TAURI__.event = { listen: (name, cb) => { window.listeners[name] = cb; } };
      const orig = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd, args = {}) => {
        if (cmd === 'panel_state') {
          const res = await orig(cmd, args);
          return { ...res, native_events: true };
        }
        if (cmd === 'panel_action' && args.action === 'status_swr' && !window.slowDone) {
          return new Promise(resolve => { window.finishSlow = () => { window.slowDone = true; resolve(window.payload); }; });
        }
        return orig(cmd, args);
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.evaluate("window.listeners['panel-hidden']()")
    panel.evaluate("window.finishSlow && window.finishSlow()")
    before = panel.evaluate("calls.length")
    panel.clock.run_for(60000)
    assert panel.evaluate("calls.length") == before
    panel.evaluate("window.listeners['panel-shown']()")
    assert panel.evaluate("calls.length") > before


def test_antigravity_settings_failure_rolls_back_and_does_not_block_codex(panel):
    panel.add_init_script("""
      window.payload.provider_prefs = { antigravity: { enabled: true, refresh_mode: '10m' } };
      window.payload.dashboard.providers = {
        antigravity: {
          provider_id: 'antigravity', label: 'Antigravity', enabled: true, availability: 'available',
          state: 'ready', groups: [{ metrics: [{ metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 90 }] }]
        }
      };
      const orig = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd, args = {}) => {
        if (args.action === 'antigravity_redetect') return new Promise(resolve => { window.finishRedetect = () => resolve({ ok: true }); });
        if (args.action === 'antigravity_settings') return { ok: false, message: '保存失败测试' };
        return orig(cmd, args);
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    # Failing settings save rolls toggle back to checked.
    panel.locator("#agy-enabled-toggle").evaluate("el => { el.checked = false; el.dispatchEvent(new Event('change')); }")
    assert "保存失败测试" in panel.locator("#feedback").inner_text()
    assert panel.locator("#agy-enabled-toggle").is_checked()
    # Slow Antigravity redetect does not disable Codex refresh or back navigation.
    panel.locator("#settings-agy-redetect").click()
    assert panel.locator("#settings-agy-redetect").is_disabled()
    assert panel.locator('[data-action="refresh"]').is_enabled()
    panel.evaluate("window.finishRedetect()")


def test_keyboard_shortcuts_and_sanitized_copy_diagnostics(panel):
    panel.add_init_script("""
      window.copiedText = null;
      window.payload.log_tail = 'SECRET_RAW_LOG /Users/private/path token=abcdef';
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async text => { window.copiedText = text; } },
        configurable: true,
      });
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.keyboard.press("Meta+,")
    assert panel.locator("#settings").is_visible()
    panel.locator('[data-action="diagnostics"]').click()
    assert panel.locator("#diagnostics").is_visible()
    panel.locator("#copy-diagnostics").click()
    copied = panel.evaluate("window.copiedText")
    assert copied and "本地服务" in copied
    assert "SECRET_RAW_LOG" not in copied
    assert "/Users/private" not in copied
    assert "demo****@example.com" not in copied
    # Esc from diagnostics returns to settings, then Esc returns to home.
    panel.keyboard.press("Escape")
    assert panel.locator("#settings").is_visible()
    panel.keyboard.press("Escape")
    assert panel.locator("#home").is_visible()


@pytest.mark.parametrize("mode", ["logout", "disable"])
def test_read_started_during_inflight_logout_or_disable_cannot_resurrect_quota(panel, mode):
    panel.clock.install()
    panel.add_init_script("""
      const mode = %s;
      const orig = window.__TAURI__.core.invoke;
      window.payload.provider_prefs = { antigravity: { enabled: true, refresh_mode: '10m' } };
      window.payload.dashboard.providers = {
        antigravity: {
          provider_id: 'antigravity', label: 'Antigravity', enabled: true, availability: 'available',
          state: 'ready', groups: [{ metrics: [{ metric_type: 'session', label: 'Gemini · 5h', remaining_pct: 91 }] }]
        }
      };
      const staleSnapshot = JSON.parse(JSON.stringify(window.payload));
      window.__TAURI__.core.invoke = async (cmd, args = {}) => {
        if (mode === 'logout' && args.action === 'logout') {
          return new Promise(resolve => {
            window.finishMutation = () => {
              window.holdPostCommit = true;
              window.payload = {
                ...window.payload, access_enabled: false, account: null,
                dashboard: { ...window.payload.dashboard, account: null, state: 'empty', metrics: [] }
              };
              resolve({ ok: true });
            };
          });
        }
        if (mode === 'disable' && args.action === 'antigravity_settings') {
          return new Promise(resolve => {
            window.finishMutation = () => {
              window.holdPostCommit = true;
              window.payload = {
                ...window.payload,
                provider_prefs: { antigravity: { enabled: false, refresh_mode: '10m' } },
                dashboard: { ...window.payload.dashboard, providers: { antigravity: { enabled: false, availability: 'disabled', state: 'empty', groups: [] } } }
              };
              resolve({
                ok: true,
                provider_prefs: { antigravity: { enabled: false, refresh_mode: '10m' } },
                provider: { enabled: false, availability: 'disabled' }
              });
            };
          });
        }
        if (args.action === 'status') {
          if (window.captureStaleRead) {
            window.captureStaleRead = false;
            return new Promise(resolve => { window.resolveStaleRead = () => resolve(staleSnapshot); });
          }
          if (window.holdPostCommit) {
            return new Promise(() => {});
          }
        }
        return orig(cmd, args);
      };
    """ % json.dumps(mode))
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#metrics .metric").count() == 1
    assert panel.locator("#agy-metrics .metric").count() == 1
    # 1. Start logout or Antigravity disable (in-flight).
    if mode == "logout":
        panel.locator('[data-action="logout"]').click()
        panel.locator("#confirm-button").click()
    else:
        panel.locator("#settings-button").click()
        panel.locator("#agy-enabled-toggle").evaluate("el => { el.checked = false; el.dispatchEvent(new Event('change')); }")
    # 2. While mutation is in-flight, a status read starts and captures the pre-commit generation.
    panel.evaluate("window.captureStaleRead = true;")
    panel.clock.run_for(15100)
    assert panel.evaluate("typeof window.resolveStaleRead === 'function'")
    # 3. Mutation commits while any follow-up status read is held open (cannot mask resurrection).
    panel.evaluate("window.finishMutation()")
    if mode == "logout":
        panel.locator("#login").wait_for(state="visible")
        assert panel.locator("#metrics .metric").count() == 0
    else:
        panel.locator("#subhead [data-action='back']").click()
        assert panel.locator("#antigravity-section").is_hidden()
    # 4. Stale read resolves AFTER commit: revoked quota MUST NOT resurrect!
    panel.evaluate("window.resolveStaleRead()")
    if mode == "logout":
        assert panel.locator("#metrics .metric").count() == 0
    else:
        assert panel.locator("#antigravity-section").is_hidden()
        assert panel.locator("#agy-metrics .metric").count() == 0


def test_rapid_hide_show_does_not_let_stale_invisible_panel_state_pause_polling(panel):
    panel.clock.install()
    panel.add_init_script("""
      window.listeners = {};
      window.__TAURI__.event = { listen: (name, cb) => { window.listeners[name] = cb; } };
      const orig = window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke = async (cmd, args = {}) => {
        if (cmd === 'panel_state') {
          if (window.holdStaleHidden) {
            window.holdStaleHidden = false;
            return new Promise(resolve => {
              window.resolveStaleHidden = () => resolve({ phase: 'ready', visible: false, native_events: true });
            });
          }
          const res = await orig(cmd, args);
          return { ...res, native_events: true };
        }
        return orig(cmd, args);
      };
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.evaluate("window.holdStaleHidden = true; window.listeners['backend-state']();")
    assert panel.evaluate("typeof window.resolveStaleHidden === 'function'")
    # Rapid hide -> show occurs while stale panel_state(visible=false) is still in-flight.
    panel.evaluate("window.listeners['panel-hidden'](); window.listeners['panel-shown']();")
    panel.evaluate("window.resolveStaleHidden();")
    before = panel.evaluate("calls.filter(c => c[0] === 'panel_state').length")
    panel.clock.run_for(2100)
    assert panel.evaluate("calls.filter(c => c[0] === 'panel_state').length") > before
