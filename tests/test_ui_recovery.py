from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient


def _dashboard_page(app, engine):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser_type = getattr(runtime, engine)
        if not Path(browser_type.executable_path).exists():
            pytest.skip(f"本地 {engine} 未安装，需单独执行浏览器回归")
        browser = browser_type.launch(headless=True)
        page = browser.new_page(viewport={"width": 568, "height": 320})
        client = TestClient(app, base_url="http://tokenbi.test")
        page.set_default_timeout(5000)

        def serve(route):
            if urlsplit(route.request.url).hostname != "tokenbi.test":
                route.abort()
                return
            url = urlsplit(route.request.url)
            response = client.get(url.path + ("?" + url.query if url.query else ""))
            route.fulfill(body=response.content, status=response.status_code,
                          content_type=response.headers.get("content-type", "text/plain"))
        page.route("**/*", serve)
        page.clock.install()
        try:
            yield page
        finally:
            browser.close()
            client.close()


@pytest.fixture
def page(app):
    yield from _dashboard_page(app, "chromium")


@pytest.fixture(params=["chromium", "webkit"])
def denial_page(app, request):
    yield from _dashboard_page(app, request.param)


def dashboard_payload(state="ready"):
    return {
        "account": {"account_id": "acc_test", "status": "active", "masked_email": "user****@example.com"},
        "state": state, "message": None if state == "ready" else "额度接口暂时不可用",
        "summary": {"source_type": "oauth", "last_success_at": "2026-09-05T03:00:00Z"},
        "metrics": [{"metric_type": "weekly", "remaining_pct": 82}],
    }


@pytest.mark.parametrize("abort_available", [True, False])
def test_hanging_dashboard_request_times_out_and_recovers(page, abort_available):
    page.add_init_script("""
        window.calls = 0;
        %s
        window.fetch = () => {
            window.calls++;
            if (window.calls === 1) return new Promise(() => {});
            return Promise.resolve(new Response(JSON.stringify(%s)));
        };
    """ % ("" if abort_available else "window.AbortController = undefined;", json.dumps(dashboard_payload())))
    page.goto("http://tokenbi.test/dashboard")
    page.clock.run_for(9000)
    assert "连接中断" in page.locator("[data-message-banner]").inner_text()
    page.clock.run_for(16000)
    assert page.evaluate("window.calls") >= 2
    assert page.locator("[data-metric-percent]").inner_text() == "82%"


@pytest.mark.parametrize("state", ["stale", "reauth_required", "rate_limited", "source_changed", "error", "empty"])
def test_failed_sync_http_200_never_shows_success_toast(page, state):
    page.add_init_script("window.fetch = () => Promise.resolve(new Response(JSON.stringify(%s)));"
                         % json.dumps(dashboard_payload(state)))
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-refresh-link]").click()
    # The interim progress toast is also visible. Check the result after the POST settles.
    page.locator('[data-refresh-link][aria-busy="false"]').wait_for()
    page.wait_for_function("document.querySelector('[data-toast]').classList.contains('show')")
    assert "额度已同步" not in page.locator("[data-toast]").inner_text()
    assert "danger" in page.locator("[data-toast]").get_attribute("class")
    assert page.locator("[data-refresh-link]").is_enabled()


@pytest.mark.parametrize("report,expected,danger", [
    ({"refresh_results": {"codex": {"ok": False, "state": "ready"}}}, "同步失败", True),
    ({"refresh_results": {"antigravity": {"ok": True, "cached": True}}}, "缓存", False),
    ({"results": [{"state": "ready", "ok": False}]}, "同步失败", True),
    ({"ok": False}, "更新失败", True),
    ({"refresh_results": {"codex": {"ok": False}, "antigravity": {"ok": True}}}, "Antigravity 已更新", False),
    ({}, "额度已同步", False),
])
def test_legacy_dashboard_refresh_prefers_report_over_ready_cache(page, report, expected, danger):
    page.add_init_script("""
      window.fetch = (url, options) => {
        const data = %s;
        if (options.method === 'POST') Object.assign(data, %s);
        return Promise.resolve(new Response(JSON.stringify(data)));
      };
    """ % (json.dumps(dashboard_payload()), json.dumps(report)))
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-refresh-link]").click()
    page.wait_for_function("document.querySelector('[data-refresh-link]').getAttribute('aria-busy') === 'false'")
    toast = page.locator("[data-toast]")
    assert expected in toast.inner_text()
    if report:
        assert "额度已同步" not in toast.inner_text()
    assert ("danger" in toast.get_attribute("class")) == danger
    assert page.locator("[data-metric-percent]").inner_text() == "82%"


def test_manual_sync_discards_older_poll_response(page):
    older, newer = dashboard_payload(), dashboard_payload()
    newer["metrics"][0]["remaining_pct"] = 51
    page.add_init_script("""
        window.fetch = (url, options) => options.method === 'POST'
            ? Promise.resolve(new Response(JSON.stringify(%s)))
            : new Promise(resolve => { window.finishOld = () => resolve(new Response(JSON.stringify(%s))); });
    """ % (json.dumps(newer), json.dumps(older)))
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-refresh-link]").click()
    page.wait_for_function("document.querySelector('[data-metric-percent]')?.textContent === '51%'")
    page.evaluate("window.finishOld()")
    assert page.locator("[data-metric-percent]").inner_text() == "51%"


def test_hidden_dashboard_tab_pauses_polling_and_resumes_when_visible(page):
    page.add_init_script("""
        window.calls = 0;
        window.simHidden = false;
        Object.defineProperty(document, 'visibilityState', {
            configurable: true,
            get: () => (window.simHidden ? 'hidden' : 'visible')
        });
        window.fetch = () => {
            window.calls++;
            return Promise.resolve(new Response(JSON.stringify(%s)));
        };
    """ % json.dumps(dashboard_payload()))
    page.goto("http://tokenbi.test/dashboard")
    assert page.evaluate("window.calls") == 1
    page.evaluate("""() => {
        window.simHidden = true;
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    page.clock.run_for(60000)
    assert page.evaluate("window.calls") == 1
    page.evaluate("""() => {
        window.simHidden = false;
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    assert page.evaluate("window.calls") >= 2


@pytest.mark.parametrize("source,availability", [
    ("codex", "available"), ("antigravity", "available"), ("antigravity", "not_installed"),
])
def test_uncached_sync_fast_poll_swr_only_on_show_and_idle_after_settle(page, source, availability):
    page.clock.pause_at(datetime.now(timezone.utc) + timedelta(seconds=5))
    page.add_init_script("""
        window.reads = [];
        const source = %s;
        window.fetch = function (url, options) {
          reads.push([options.method, url]);
          const pending = reads.length === 1;
          const provider = { enabled: true, state: "empty", syncing: pending, availability: pending ? %s : "available", groups: [] };
          const payload = { state: "empty", metrics: [], providers: { [source]: provider } };
          if (!pending) {
            const metric = { metric_type: "weekly", label: "周额度", remaining_pct: 67 };
            provider.state = "ready";
            provider.groups = [{ metrics: [metric] }];
            if (source === "codex") {
              payload.state = "ready";
              payload.account = { status: "active", masked_email: "demo****@example.com" };
              payload.metrics = [metric];
            }
          }
          return Promise.resolve(new Response(JSON.stringify(payload)));
        };
    """ % (json.dumps(source), json.dumps(availability)))
    page.goto("http://tokenbi.test/dashboard")
    badge = page.locator(f'[data-provider-badge="{source}"]')
    if availability == "not_installed":
        assert page.locator("[data-provider-card]").count() == 0
    else:
        assert badge.inner_text() == "更新中…"
    if source == "codex":
        assert page.locator("[data-account-name]").inner_text() == "同步中"
        assert page.locator('[data-provider-tag="codex"]').inner_text() == "同步中"
        assert "未连接" not in page.locator(".main").inner_text()
    page.clock.run_for(1199)
    assert page.evaluate("reads") == [["GET", "/api/v1/dashboard?swr=1"]]
    page.clock.run_for(1)
    assert page.evaluate("reads[1]") == ["GET", "/api/v1/dashboard"]
    assert page.locator(f'[data-provider-card="{source}"] [data-metric-percent]').inner_text() == "67%"
    assert badge.is_hidden()
    page.clock.run_for(14999)
    assert page.evaluate("reads.length") == 2
    page.clock.run_for(1)
    assert page.evaluate("reads[2]") == ["GET", "/api/v1/dashboard"]
    page.evaluate("window.dispatchEvent(new Event('online'))")
    assert page.evaluate("reads[3]") == ["GET", "/api/v1/dashboard"]
    page.evaluate("window.dispatchEvent(new Event('pagehide')); window.dispatchEvent(new Event('pageshow'))")
    assert page.evaluate("reads[4]") == ["GET", "/api/v1/dashboard?swr=1"]


def test_second_hide_drops_resume_queued_behind_manual_post(page):
    page.add_init_script("""
      window.reads = [];
      window.fetch = (url, options) => {
        const reply = new Response(JSON.stringify({state:'empty',metrics:[]}));
        if (options.method === 'POST') return new Promise(resolve => window.finish = () => resolve(reply));
        reads.push(url);
        return Promise.resolve(reply);
      };
    """)
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-refresh-link]").click()
    page.evaluate("""() => {
      for (const name of ['pagehide', 'pageshow', 'pagehide']) window.dispatchEvent(new Event(name));
      finish();
    }""")
    page.wait_for_function("document.querySelector('[data-refresh-link]').getAttribute('aria-busy') === 'false'")
    assert page.locator("[data-refresh-link]").get_attribute("aria-busy") == "false"
    assert page.evaluate("reads.length") == 1
    page.evaluate("window.dispatchEvent(new Event('pageshow'))")
    assert page.evaluate("reads") == ["/api/v1/dashboard?swr=1"] * 2


def test_dashboard_async_tracks_two_sources_without_replacing_unchanged_rows(page):
    page.add_init_script("""
      window.quota = %s;
      window.fetch = function (url, options) {
        var copy = JSON.parse(JSON.stringify(quota));
        if (options.method === 'POST') {
          window.postURL = url;
          quota.providers = copy.providers = {
            codex: { enabled:true, availability:'available', state:'ready', syncing:true, attempt_id:'c', attempt_status:'running' },
            antigravity: { enabled:true, availability:'available', state:'ready', syncing:true, attempt_id:'a', attempt_status:'running', groups:[] }
          };
          copy.refresh_requests = { codex:{status:'started',attempt_id:'c'}, antigravity:{status:'joined',attempt_id:'a'} };
        }
        return Promise.resolve(new Response(JSON.stringify(copy)));
      };
    """ % json.dumps(dashboard_payload()))
    page.goto("http://tokenbi.test/dashboard")
    page.evaluate("window.row=document.querySelector('[data-metric-card]')")
    page.locator("[data-refresh-link]").click()
    page.wait_for_function("document.querySelector('[data-refresh-link]').getAttribute('aria-busy') === 'false'")
    assert "async_mode=1" in page.evaluate("postURL")
    assert page.locator("[data-refresh-link]").is_enabled()
    assert page.locator("[data-toast]").inner_text() == "正在更新额度…"
    page.evaluate("Object.assign(quota.providers.codex, {syncing:false,attempt_status:'success'})")
    page.clock.run_for(1400)
    assert page.evaluate("row === document.querySelector('[data-metric-card]')")
    assert page.locator('[data-provider-badge="codex"]').is_hidden()
    assert page.locator('[data-provider-badge="antigravity"]').is_visible()
    page.evaluate("Object.assign(quota.providers.antigravity, {syncing:false,attempt_status:'failed'})")
    page.clock.run_for(1400)
    assert "部分成功" in page.locator("[data-toast]").inner_text()


@pytest.mark.parametrize("with_rows", [True, False])
def test_disconnect_stops_provider_badges_until_recovery(page, with_rows):
    page.add_init_script("""
      window.offline = false;
      const rows = %s ? [{metric_type:'weekly', remaining_pct:42}] : [];
      const data = {state:'ready', metrics:rows, account:rows.length ? {status:'active'} : null, providers:{
        codex:{enabled:true,availability:'available',state:'ready',syncing:true},
        antigravity:{enabled:true, availability:'available', state:'stale', syncing:true, groups:[{metrics:rows}]}
      }};
      window.fetch = async () => {
        if (offline) throw new Error('offline');
        return new Response(JSON.stringify(data));
      };
    """ % json.dumps(with_rows))
    page.goto("http://tokenbi.test/dashboard")
    badges = page.locator("[data-provider-badge]")
    assert badges.all_text_contents() == ["更新中…", "上次数据 · 更新中…" if with_rows else "更新中…"]
    page.evaluate("window.offline = true")
    page.clock.run_for(1300)
    assert not page.locator(".provider-badge.syncing").count()
    assert badges.all_text_contents() == (["上次记录"] * 2 if with_rows else [""] * 2)
    assert page.locator("[data-provider-badge]:visible").count() == (2 if with_rows else 0)
    page.evaluate("window.offline = false; window.dispatchEvent(new Event('online'))")
    assert page.locator(".provider-badge.syncing").count() == 2


def test_refresh_key_skips_editable_elements_and_descendants(page):
    page.add_init_script("""
      window.posts = 0;
      window.fetch = (url, options) => {
        if (options.method === 'POST') ++window.posts;
        return Promise.resolve(new Response(JSON.stringify(%s)));
      };
    """ % json.dumps(dashboard_payload()))
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-metric-card='weekly']").wait_for()
    page.evaluate("""() => {
      const editor = document.createElement('div');
      editor.contentEditable = 'true';
      editor.innerHTML = '<span>editable child</span>';
      document.body.appendChild(editor);
    }""")
    page.locator("[contenteditable]").press("r")
    assert page.evaluate("window.posts") == 0
    assert page.locator("[contenteditable] span").evaluate("""el => {
      Object.defineProperty(el, 'isContentEditable', { value: undefined });
      return el.dispatchEvent(new KeyboardEvent('keydown', { key: 'R', bubbles: true, cancelable: true }));
    }""")
    assert page.evaluate("window.posts") == 0
    page.evaluate("""() => {
        const control = document.createElement('button');
        control.id = 'other-control';
        document.body.appendChild(control);
    }""")
    page.locator("#other-control").press("r")
    assert page.evaluate("window.posts") == 0
    page.locator("[data-refresh-link]").press("r")
    assert page.evaluate("window.posts") == 1


def test_dashboard_adopts_ssr_cards_patches_rows_in_place_and_shows_unknown_resets(page):
    page.add_init_script("""
      window.quota = %s;
      window.quota.reset_credits = { available_count: 2, expires_at: [null, null], details_stale: true };
      window.fetch = () => Promise.resolve(new Response(JSON.stringify(window.quota)));
    """ % json.dumps(dashboard_payload()))
    page.goto("http://tokenbi.test/dashboard")
    page.locator("[data-metric-card='weekly']").wait_for()
    assert page.locator(".card-resets-times").inner_text() == "到期时间暂未同步"
    assert page.locator(".card-resets-stale").is_visible()
    assert page.locator(".card-resets-stale").evaluate("el => getComputedStyle(el).marginLeft") == "5px"
    page.evaluate("window.origCard = document.querySelector('[data-provider-card=\"codex\"]'); window.origRow = document.querySelector('[data-metric-card=\"weekly\"]');")
    page.evaluate("window.quota.metrics[0].remaining_pct = 41;")
    page.clock.run_for(15100)
    assert page.locator("[data-metric-percent]").inner_text() == "41%"
    assert page.evaluate("window.origCard === document.querySelector('[data-provider-card=\"codex\"]')")
    assert page.evaluate("window.origRow === document.querySelector('[data-metric-card=\"weekly\"]')")


@pytest.mark.parametrize("use_xhr", [False, True])
def test_dashboard_304_recovers_after_disconnect_on_fetch_and_xhr(page, use_xhr):
    page.add_init_script("""
      const useXhr = %s;
      const data = %s;
      data.summary.next_sync_at = new Date(Date.now() + 60000).toISOString();
      window.mode = 'ok';
      window.saw304 = 0;
      if (useXhr) {
        window.fetch = undefined;
        window.XMLHttpRequest = function () {
          this.headers = {};
          this.open = (m, u) => { this.method = m; this.url = u; };
          this.setRequestHeader = (k, v) => { this.headers[k] = v; };
          this.getResponseHeader = k => k.toLowerCase() === 'etag' ? '"v1"' : null;
          this.abort = () => {};
          this.send = () => {
            Promise.resolve().then(() => {
              if (window.mode === 'offline') { this.onerror && this.onerror(); return; }
              this.readyState = 4;
              if (window.mode === '304' && this.headers['If-None-Match'] === '"v1"') {
                window.saw304++;
                this.status = 304; this.responseText = '';
              } else {
                this.status = 200; this.responseText = JSON.stringify(data);
              }
              this.onreadystatechange && this.onreadystatechange();
            });
          };
        };
      } else {
        window.fetch = async (url, opts) => {
          if (window.mode === 'offline') throw new Error('offline');
          if (window.mode === '304' && opts.headers && opts.headers['If-None-Match'] === '"v1"') {
            window.saw304++;
            return new Response(null, { status: 304, headers: { ETag: '"v1"' } });
          }
          return new Response(JSON.stringify(data), { status: 200, headers: { ETag: '"v1"' } });
        };
      }
    """ % (json.dumps(use_xhr), json.dumps(dashboard_payload())))
    page.goto("http://tokenbi.test/dashboard")
    assert page.locator("[data-metric-percent]").inner_text() == "82%"
    page.evaluate("window.mode = 'offline'")
    page.clock.run_for(15100)
    assert "连接中断" in page.locator("[data-message-banner]").inner_text()
    assert page.locator("[data-refresh-countdown]").inner_text() == "重连中"
    page.evaluate("window.mode = '304'; window.dispatchEvent(new Event('online'))")
    page.wait_for_function("window.saw304 >= 1")
    assert page.locator("[data-message-banner]").count() == 0
    assert page.locator("[data-source-detail]").inner_text() == "已连接"
    assert "连接已恢复" in page.locator("[data-toast]").inner_text()
    # Verify subsequent periodic polls still fire and hit 304 cleanly.
    page.clock.run_for(15100)
    assert page.evaluate("window.saw304 >= 2")


def production_dashboard(now):
    """Real public projection and serialization, using only local synthetic snapshots."""
    from app.models.account import AccountRecord
    from app.models.usage_snapshot import (
        DashboardPayload, DashboardSummary, MetricCard, ProviderSnapshot, QuotaGroup, ResetCredits,
    )

    def windows(first, second):
        return [
            MetricCard(metric_type="session", label="5h", remaining_pct=first, reset_at=now + timedelta(hours=2, minutes=12)),
            MetricCard(metric_type="weekly", label="7d", remaining_pct=second, reset_at=now + timedelta(days=6, hours=13)),
        ]

    return DashboardPayload(
        account=AccountRecord(account_id="A", account_alias="fixture", masked_email="demo****@example.test",
                              status="active", session_storage_path="unused", created_at=now),
        state="ready", metrics=windows(93, 83),
        summary=DashboardSummary(source_type="oauth", source_detail="测试来源", last_success_at=now,
                                 next_sync_at=now + timedelta(minutes=5)),
        reset_credits=ResetCredits(available_count=3, details_updated_at=now,
                                   expires_at=[now + timedelta(hours=h) for h in (8, 20, 26)]),
        providers={
            "codex": ProviderSnapshot(provider_id="codex", label="Codex", state="ready"),
            "antigravity": ProviderSnapshot(
                provider_id="antigravity", label="Antigravity", state="ready", account_label="sample****@example.test",
                groups=[QuotaGroup(group_id="gemini", label="Gemini", metrics=windows(97, 81)),
                        QuotaGroup(group_id="claude_gpt", label="Claude/GPT", metrics=windows(100, 72))],
            ),
        },
    )


@contextmanager
def dashboard_proxy(app, prefix, record):
    # WebKit's Route.fulfill rejects 304 as a redirect. A loopback-only HTTP proxy
    # lets both engines receive the actual status and ETag without mocking fetch.
    client = TestClient(app, base_url="http://tokenbi.test")
    calls = []
    held, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def forward(self):
            url = urlsplit(self.path)
            if (url.scheme != "http" or url.netloc != "tokenbi.test" or
                    (url.path not in {"/dashboard", "/api/v1/dashboard", "/api/v1/dashboard/refresh"}
                     and not url.path.startswith("/static/"))):
                self.send_error(403)
                return
            target = url.path + ("?" + url.query if url.query else "")
            record(f"proxy received {self.command} {target}")
            if self.command == "GET" and url.path == "/api/v1/dashboard" and not calls:
                held.set()
                if not release.wait(10):
                    self.send_error(504)
                    return
            headers = {k.lower(): v for k, v in self.headers.items() if k.lower() in {"if-none-match", "origin", "accept"}}
            content = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            response = client.request(self.command, target, headers=headers, content=content, follow_redirects=False)
            body = response.content
            if url.path == "/static/js/dashboard.js":
                body = prefix + body
            if url.path.startswith("/api/"):
                calls.append((self.command, target, headers.get("if-none-match"), response.status_code,
                              response.headers.get("etag"), body))
            self.send_response(response.status_code)
            for name in ("content-type", "etag", "cache-control"):
                if name in response.headers:
                    self.send_header(name, response.headers[name])
            if response.status_code != 304:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        do_GET = do_POST = forward

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield {"server": f"http://127.0.0.1:{server.server_port}"}, calls, held, release
        finally:
            release.set()
            server.shutdown()
            worker.join()
            client.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_real_ssr_takeover_and_conditional_get(app, monkeypatch, engine):
    playwright = pytest.importorskip("playwright.sync_api")
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    snapshot = production_dashboard(now)
    snapshot.providers["antigravity"].groups[0].metrics[1].reset_at = now - timedelta(minutes=3)
    snapshot.providers["antigravity"].groups[1].metrics.pop(0)
    container = app.state.container
    monkeypatch.setattr(container, "get_aggregated_dashboard", lambda **kwargs: snapshot)
    for coordinator in (container.usage_sync_coordinator, container.antigravity_sync_coordinator):
        monkeypatch.setattr(coordinator, "trigger_refresh", lambda *args: {"status": "cooldown"})
    prefix = b"""
      // WebKit's inspector can report a cached 200 for an HTTP 304.
      // Observe the actual browser Response, returning the native promise unchanged.
      window.received = [];
      const nativeFetch = window.fetch;
      window.fetch = function (...args) {
        const pending = nativeFetch.apply(this, args);
        pending.then(r => received.push([r.status, r.headers.get('ETag')]));
        return pending;
      };
      window.original = [...document.querySelectorAll('[data-provider-grid], [data-provider-grid] *')];
      window.beforeScript = original[0].outerHTML;
      window.mutations = [];
      new MutationObserver(records => {
        for (const r of records) for (const node of [...r.addedNodes, ...r.removedNodes]) {
          if (node.nodeType === 1) mutations.push(node.tagName);
        }
      }).observe(original[0], {childList:true,subtree:true});
    """

    errors, timeline = [], []
    started = monotonic()

    def record(stage):
        timeline.append(f"+{monotonic() - started:.3f}s {stage}")

    def page_error(error):
        errors.append(str(error))
        record(f"pageerror {error}")

    def route_request(route):
        request = route.request
        if request.url.startswith("http://tokenbi.test/"):
            record(f"route continue {request.method} {request.url}")
            route.continue_()
        else:
            record(f"route abort {request.url}")
            route.abort()

    with dashboard_proxy(app, prefix, record) as (proxy, calls, held, release), playwright.sync_playwright() as runtime:
        browser = getattr(runtime, engine).launch(headless=True, proxy=proxy)
        tab = browser.new_page(timezone_id="UTC", viewport={"width": 568, "height": 320})
        tab.set_default_timeout(5000)
        tab.on("pageerror", page_error)
        tab.on("request", lambda req: record(f"request {req.method} {req.url}"))
        tab.route("**/*", route_request)
        tab.clock.install(time=now - timedelta(seconds=30))
        tab.clock.pause_at(now)
        try:
            tab.goto("http://tokenbi.test/dashboard?account_id=A", wait_until="domcontentloaded")
            record("domcontentloaded")
            # The route callback can still be queued. Pump Playwright while the page clock stays paused.
            deadline = monotonic() + 5
            while not held.is_set() and monotonic() < deadline:
                tab.wait_for_timeout(20)
        except playwright.TimeoutError as exc:
            pytest.fail(f"{engine}: {exc}, pageerror={errors}\n" + "\n".join(timeline))
        assert held.is_set() and not errors, (
            f"{engine}: first GET not ready, pageerror={errors}\n" + "\n".join(timeline)
        )
        assert tab.evaluate("beforeScript").count("data-reset-seed=") == 1
        assert not tab.locator("[data-reset-seed]").count()
        assert tab.locator(".card-resets-times").inner_text() == "约8h后到期"
        titles = tab.locator(".row-countdown").evaluate_all("els=>els.map(el=>el.title)")
        assert titles == ["预计 1月1日 02:12 重置", "预计 1月7日 13:00 重置", "预计 1月1日 02:12 重置",
                          "预计 12月31日 23:57 重置", "", "预计 1月7日 13:00 重置"]
        assert tab.locator(".row-countdown").nth(3).inner_text() == "等待更新"
        assert not tab.locator("[data-placeholder] [title]").count()
        # Compare every non-target row and descendant attribute after each real response.
        def brick_attributes():
            return tab.locator(".quota-row").evaluate_all("""rows => rows.map(row =>
              [row, ...row.querySelectorAll('*')].map(el =>
                Object.fromEntries([...el.attributes].map(a=>[a.name,a.value]))))""")

        initial = brick_attributes()
        target = tab.locator('[data-metric-key="antigravity:gemini:session"] .row-fill')
        assert target.evaluate("el => el.style.width") == "97%"
        for i, expected in enumerate([200, 200, 200, 304, 200, 304]):
            with tab.expect_response(lambda r: "/api/" in r.url) as pending:
                if i == 0:
                    release.set()
                elif i == 1:
                    tab.locator("[data-refresh-link]").dispatch_event("click")
                else:
                    if i in (2, 4):
                        snapshot.providers["antigravity"].groups[0].metrics[0].remaining_pct -= 10
                    tab.clock.run_for(15000)
            # Let the native fetch and its JSON continuation settle before advancing the test clock.
            if expected == 200:
                assert pending.value.status == 200
                pending.value.body()
            tab.clock.run_for(64)
            assert not errors and len(calls) == i + 1, (errors, calls)
            assert tab.evaluate("received")[-1] == [expected, calls[i][4]]
            assert tab.evaluate("""() => {
              const nodes=[...document.querySelectorAll('[data-provider-grid], [data-provider-grid] *')];
              return mutations.length===0 && nodes.length===original.length &&
                nodes.every((el,index)=>el===original[index] && el.isConnected);
            }""")
            pct = 97 - (i // 2) * 10
            assert tab.locator(".row-pct").all_inner_texts() == [
                "93%", "83%", f"{pct}%", "81%", "—", "72%",
            ]
            assert target.evaluate("el => el.style.width") == f"{pct}%"
            ratio = target.evaluate("el => el.getBoundingClientRect().width / el.parentNode.getBoundingClientRect().width")
            assert ratio == pytest.approx(pct / 100, abs=0.001)
            current = brick_attributes()
            assert current[:2] + current[3:] == initial[:2] + initial[3:]
        assert tab.evaluate("received.map(r => r[0])") == [200, 200, 200, 304, 200, 304]
        browser.close()

    first, post, changed, hit, changed_again, hit_again = calls
    assert first[:4] == ("GET", "/api/v1/dashboard?swr=1&account_id=A", None, 200)
    assert post[:4] == ("POST", "/api/v1/dashboard/refresh?async_mode=1&account_id=A", None, 200)
    posted = json.loads(post[5])
    assert [v["status"] for v in posted.pop("refresh_requests").values()] == ["cooldown"] * 2
    assert posted == json.loads(first[5])
    normal = "/api/v1/dashboard?account_id=A"
    tags = first[4], changed[4], changed_again[4]
    assert all(tags) and len(set(tags)) == 3
    assert changed[:4] == ("GET", normal, None, 200)
    assert hit == ("GET", normal, tags[1], 304, tags[1], b"")
    assert changed_again[:4] == ("GET", normal, tags[1], 200)
    assert hit_again == ("GET", normal, tags[2], 304, tags[2], b"")


def two_sources(account="A"):
    return {
        "account": {"account_id": account, "status": "active", "masked_email": f"fixture{account}****@example.test"},
        "state": "ready", "message": "notice-" + account,
        "summary": {"source_type": "oauth", "source_detail": "source-" + account,
                    "last_success_at": "2026-12-15T00:00:00Z", "next_sync_at": "2027-01-01T00:02:00Z"},
        "metrics": [{"metric_type": "weekly", "remaining_pct": 82, "reset_at": "2027-01-02T16:00:00Z"}],
        "reset_credits": {"available_count": 3, "expires_at": ["2027-02-05T06:00:00Z"]},
        "providers": {
            "codex": {"state": "ready", "enabled": True, "availability": "available"},
            "antigravity": {"state": "ready", "enabled": True, "availability": "available",
                            "account_label": "other****@example.test",
                            "groups": [{"group_id": "gemini", "metrics": [
                                {"metric_type": "session", "remaining_pct": 46, "reset_at": "2027-03-01T14:00:00Z"},
                            ]}]},
        },
    }


class DashboardWire:
    """Resolve requests in any order, including callbacks after transport cancellation."""

    def __init__(self, page):
        self.page = page

    @property
    def calls(self):
        return self.page.evaluate("wire.map(r => [r.method, r.url, r.tag])")

    def reply(self, data=None, *, status=200, tag='"A"', index=-1):
        self.page.evaluate("""([i,data,status,tag]) => {
          const req = wire[i < 0 ? wire.length + i : i];
          if (req.done) throw new Error('duplicate reply');
          req.done = true;
          req.resolve({data,status,tag});
        }""", [index, data, status, tag])

    def start(self, method="GET"):
        if method == "GET":
            self.page.evaluate("window.dispatchEvent(new Event('online'))")
        else:
            self.page.locator("[data-refresh-link]").dispatch_event("click")

    def send(self, data=None, method="GET", **kwargs):
        self.start(method)
        self.reply(data, **kwargs)


@contextmanager
def _dashboard_wire(page, transport):
    page.clock.pause_at(datetime.now(timezone.utc) + timedelta(minutes=1))
    page.add_init_script("""
      window.wire = [];
      window.AbortController = undefined;
      window.wall = Date.parse('2027-01-01T00:00:00Z');
      Date.now = () => window.wall;
      function capture(method,url,headers,resolve) {
        wire.push({method,url,tag:headers['If-None-Match'] || null,resolve});
      }
      if (%s) {
        window.fetch = undefined;
        window.XMLHttpRequest = function() {
          const headers = {};
          this.open = (method,url) => { this.method=method; this.url=url; };
          this.setRequestHeader = (k,v) => { headers[k]=v; };
          this.abort = () => {};
          this.send = () => capture(this.method,this.url,headers,({data,status,tag})=>{
            if (!status) return this.onerror();
            this.getResponseHeader = k => k.toLowerCase()==='etag' ? tag : null;
            this.status = status;
            this.responseText = status===304 ? '' : JSON.stringify(data);
            this.readyState = 4;
            this.onreadystatechange();
          });
        };
      } else {
        window.fetch = (url,opts) => new Promise((resolve,reject) => {
          capture(opts.method,url,opts.headers,({data,status,tag}) => {
            if (!status) return reject(new Error('offline'));
            resolve({status,headers:new Headers(tag ? {ETag:tag} : {}),json:()=>Promise.resolve(data)});
          });
        });
      }
    """ % json.dumps(transport == "xhr"))
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    yield DashboardWire(page)
    assert not errors


@pytest.fixture(params=["fetch", "xhr"])
def wire(page, request, monkeypatch):
    with _dashboard_wire(page, request.param) as channel:
        # Only a genuinely undecided SSR response can use the initial URL as a request hint.
        with monkeypatch.context() as bootstrap:
            bootstrap.setattr("app.routes.page_routes._public_dashboard",
                              lambda _: {"state": "empty", "metrics": [], "providers": {}})
            page.goto("http://tokenbi.test/dashboard?account_id=A")
        assert channel.calls == [["GET", "/api/v1/dashboard?swr=1&account_id=A", None]]
        yield channel


@pytest.fixture(params=["fetch", "xhr"])
def denial_wire(denial_page, request):
    with _dashboard_wire(denial_page, request.param) as channel:
        yield channel


def assert_revoked(page, provider):
    html = page.locator("body").evaluate("el=>el.outerHTML")
    if provider == "codex":
        for marker in ("fixtureA", "source-A", "notice-A", "82%", "2026-12-15", "2027-01-02",
                       "data-reset-seed=", "data-reset-credits", "data-updated-at=", "data-dashboard-account-id="):
            assert marker not in html
        assert page.locator("[data-refresh-countdown]").inner_text() == "--:--"
        assert "46%" in html and "other****" in html and "2027-03-01" in html
    else:
        assert all(s not in html for s in ["46%", "other****", "2027-03-01"])
        assert "82%" in html and "source-A" in html and "重置 ×3" in html
        assert page.locator("[data-refresh-countdown]").inner_text() == "02:00"
    assert "保留上次" not in html and "连接中断" not in html


def test_revoke_before_shape_validation_and_preserve_other_provider(wire):
    page = wire.page
    safe = two_sources()
    wire.reply(safe)
    wire.send(status=0)
    assert "保留上次" in page.locator("[data-message-banner]").inner_text()
    assert page.locator("[data-metric-percent]").all_text_contents() == ["82%", "46%"]
    wire.send(status=304)
    assert wire.calls[-1][-1] == '"A"'
    for side, signals in [
        ("codex", [{"account": None}, {"account": {"account_id": "B", "status": "active"}},
                   *[{"account": {"status": status}} for status in ("expired", "pending", "invalid")],
                   *[{"state": state} for state in ("source_changed", "reauth_required", "error", "empty")],
                   *[{"providers": {"codex": value}} for value in (
                       None, {"enabled": False}, {"availability": "detecting"}, {"unverified_preview": True},
                       {"state": "source_changed"}, {"state": "reauth_required"})]]),
        ("antigravity", [{"providers": {"antigravity": value}} for value in (
            None, {"enabled": False}, {"enabled": True, "unverified_preview": True},
            {"enabled": True, "availability": "detecting"}, {"enabled": True, "availability": "probe_failed"},
            {"state": "source_changed"}, {"state": "reauth_required"})]),
    ]:
        for i, signal in enumerate(signals):
            damaged = [{"metrics": []}, {"state": "ready"}, {"state": "ready", "metrics": {}}][i % 3]
            damaged.update(signal, __notModified=True)
            if signal.get("state"):
                damaged.pop("metrics", None)
            wire.send(damaged, method="POST" if i % 2 else "GET", status=403 if i == 1 else 200)
            pending = len(wire.calls)
            assert_revoked(page, side)
            page.clock.run_for(1100)
            assert_revoked(page, side)
            page.clock.run_for(13899)
            assert len(wire.calls) == pending
            assert_revoked(page, side)
            page.clock.run_for(1)
            assert len(wire.calls) == pending + 1 and wire.calls[-1][0] == "GET"
            wire.reply(safe)
            assert wire.calls[-1][-1] is None
            assert page.locator("[data-metric-percent]").all_text_contents() == ["82%", "46%"]
    denied = dict(safe, state="source_changed", __notModified=True)
    wire.send(denied, tag='"safe"')
    wire.send(status=304, tag='"safe"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard", '"safe"']
    assert_revoked(page, "codex")


def test_invalid_304_retries_once_without_reissuing_post(wire):
    page = wire.page
    wire.reply(status=304)
    assert len(wire.calls) == 2 and wire.calls[-1][-1] is None
    wire.reply(status=304)
    assert page.locator("[data-refresh-countdown]").inner_text() == "重连中"
    page.clock.run_for(14900)
    assert len(wire.calls) == 2
    page.clock.run_for(200)
    assert len(wire.calls) == 3
    wire.reply(two_sources())
    for tag in [None, '"wrong"']:
        before = len(wire.calls)
        wire.send(status=304, tag=tag)
        assert wire.calls[before:] == [["GET", "/api/v1/dashboard?account_id=A", '"A"'],
                                       ["GET", "/api/v1/dashboard?account_id=A", None]]
        wire.reply(two_sources())
    wire.send(two_sources(), tag=None)
    wire.send(status=304)
    assert [call[-1] for call in wire.calls[-2:]] == [None, None]
    wire.reply(two_sources())
    before = len(wire.calls)
    wire.start("POST")
    page.evaluate("dispatchEvent(new Event('pagehide')); dispatchEvent(new Event('pageshow'))")
    wire.reply(status=304)
    assert wire.calls[before:] == [["POST", "/api/v1/dashboard/refresh?async_mode=1&account_id=A", None],
                                   ["GET", "/api/v1/dashboard?swr=1&account_id=A", None]]
    assert page.locator("[data-refresh-link]").get_attribute("aria-busy") == "false"
    assert "成功" not in page.locator("[data-toast]").text_content()
    page.clock.run_for(8100)
    assert "连接中断" in page.locator("[data-message-banner]").inner_text()
    page.clock.run_for(14500)
    assert len(wire.calls) == before + 2
    wire.start("POST")
    page.evaluate("dispatchEvent(new Event('pagehide'))")
    wire.reply(status=304)
    assert len(wire.calls) == before + 3
    page.evaluate("dispatchEvent(new Event('pageshow'))")
    wire.reply(status=304)
    assert len(wire.calls) == before + 4 and wire.calls[-1][-1] is None
    assert page.locator("[data-refresh-countdown]").inner_text() == "重连中"


def test_active_to_active_switch_discards_stale_callbacks_cache_and_labels(wire):
    page = wire.page
    first = two_sources()
    second = dict(two_sources("B"), metrics=[{"metric_type": "weekly", "remaining_pct": 37}],
                  reset_credits=None, summary={"next_sync_at": "bad-date"}, message=None)
    wire.reply(first)
    for late, status in [(first, 200), (None, 304), (None, 0), ({"state": "source_changed"}, 200)]:
        wire.start()
        old = len(wire.calls) - 1
        assert wire.calls[old][-1] == '"A"'
        wire.send(second, "POST", tag='"B"')
        assert wire.calls[-1][-1] is None
        wire.send(second, tag='"B"')
        assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=B", None]
        wire.reply(late, status=status, index=old)
        page.clock.run_for(1100)
        html = page.locator("body").evaluate("el=>el.outerHTML")
        for old_value in ["notice-A", "source-A", "fixtureA", "82%", "2027-01-02", "data-updated-at", "data-reset-credits"]:
            assert old_value not in html
        assert "37%" in html and "fixtureB" in html and "46%" in html
        wire.send(status=304, tag='"B"')
        assert wire.calls[-1][-1] == '"B"'
        assert page.locator("[data-refresh-countdown]").inner_text() == "--:--"
        wire.send(first)
        assert page.locator("[data-refresh-countdown]").inner_text() == "02:00"
    # The account key is A again, so the original request must also fail the ownership check.
    for late, status in [(first, 200), (None, 304), (None, 0), ({"state": "source_changed"}, 200)]:
        wire.start()
        old = len(wire.calls) - 1
        wire.send(second, "POST")
        fresh = dict(first, metrics=[{"metric_type": "weekly", "remaining_pct": 31}], reset_credits=None)
        wire.send(fresh, tag='"A2"')
        wire.reply(late, status=status, index=old)
        assert page.locator("[data-metric-card] .row-pct").inner_text() == "31%"
        assert not page.locator("[data-reset-credits]").count()
        assert page.locator("[data-message-banner]").text_content() == "notice-A"
        wire.send(status=304, tag='"A2"')
        assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"A2"']
        assert page.locator("[data-refresh-countdown]").text_content() == "02:00"
        wire.send(first)
    wire.start()
    page.evaluate("document.body.dataset.dashboardAccountId='B'")
    wire.reply(status=304)
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=B", None]
    wire.reply(second, tag='"B"')
    assert page.locator("[data-metric-percent]").first.inner_text() == "37%"
    for summary in [{}, {"next_sync_at": ""}, {"next_sync_at": "2027-02-29T01:00:00Z"}]:
        wire.send(dict(second, summary=first["summary"]))
        assert page.locator("[data-refresh-countdown]").inner_text() == "02:00"
        wire.send(dict(second, summary=summary))
        assert page.locator("[data-refresh-countdown]").inner_text() == "--:--"
        page.clock.run_for(1100)
        assert page.locator("[data-refresh-countdown]").inner_text() == "--:--"
    wire.send({"account": None, "metrics": [], "state": "empty"})
    page.evaluate("window.empty=document.querySelector('[data-empty-state]')")
    for state, title, instruction in [("empty", "等待额度数据", "未连接"), ("reauth_required", "需要重新授权", "登录"),
                                      ("source_changed", "账号来源已变化", "确认账号")]:
        wire.send({"account": None, "metrics": [], "state": state})
        assert page.evaluate("empty.isConnected")
        assert page.locator("[data-empty-state] strong").inner_text() == title
        assert instruction in page.locator("[data-empty-state] span").inner_text()


def test_async_feedback_retires_only_the_revoked_participant(wire):
    page = wire.page
    wire.reply(two_sources())
    page.evaluate("""() => {
      window.feedback=[];
      new MutationObserver(records=>records.forEach(r=>{
        for (const node of r.addedNodes) if (node.textContent) feedback.push(node.textContent);
      })).observe(document.querySelector('[data-toast]'),{childList:true,subtree:true});
    }""")
    for scenario in ("done", "pending", "skipped", "switched", "ag_failed", "ag_revoked"):
        data = two_sources()
        wire.send(data)
        codex, ag = data["providers"].values()
        codex.update(syncing=True, attempt_id="c", attempt_status="running")
        ag.update(syncing=True, attempt_id="g", attempt_status="running")
        requests = {"codex": {"status": "started", "attempt_id": "c"},
                    "antigravity": {"status": "joined", "attempt_id": "g"}}
        if scenario == "skipped":
            requests["codex"] = {"status": "backoff"}
        page.evaluate("feedback.length=0")
        wire.send(dict(data, refresh_requests=requests), "POST")
        if scenario == "ag_revoked":
            ag.update(syncing=False, attempt_status="success")
            wire.send(data)
            ag.update(availability="probe_failed")
            wire.send(data)
            codex.update(syncing=False, attempt_status="success")
            wire.send(data)
            messages = page.evaluate("feedback")
            assert sum("存储重置明细待同步" in m for m in messages) == 1
            assert all("Antigravity" not in m for m in messages)
            continue
        if scenario not in ("pending", "skipped"):
            codex.update(syncing=False, attempt_status="success")
            wire.send(data)
        if scenario == "switched":
            data["account"] = two_sources("B")["account"]
        else:
            data["state"] = "source_changed"
            wire.send({"providers": {"codex": {"state": "source_changed"}}})
        wire.send(data)
        assert page.locator("[data-provider-badge=antigravity]").is_visible()
        failed = scenario == "ag_failed"
        ag.update(syncing=False, attempt_status="failed" if failed else "success")
        wire.send(data)
        wire.send(data)
        messages = page.evaluate("feedback")
        expected = "Antigravity 同步失败" if failed else "Antigravity 已更新"
        assert messages.count(expected) == 1 and page.locator("[data-toast]").text_content() == expected
        for word in ("Codex", "额度已更新", "存储重置明细待同步", "部分成功"):
            assert all(word not in message for message in messages)
    for reports in [{"refresh_results": {"codex": {"ok": True}}}, {"results": [{"ok": True}]},
                    {"refresh_results": {"codex": {"ok": True}, "antigravity": {"ok": True}}}]:
        wire.send(two_sources())
        page.evaluate("feedback.length=0")
        wire.send(dict(two_sources("B"), **reports), "POST")
        messages = page.evaluate("feedback")
        assert not any("明细" in m or "额度已同步" in m or "Codex" in m for m in messages)
        if "antigravity" in reports.get("refresh_results", {}):
            assert messages[-1] == "Antigravity 已更新"
        else:
            assert "danger" in page.locator("[data-toast]").get_attribute("class")


def test_credit_expirations_cannot_reappear_after_wall_clock_rollback(wire):
    page = wire.page
    data = two_sources()
    data["metrics"][0]["reset_at"] = "2027-01-01T00:01:20Z"
    credits = data["reset_credits"] = {
        "available_count": 2, "expires_at": ["2027-01-01T00:01:30Z", "2027-01-01T00:00:30Z"],
        "details_updated_at": "2026-12-31T12:00:00Z",
    }
    wire.reply(data)
    count = page.locator(".card-resets-count")
    assert count.text_content() == "重置 ×2"
    page.evaluate("window.startTime=wall; wall += 31000")
    page.clock.run_for(1100)
    assert count.text_content() == "重置 ×1"
    assert page.locator("[data-refresh-countdown]").text_content() == "01:29"
    assert page.locator("[data-metric-card] .row-countdown").inner_text() == "即将重置"
    page.evaluate("wall = startTime")
    wire.send(status=304)
    assert wire.calls[-1][-1] == '"A"' and count.text_content() == "重置 ×1"
    page.clock.run_for(1100)
    assert page.locator("[data-refresh-countdown]").text_content() == "02:00"
    assert page.locator("[data-metric-card] .row-countdown").inner_text() == "1m"
    assert count.text_content() == "重置 ×1"
    wire.send(data)
    credits["expires_at"].reverse()
    credits.update(details_stale=True, details_updated_at="2026-12-30T12:00:00Z")
    wire.send(data, tag='"changed"')
    assert count.text_content() == "重置 ×1"
    page.evaluate("dispatchEvent(new Event('pagehide')); dispatchEvent(new Event('pageshow'))")
    wire.reply(status=304, tag='"changed"')
    assert count.text_content() == "重置 ×1"
    page.evaluate("wall = startTime + 90000")
    page.clock.run_for(1100)
    assert page.locator("[data-reset-credits]").count() == 0
    page.evaluate("wall = startTime")
    wire.send(status=304, tag='"changed"')
    credits["details_updated_at"] = None
    wire.send(data)
    assert page.locator("[data-reset-credits]").count() == 0
    credits.update(details_stale=False, details_updated_at="2026-12-31T15:00:00Z")
    wire.send(data)
    assert count.text_content() == "重置 ×2"
    page.evaluate("wall = startTime + 90000")
    page.clock.run_for(1100)
    page.evaluate("wall = startTime")
    wire.send(dict(data, account=two_sources("B")["account"]))
    assert count.text_content() == "重置 ×2"


def test_strict_credit_dates_and_stale_title(wire):
    page = wire.page
    data = two_sources()
    invalid = ["2027-02-29T12:00:00Z", "2028-02-30T12:00:00Z", "2028-02-29T12:00:00",
               "2028-02-29T24:00:00Z", "2028-02-29T12:60:00Z", "2028-02-29T12:00:60Z",
               "2028-02-29T12:00:00+14:01", "2028-02-29T12:00:00-00:60"]
    valid = "2028-02-29T12:00:00.123456+08:00"
    credits = data["reset_credits"] = {"available_count": len(invalid)+1, "expires_at": invalid + [valid],
                                      "details_stale": True, "details_updated_at": "2027-01-01T00:00:00Z"}
    wire.reply(data)
    root = page.locator("[data-reset-credits]")
    title = root.get_attribute("title")
    assert "2028-02-29" in title and f"{len(invalid)} 次到期时间暂未同步" in title and "明细最后同步于" in title
    assert "2028-03" not in title and "2027-03" not in title
    credits.update(details_updated_at=invalid[0], expires_at=invalid)
    wire.send(data)
    assert "明细最后同步时间未知" in root.get_attribute("title")
    assert "2028-02-29" not in root.get_attribute("title")
    credits.update(details_stale=False, available_count=1, expires_at=[valid])
    wire.send(data)
    assert "明细" not in root.get_attribute("title") and root.locator(".card-resets-stale").is_hidden()
    for bad_count in [True, False, "1", 0, -1, 1.5, None]:
        credits["available_count"] = bad_count
        wire.send(data)
        assert not root.count()


def test_jinja_and_new_js_columns_agree_on_ambiguous_input(wire, app, monkeypatch):
    page = wire.page
    data = two_sources()
    data["metrics"] = [
        {"label": "5h", "remaining_pct": 14}, {"metric_type": "weekly", "label": "5h", "remaining_pct": 0},
        {"metric_type": " SESSION ", "remaining_pct": 8, "reset_at": "2027-04-01T00:00:00.000Z"},
        {"metric_type": "session", "remaining_pct": 99}, {"metric_type": "weekly", "remaining_pct": 70},
    ]
    data["providers"]["antigravity"]["groups"] = [
        {"group_id": " x ", "metrics": [{"metric_type": "weekly", "remaining_pct": True}]},
        {"group_id": "x", "metrics": []},
        {"metrics": [{"metric_type": None, "window_minutes": 300, "window_seconds": None, "remaining_pct": False}]},
        {"group_id": "  ", "metrics": [{"metric_type": "  ", "window_minutes": None, "window_seconds": 18000,
                                          "remaining_pct": 101}]},
        {"group_id": "x", "metrics": [{"metric_type": "daily", "window_minutes": 300, "label": "5h"}]},
        {"group_id": "x", "metrics": [{"metric_type": "", "label": "Group · 周额度", "remaining_pct": 44}]},
        {"group_id": "x#2", "metrics": [{"window_minutes": 10080, "window_seconds": 604800, "remaining_pct": -1}]},
        {"group_id": "%:#", "metrics": [{"label": " 5 H ", "remaining_pct": 23.5}]},
        {"group_id": "@1", "metrics": [{"label": "week", "remaining_pct": "19"}]},
        {"group_id": "gemini", "metrics": [{"metric_type": "weekly", "remaining_pct": 73}]},
        {"group_id": "claude_gpt", "metrics": [{"label": "5h 额度", "remaining_pct": 100}]},
        {"group_id": None, "metrics": [{"window_minutes": 300, "window_seconds": 18000, "remaining_pct": 1}]},
        {"group_id": 42, "metrics": [{"label": "group · 7 d", "remaining_pct": None}]},
        {"group_id": "invalid", "metrics": [
            None, True, {"metric_type": False, "label": "5h"}, {"metric_type": 1, "label": "weekly"},
            {"window_minutes": "300", "label": "5h"}, {"window_seconds": False, "label": "7d"},
            {"window_minutes": 300, "window_seconds": 604800}, {"window_seconds": 18001, "label": "5h"},
        ]},
        {"group_id": "invalid", "metrics": None}, {"group_id": "bad", "metrics": {"label": "5h"}},
    ]
    monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: data)
    raw = TestClient(app).get("/dashboard").text
    assert not page.locator("[data-provider-grid]").count()
    wire.reply(data)
    # Parse the unexecuted SSR response separately, without running the script that patches it.
    ssr, js = page.evaluate("""raw => {
      const inspect = root => [...root.querySelectorAll('.quota-column')].map(col => ({
        key: col.dataset.groupKey,
        name: col.querySelector('.model-name')?.textContent,
        rows: [...col.querySelectorAll('.quota-row')].map(r=>({
          slot:r.dataset.windowSlot, key:r.dataset.metricKey, card:r.dataset.metricCard,
          placeholder:r.dataset.placeholder, label:r.querySelector('.row-label').textContent,
          aria:r.getAttribute('aria-label'), title:!!r.querySelector('[data-metric-title]'),
          real:!!r.querySelector('[data-metric-percent]'), pct:r.querySelector('.row-pct').textContent,
          reset:!!r.querySelector('[data-reset-copy]'), stamp:r.querySelector('.row-countdown').dataset.resetAt,
          tone:r.className, fill:r.querySelector('.row-fill').className, width:r.querySelector('.row-fill').style.width
        }))
      }));
      return [inspect(new DOMParser().parseFromString(raw,'text/html')),inspect(document)];
    }""", raw)
    assert ssr == js
    assert [col["key"] for col in js] == [
        "codex", "gemini", "claude_gpt", "x", "@1", "@2", "x#2", "x%232", "%25%3A%23", "%401", "@9", "@10",
    ]
    assert [[slot["pct"] for slot in col["rows"]] for col in js] == [
        ["8%", "0%"], ["—", "73%"], ["100%", "—"], ["—", "—"], ["—", "—"], ["100%", "—"],
        ["—", "44%"], ["—", "0%"], ["23.5%", "—"], ["—", "—"], ["1%", "—"], ["—", "—"],
    ]
    assert js[3]["rows"][1]["real"] and js[4]["rows"][0]["real"]
    for col in js:
        assert [r["slot"] for r in col["rows"]] == ["session", "weekly"]
        for row in col["rows"]:
            assert row["title"] == row["reset"] == row["real"]
            if row["real"]:
                provider = "codex" if col["key"] == "codex" else "antigravity"
                assert row["key"] == f'{provider}:{col["key"]}:{row["slot"]}'
            else:
                assert row["placeholder"] == "1" and row["width"] == "0%" and row["aria"] is None
    page.evaluate("window.savedLabel = document.querySelector('[data-metric-card=session] .row-label')")
    wire.send(dict(data, metrics=[data["metrics"][1]]))
    assert page.evaluate("savedLabel.isConnected && !savedLabel.hasAttribute('data-metric-title')")
    missing = page.locator("[data-provider-card=codex] [data-placeholder]")
    assert not missing.locator("[title], [data-reset-copy], [data-reset-at], .is-dot, [data-metric-percent]").count()
    wire.send(data)
    assert page.evaluate("savedLabel === document.querySelector('[data-metric-title]')")
    assert page.locator("[data-metric-card=session] .row-fill.is-dot").count() == 1


def test_waiting_card_reuses_nodes_and_never_shows_a_false_ready_signal(wire):
    page = wire.page
    pending = {"state": "empty", "account": None, "metrics": [], "providers": {
        "codex": {"state": "empty", "enabled": True, "availability": "detecting", "syncing": True}}}
    wire.reply(pending)
    page.evaluate("window.waitingNodes=[...document.querySelectorAll('[data-provider-grid], [data-provider-grid] *')]")
    wire.send(pending)
    assert page.evaluate("waitingNodes.length>0 && waitingNodes.every(el=>el.isConnected)")
    assert "等待同步" in page.locator(".provider-empty-inline").text_content()
    for signal in ({"state": "pending"}, {"state": "expired"}, {"enabled": False}, {"unverified_preview": True}):
        data = two_sources()
        data["providers"]["codex"].update(signal)
        wire.send(data)
        assert_revoked(page, "codex")
        assert "state-ready" not in page.locator("[data-source-dot]").get_attribute("class")
        if signal.get("state") == "expired":
            assert "Mac 端登录" in page.locator(".provider-empty-inline").text_content()


def test_cancelled_recovery_keeps_its_retry_limit_and_late_reply_is_inert(wire):
    page = wire.page
    wire.reply(two_sources())
    wire.send(status=304, tag=None)
    assert len(wire.calls) == 3 and wire.calls[-1][-1] is None
    page.evaluate("dispatchEvent(new Event('pagehide'));dispatchEvent(new Event('pageshow'))")
    wire.reply(status=304)
    wire.reply(two_sources("B"), index=2)
    assert len(wire.calls) == 4
    assert "fixtureA" in page.locator("[data-account-name]").text_content()
    assert page.locator("[data-refresh-countdown]").inner_text() == "重连中"
    page.clock.run_for(14900)
    assert len(wire.calls) == 4
    page.clock.run_for(200)
    assert len(wire.calls) == 5 and wire.calls[-1][-1] is None
    wire.reply(two_sources())
    assert page.locator("[data-refresh-countdown]").inner_text() == "02:00"


@pytest.mark.parametrize("value", [
    "expired", "invalid", "pending", "source_changed", "reauth_required", "disabled", "absent",
])
def test_ssr_denial_never_reuses_url_account_before_first_get_returns(denial_wire, monkeypatch, value):
    wire = denial_wire
    page = wire.page
    data = two_sources()
    if value in ("expired", "invalid", "pending"):
        data["account"]["status"] = value
    elif value == "disabled":
        data["providers"]["codex"]["enabled"] = False
    elif value == "absent":
        data["account"] = None
    else:
        data["state"] = value
    monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: data)
    page.goto("http://tokenbi.test/dashboard?account_id=A")
    assert_revoked(page, "codex")
    assert wire.calls == [["GET", "/api/v1/dashboard?swr=1", None]]
    wire.start("POST")
    assert wire.calls == [["GET", "/api/v1/dashboard?swr=1", None],
                          ["POST", "/api/v1/dashboard/refresh?async_mode=1", None]]
    assert page.locator("body").get_attribute("data-account-access") == "denied"
    wire.reply(data)
    wire.reply(two_sources(), index=0)
    assert_revoked(page, "codex")
    wire.send(data)
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard", None]


def test_non_string_state_cannot_interrupt_identity_withdrawal_or_polling(wire):
    page = wire.page
    wire.reply(two_sources())
    for i, state in enumerate([{"toString": None, "valueOf": None}, {}, ["ready"]]):
        bad = {"account": None, "state": state, "metrics": [], "providers": {"codex": {"state": state}}}
        wire.send(bad, method="GET" if i == 0 else "POST")
        assert_revoked(page, "codex")
        assert page.locator("[data-refresh-link]").get_attribute("aria-busy") != "true"
        n = len(wire.calls)
        page.clock.run_for(14999)
        assert len(wire.calls) == n
        assert_revoked(page, "codex")
        page.clock.run_for(1)
        assert len(wire.calls) == n + 1 and wire.calls[-1] == ["GET", "/api/v1/dashboard", None]
        wire.reply(two_sources())
        assert page.locator("[data-metric-card] .row-pct").inner_text() == "82%"
    # Exercise a non-JSON Fetch object with no prototype, and an own throwing toString.
    if page.evaluate("typeof fetch === 'function'"):
        for state in ["Object.create(null)", "{toString(){throw Error('must not coerce state')}}"]:
            wire.start()
            page.evaluate("wire[wire.length-1].resolve({status:200,data:{account:null,state:" + state + "}})")
            assert_revoked(page, "codex")
            page.clock.run_for(15000)
            wire.reply(two_sources())


def test_no_window_account_still_owns_completed_running_and_skipped_attempts(wire):
    page = wire.page
    empty = dict(two_sources(), metrics=[])
    wire.reply(empty)
    for stage in ("running", "success", "backoff"):
        a = dict(two_sources(), metrics=[{"metric_type": "daily", "remaining_pct": 67}])
        wire.send(a)
        codex, ag = a["providers"].values()
        codex.update(attempt_id="ca", attempt_status="running", syncing=True)
        ag.update(attempt_id="ag", attempt_status="running", syncing=True)
        requests = {"codex": {"status": "started", "attempt_id": "ca"},
                    "antigravity": {"status": "joined", "attempt_id": "ag"}}
        if stage == "backoff":
            requests["codex"] = {"status": "backoff"}
            codex.update(syncing=False, attempt_status=None)
        wire.send(dict(a, refresh_requests=requests), "POST")
        assert wire.calls[-1] == ["POST", "/api/v1/dashboard/refresh?async_mode=1&account_id=A", None]
        if stage == "success":
            codex.update(attempt_status="success", syncing=False)
            wire.send(a)
        assert not page.locator("[data-metric-card], [data-reset-credits], body[data-dashboard-account-id]").count()
        assert "fixtureA" not in page.locator("body").evaluate("el=>el.outerHTML")
        page.evaluate("""() => {
          window.notices=[];
          if (window.noticeObserver) noticeObserver.disconnect();
          window.noticeObserver = new MutationObserver(rs=>rs.forEach(r=>r.addedNodes.forEach(n=>notices.push(n.textContent))));
          noticeObserver.observe(document.querySelector('[data-toast]'),{childList:true});
        }""")
        b = two_sources("B")
        b["providers"]["codex"].update(attempt_id="ca", attempt_status="success")
        b["providers"]["antigravity"].update(ag)
        wire.send(b, tag='"B"')
        assert page.locator("body").get_attribute("data-dashboard-account-id") == "B"
        b["providers"]["antigravity"].update(syncing=False, attempt_status="success")
        wire.send(b, tag='"B2"')
        wire.send(status=304, tag='"B2"')
        assert page.evaluate("notices.filter(Boolean)") == ["Antigravity 已更新"]
        assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=B", '"B2"']


def test_same_account_sync_can_finish_when_its_first_window_appears(wire):
    page = wire.page
    data = dict(two_sources(), metrics=[], reset_credits=None)
    codex = data["providers"]["codex"]
    wire.reply(data)
    codex.update(attempt_id="same", attempt_status="running", syncing=True)
    wire.send(dict(data, refresh_requests={"codex": {"status": "joined", "attempt_id": "same"}}), "POST")
    wire.send(data, tag='"no-windows"')
    wire.send(status=304, tag='"no-windows"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"no-windows"']
    assert not page.locator("body[data-dashboard-account-id], [data-metric-card]").count()
    assert page.locator("[data-toast]").text_content() == "正在同步，请稍候"
    codex.update(attempt_status="success", syncing=False)
    wire.send(dict(data, metrics=two_sources()["metrics"]))
    assert page.locator("body").get_attribute("data-dashboard-account-id") == "A"
    assert page.locator("[data-toast]").text_content() == "额度已更新"


def test_reset_watermark_survives_malformed_same_account_snapshots(wire):
    page = wire.page
    first = two_sources()
    first["reset_credits"] = {"available_count": 2, "expires_at": [
        "2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"], "details_updated_at": "2026-12-31T00:00:00Z"}
    root = page.locator("[data-reset-credits]")
    wire.reply(first)
    page.evaluate("window.t0=wall")
    for bad in ["missing", 42, [], {}, {"available_count": -1}, {"available_count": True},
                {"available_count": "2"}, {"available_count": 1.5}, {"available_count": 2, "expires_at": "bad"},
                {"available_count": 2, "expires_at": {}}, {"available_count": 2, "details_updated_at": []}]:
        assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
        page.evaluate("wall=t0+91000")
        page.clock.run_for(1100)
        assert not root.count()
        damaged = two_sources()
        if bad == "missing":
            del damaged["reset_credits"]
        else:
            damaged["reset_credits"] = bad
        wire.send(damaged, tag='"malformed"')
        assert not root.count()
        page.evaluate("wall=t0")
        wire.send(status=304, tag='"malformed"')
        assert wire.calls[-1][-1] == '"malformed"'
        wire.send(first)
        page.clock.run_for(1100)
        assert not root.count(), bad
        wire.send(dict(first, reset_credits=None))
        wire.send(first)
    # A broken container hides the summary. Broken elements only make their own times unknown.
    wire.send(dict(first, reset_credits={"available_count": 2, "expires_at": False}))
    page.clock.run_for(1100)
    assert not root.count()
    wire.send(dict(first, reset_credits={"available_count": 2, "expires_at": [False, {}]}))
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
    assert root.locator(".card-resets-times").inner_text() == "到期时间暂未同步"
    wire.send(first)
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
    page.evaluate("wall=t0+91000")
    page.clock.run_for(1100)
    wire.send(dict(first, reset_credits={"available_count": 0}))
    page.evaluate("wall=t0")
    wire.send(first)
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"


@pytest.mark.parametrize("dates", [
    ["2027-01-01T00:03:00Z", None], ["2027-01-01T00:03:00Z"],
], ids=["explicit-null", "short-list"])
def test_new_mixed_reset_version_is_not_capped_by_spent_version(wire, dates):
    page = wire.page
    data = two_sources()
    credits = data["reset_credits"] = {
        "available_count": 2, "expires_at": ["2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"],
        "details_updated_at": "2026-12-31T23:59:00Z",
    }
    wire.reply(data)
    root = page.locator("[data-reset-credits]")
    count = root.locator(".card-resets-count")
    assert count.inner_text() == "重置 ×2"
    page.evaluate("window.t0=wall; wall=t0+91000")
    page.clock.run_for(1100)
    assert not root.count()

    # The total is still two. The new version has one future time and one legitimate unknown.
    credits.update(expires_at=dates, details_updated_at="2027-01-01T00:01:31Z")
    wire.send(data, tag='"mixed"')
    assert root.count() and count.inner_text() == "重置 ×2"
    assert "部分" in root.locator(".card-resets-times").inner_text()
    assert "1 次到期时间暂未同步" in root.get_attribute("title")
    wire.send(status=304, tag='"mixed"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"mixed"']
    assert count.inner_text() == "重置 ×2"

    # An omitted slot and a null slot are the same unknown, even after a rollback.
    page.evaluate("wall=t0+181000")
    page.clock.run_for(1100)
    assert count.inner_text() == "重置 ×1"
    page.evaluate("wall=t0")
    credits["expires_at"] = [None, dates[0]] if len(dates) == 1 else [dates[0]]
    wire.send(data)
    assert count.inner_text() == "重置 ×1"
    wire.send(status=304)
    assert count.inner_text() == "重置 ×1"
    # Bad input cannot revive a spent item or erase the legitimate unknown from the trusted cap.
    wire.send(dict(data, reset_credits=dict(credits, expires_at=["not-a-date", None])))
    assert count.inner_text() == "重置 ×1"
    wire.send(data)
    assert count.inner_text() == "重置 ×1"
    # A real update to the same mixed list also starts a fresh version.
    credits["details_updated_at"] = "2027-01-01T00:02:00Z"
    wire.send(data)
    assert count.inner_text() == "重置 ×2"


@pytest.mark.parametrize("initial", [
    {"expires_at": []}, {"expires_at": None}, {}, {"expires_at": [None]},
], ids=["empty", "null", "omitted", "null-item"])
def test_unknown_reset_version_yields_to_new_complete_details_after_rollback(wire, initial):
    page = wire.page
    data = two_sources()
    data["reset_credits"] = dict(initial, available_count=1)
    wire.reply(data)
    root = page.locator("[data-reset-credits]")
    assert root.locator(".card-resets-count").inner_text() == "重置 ×1"
    assert root.locator(".card-resets-times").inner_text() == "到期时间暂未同步"
    page.evaluate("window.t0=wall; wall=t0+91000")
    page.clock.run_for(1100)
    page.evaluate("wall=t0")
    data["reset_credits"] = {"available_count": 2, "expires_at": [
        "2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"]}
    wire.send(data, tag='"new"')
    assert root.count() and root.locator(".card-resets-count").inner_text() == "重置 ×2"
    assert "未同步" not in root.get_attribute("title")
    wire.send(status=304, tag='"new"')
    assert wire.calls[-1][-1] == '"new"'
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
    page.evaluate("wall=t0+91000")
    page.clock.run_for(1100)
    assert not root.count()
    # A count-only version also supersedes the old one, without a timestamp bump.
    data["reset_credits"] = dict(initial, available_count=2)
    wire.send(data)
    assert root.count() and root.locator(".card-resets-count").inner_text() == "重置 ×2"
    assert root.locator(".card-resets-times").inner_text() == "到期时间暂未同步"


def assert_reset_summary(page, future, unknown):
    """Check all displayed times in the browser's timezone, preserving duplicates."""
    root = page.locator("[data-reset-credits]")
    if not future and not unknown:
        assert not root.count()
        return
    count = f"重置 ×{len(future) + unknown}"
    assert root.count() and root.locator(".card-resets-count").inner_text() == count
    times = page.evaluate("""stamps => stamps.map(stamp => {
      const d = new Date(stamp);
      return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0,19).replace("T"," ");
    })""", future)
    details = [f"{stamp} 到期" for stamp in times]
    if unknown:
        details.append(f"{unknown} 次到期时间暂未同步")
    title = root.get_attribute("title")
    assert title == root.get_attribute("aria-label")
    assert title.split(" · ")[0] == count and title.split(" · ")[2:] == details
    if future and unknown:
        assert "部分" in root.locator(".card-resets-times").inner_text()


@pytest.mark.parametrize("suspend_first", [False, True], ids=["visible", "suspended"])
def test_damaged_reset_clock_without_seed_survives_rollback(wire, suspend_first):
    page = wire.page
    data = two_sources()
    soon = "2027-01-01T00:00:30Z"
    data["reset_credits"] = {"available_count": 2, "expires_at": [soon, "2027-02-29T12:00:00Z"]}
    broken = dict(data, reset_credits={"available_count": 2, "expires_at": {}})
    assert not page.locator("[data-reset-seed], [data-reset-credits]").count()
    wire.reply(data, tag='"first"')
    assert_reset_summary(page, [soon], 1)
    if suspend_first:
        wire.send(broken, tag='"broken"')
        assert_reset_summary(page, [], 0)
    page.evaluate("window.t0=wall; wall=t0+40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [], 0 if suspend_first else 1)
    page.evaluate("wall=t0")
    tag = '"broken"' if suspend_first else '"first"'
    wire.send(status=304, tag=tag)
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", tag]
    assert_reset_summary(page, [], 0 if suspend_first else 1)
    wire.send(data)
    assert_reset_summary(page, [], 1)

    # A broken container suspends rendering, even across another clock rollback.
    page.evaluate("wall=t0+20000")
    wire.send(broken, tag='"broken"')
    assert_reset_summary(page, [], 0)
    page.evaluate("wall=t0")
    data["reset_credits"]["expires_at"].reverse()
    wire.send(data, tag='"restored"')
    assert_reset_summary(page, [], 1)
    wire.send(status=304, tag='"restored"')
    assert wire.calls[-1][-1] == '"restored"'
    assert_reset_summary(page, [], 1)


@pytest.mark.parametrize("revision", ["expanded", "newer", "first-timestamp"])
def test_damaged_reset_clock_after_rollback_is_independent_of_spent_version(wire, revision):
    page = wire.page
    data = two_sources()
    soon = "2027-01-01T00:00:30Z"
    future = ["2027-01-01T00:03:00Z", "2027-01-01T00:04:00Z"]
    original = [soon] if revision == "expanded" else [soon] * 3
    first = data["reset_credits"] = {"available_count": len(original), "expires_at": original}
    damaged = {"available_count": 3, "expires_at": future + ["2027-02-29T12:00:00Z"]}
    if revision == "newer":
        first["details_updated_at"] = "2026-12-31T23:58:00Z"
    if revision != "expanded":
        damaged["details_updated_at"] = "2026-12-31T23:59:00Z"
    wire.reply(data)
    assert_reset_summary(page, original, 0)
    page.evaluate("window.t0=wall; wall=t0+250000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [], 0)
    page.evaluate("wall=t0")
    newer = dict(data, reset_credits=damaged)
    wire.send(newer, tag='"v2"')
    assert_reset_summary(page, future, 1)
    wire.send(status=304, tag='"v2"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"v2"']
    assert_reset_summary(page, future, 1)

    page.evaluate("wall=t0+200000")
    page.clock.run_for(1100)
    assert_reset_summary(page, future[1:], 1)
    page.evaluate("wall=t0")
    wire.send(status=304, tag='"v2"')
    assert wire.calls[-1][-1] == '"v2"'
    assert_reset_summary(page, future[1:], 1)
    wire.send(data, tag='"v1"')
    assert_reset_summary(page, [], 0)
    # Replaying the existing trusted version did not start a new damaged clock either.
    wire.send(newer)
    assert_reset_summary(page, future[1:], 1)


@pytest.mark.parametrize("boundary", ["null", "zero", "revoked", "switched", "trusted"])
def test_damaged_reset_clock_clears_at_identity_and_snapshot_boundaries(wire, boundary):
    page = wire.page
    data = two_sources()
    soon = "2027-01-01T00:00:30Z"
    data["reset_credits"] = {"available_count": 2, "expires_at": [soon, {}]}
    wire.reply(data)
    assert_reset_summary(page, [soon], 1)
    page.evaluate("window.t0=wall; wall=t0+40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [], 1)
    page.evaluate("wall=t0")
    if boundary == "switched":
        data = dict(two_sources("B"), reset_credits=data["reset_credits"])
    elif boundary == "trusted":
        wire.send(dict(data, reset_credits={"available_count": 1, "expires_at": [soon]}))
        assert_reset_summary(page, [soon], 0)
    else:
        if boundary == "revoked":
            wire.send({"account": {"status": "expired"}})
        else:
            wire.send(dict(data, reset_credits=None if boundary == "null" else {"available_count": 0}))
        assert_reset_summary(page, [], 0)
    wire.send(data)
    assert_reset_summary(page, [soon], 1)


def test_damaged_reset_inherits_version_floor_until_strict_update(wire):
    page = wire.page
    data = two_sources()
    soon, later = "2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"
    version = "2026-12-31T23:58:00Z"
    data["reset_credits"] = {"available_count": 2, "expires_at": [soon, later], "details_updated_at": version}
    wire.reply(data)
    assert_reset_summary(page, [soon, later], 0)
    page.evaluate("wall+=40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [later], 0)

    damaged = {"available_count": 2, "expires_at": ["2027-02-29T12:00:00Z", later]}
    wire.send(dict(data, reset_credits=damaged))
    assert_reset_summary(page, [later], 0)
    for stamp in ("2026-12-31T23:57:00Z", version, None):
        wire.send(dict(data, reset_credits=dict(damaged, details_updated_at=stamp)))
        assert_reset_summary(page, [later], 0)
    newer = dict(damaged, details_updated_at="2026-12-31T23:59:00Z")
    wire.send(dict(data, reset_credits=newer), tag='"updated"')
    assert_reset_summary(page, [later], 1)
    wire.send(status=304, tag='"updated"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"updated"']
    assert_reset_summary(page, [later], 1)
    wire.send(data)
    assert_reset_summary(page, [later], 0)


@pytest.mark.parametrize("version", [None, "2026-12-31T23:58:00Z"], ids=["missing", "same"])
def test_damaged_reset_clock_survives_changed_malformed_count(wire, version):
    page = wire.page
    data = two_sources()
    soon, bad = "2027-01-01T00:00:30Z", "2027-02-29T12:00:00Z"
    credits = data["reset_credits"] = {"available_count": 3, "expires_at": [soon, bad, None]}
    if version is not None:
        credits["details_updated_at"] = version
    assert not page.locator("[data-reset-seed], [data-reset-credits]").count()
    wire.reply(data)
    assert_reset_summary(page, [soon], 2)
    page.evaluate("window.t0=wall; wall=t0+40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [], 2)
    page.evaluate("wall=t0")
    credits["expires_at"] = [soon, bad, bad]
    wire.send(data, tag='"two-bad"')
    assert_reset_summary(page, [], 2)
    wire.send(status=304, tag='"two-bad"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"two-bad"']
    assert_reset_summary(page, [], 2)
    credits["expires_at"] = [None, {}, soon]
    wire.send(data)
    assert_reset_summary(page, [], 2)


def test_damaged_reset_uses_current_malformed_count_for_expired_slots(wire):
    page = wire.page
    data = two_sources()
    soon, later = "2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"
    data["reset_credits"] = {"available_count": 3, "expires_at": [soon, soon, later]}
    wire.reply(data)
    page.evaluate("wall+=40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [later], 0)
    # The same normalized key can have either one or two damaged slots.
    for last, unknown in [(None, 1), ({}, 0), (None, 1)]:
        damaged = {"available_count": 3, "expires_at": [later, "invalid", last]}
        wire.send(dict(data, reset_credits=damaged))
        assert_reset_summary(page, [later], unknown)


@pytest.mark.parametrize("spent", [False, True], ids=["fixed-clock", "spent"])
def test_damaged_reset_expansion_keeps_both_future_times_and_unknown(wire, spent):
    page = wire.page
    data = two_sources()
    future = ["2027-01-01T00:03:00Z", "2027-01-01T00:04:00Z"]
    first = "2027-01-01T00:00:30Z" if spent else future[0]
    data["reset_credits"] = {"available_count": 1, "expires_at": [first]}
    wire.reply(data)
    assert_reset_summary(page, [first], 0)
    if spent:
        page.evaluate("wall += 40000")
        page.clock.run_for(1100)
        assert_reset_summary(page, [], 0)
    expanded = {"available_count": 3, "expires_at": future + ["2027-02-29T12:00:00Z"]}
    wire.send(dict(data, reset_credits=expanded), tag='"expanded"')
    assert_reset_summary(page, future, 1)
    wire.send(status=304, tag='"expanded"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"expanded"']
    assert_reset_summary(page, future, 1)


@pytest.mark.parametrize("original, damaged, future, unknown", [
    ([30, 90], ["bad", 90], [90], 0),
    ([30, 90], [30, "bad"], [], 1),
    ([30, 30, 90], [30, "bad", 90], [90], 0),
    ([30, 30, 90], ["bad", None, 90], [90], 1),
    ([30, 30, 90], ["bad", 90], [90], 1),
    ([30, 30], [90, "bad"], [90], 0),
    ([30, 90, 180], [35, "bad", 180], [180], 0),
    ([30, 30, 90, 90], [30, 90, "bad", 30], [90], 1),
], ids=["lost-expired", "retained-expired", "duplicate-expiry", "legal-null", "implicit-unknown",
        "future-survives", "different-expired-time", "duplicates-retained"])
def test_damaged_reset_deducts_only_missing_expired_slots(wire, original, damaged, future, unknown):
    def times(items):
        return [(datetime(2027, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=s)).isoformat()
                if isinstance(s, int) else s for s in items]

    page = wire.page
    data = two_sources()
    credits = data["reset_credits"] = {"available_count": len(original), "expires_at": times(original)}
    wire.reply(data)
    page.evaluate("window.t0=wall; wall=t0+40000")
    page.clock.run_for(1100)
    remaining = times([s for s in original if s > 40])
    assert_reset_summary(page, remaining, 0)
    wire.send(dict(data, reset_credits=dict(credits, expires_at=times(damaged))), tag='"partial"')
    assert_reset_summary(page, times(future), unknown)
    page.evaluate("wall=t0")
    wire.send(status=304, tag='"partial"')
    assert wire.calls[-1][-1] == '"partial"'
    assert_reset_summary(page, times(future), unknown)
    wire.send(data)
    assert_reset_summary(page, remaining, 0)


def test_damaged_reset_rechecks_expiry_and_revision_without_carrying_a_limit(wire):
    page = wire.page
    data = two_sources()
    later = "2027-01-01T00:01:30Z"
    credits = data["reset_credits"] = {
        "available_count": 2, "expires_at": ["2027-01-01T00:00:30Z", later],
        "details_updated_at": "2026-12-31T23:58:00Z",
    }
    wire.reply(data)
    partial = dict(credits, expires_at=[{}, later])
    wire.send(dict(data, reset_credits=partial))
    assert_reset_summary(page, [later], 1)
    page.evaluate("window.t0=wall; wall=t0+40000")
    page.clock.run_for(1100)
    assert_reset_summary(page, [later], 0)
    # Only the version changed. A newer packet bypasses the deduction without becoming trusted.
    newer = dict(partial, details_updated_at="2026-12-31T23:59:00Z")
    wire.send(dict(data, reset_credits=newer), tag='"newer"')
    assert_reset_summary(page, [later], 1)
    page.evaluate("wall=t0")
    wire.send(status=304, tag='"newer"')
    assert wire.calls[-1][-1] == '"newer"'
    assert_reset_summary(page, [later], 1)
    # Older metadata alone cannot change the independent clock back into an inherited one.
    wire.send(dict(data, reset_credits=partial))
    assert_reset_summary(page, [later], 1)
    # Changing the damaged list at the trusted revision restores the original expiry evidence.
    wire.send(dict(data, reset_credits=dict(partial, expires_at=[{}, {}])))
    assert_reset_summary(page, [], 1)
    wire.send(dict(data, reset_credits=partial))
    assert_reset_summary(page, [later], 0)
    wire.send(data)
    assert_reset_summary(page, [later], 0)


@pytest.mark.parametrize("invalid", [
    "2027-02-29T12:00:00Z", {"bad": "date"}, "2027-01-01T00:01:30",
], ids=["calendar", "object", "no-zone"])
def test_damaged_expiry_cannot_rebase_spent_resets_on_rollback(wire, invalid):
    page = wire.page
    data = two_sources()
    credits = data["reset_credits"] = {
        "available_count": 2, "expires_at": ["2027-01-01T00:00:30Z", "2027-01-01T00:01:30Z"],
        "details_updated_at": "2026-12-31T00:00:00Z",
    }
    root = page.locator("[data-reset-credits]")
    wire.reply(data)
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
    page.evaluate("window.t0=wall; wall=t0+91000")
    page.clock.run_for(1100)
    assert not root.count()
    damaged = dict(credits, expires_at=[credits["expires_at"][0], invalid])
    wire.send(dict(data, reset_credits=damaged), tag='"damaged"')
    assert not root.count()
    page.evaluate("wall=t0")
    wire.send(status=304, tag='"damaged"')
    assert wire.calls[-1] == ["GET", "/api/v1/dashboard?account_id=A", '"damaged"']
    assert not root.count()
    wire.send(data, tag='"restored"')
    page.clock.run_for(1100)
    assert not root.count()
    # A newer damaged packet can show its own count but cannot replace the last trusted version.
    damaged.update(expires_at=[invalid, invalid])
    wire.send(dict(data, reset_credits=damaged))
    assert not root.count()
    damaged.update(details_updated_at="2026-12-31T02:00:00Z")
    wire.send(dict(data, reset_credits=damaged), tag='"new-damaged"')
    assert_reset_summary(page, [], 2)
    wire.send(status=304, tag='"new-damaged"')
    assert wire.calls[-1][-1] == '"new-damaged"'
    assert_reset_summary(page, [], 2)
    wire.send(data)
    assert not root.count()
    credits["details_updated_at"] = "2026-12-31T01:00:00Z"
    wire.send(data)
    assert root.locator(".card-resets-count").inner_text() == "重置 ×2"


def test_mixed_expiry_ssr_takeover_keeps_unknown_item_and_monotone_clock(wire, monkeypatch):
    page = wire.page
    data = two_sources()
    credits = data["reset_credits"] = {
        "available_count": 2, "expires_at": ["2027-01-01T00:00:30Z", {"bad": "never-render-this"}],
    }
    monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: data)
    page.goto("http://tokenbi.test/dashboard?account_id=A")
    page.evaluate("window.seedNode=document.querySelector('[data-reset-credits]'); window.t0=wall")
    root = page.locator("[data-reset-credits]")
    for stage in ("ssr", "first", "repeat"):
        if stage == "first":
            wire.reply(data)
        elif stage == "repeat":
            wire.send(data)
        assert page.evaluate("seedNode && seedNode.isConnected && seedNode===document.querySelector('[data-reset-credits]')")
        assert root.locator(".card-resets-count").inner_text() == "重置 ×2"
        assert "部分" in root.locator(".card-resets-times").inner_text()
        assert "1 次到期时间暂未同步" in root.get_attribute("title")
        assert "never-render-this" not in page.locator("body").evaluate("el=>el.outerHTML")
    page.evaluate("wall=t0+31000")
    page.clock.run_for(1100)
    assert root.locator(".card-resets-count").inner_text() == "重置 ×1"
    page.evaluate("wall=t0")
    wire.send(status=304)
    assert wire.calls[-1][-1] == '"A"'
    assert root.locator(".card-resets-count").inner_text() == "重置 ×1"
    wire.send(data)
    assert root.locator(".card-resets-times").inner_text() == "到期时间暂未同步"
    assert root.locator(".card-resets-count").inner_text() == "重置 ×1"
    # The only known item has already expired. Losing its date cannot turn it into a new credit.
    credits["expires_at"][0] = "2027-02-29T12:00:00Z"
    wire.send(data, tag='"all-unknown"')
    assert root.locator(".card-resets-count").inner_text() == "重置 ×1"
    wire.send(status=304, tag='"all-unknown"')
    assert "1 次到期时间暂未同步" in root.get_attribute("title")


@pytest.mark.parametrize("state,hint", [("reauth_required", "登录"), ("source_changed", "确认账号")])
def test_blocked_sync_keeps_ssr_grid_and_card_until_it_stops(wire, monkeypatch, state, hint):
    page = wire.page
    data = two_sources()
    data["state"] = state
    del data["providers"]["antigravity"]
    codex = data["providers"]["codex"]
    codex.update(state=state, syncing=True)
    monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: data)
    page.goto("http://tokenbi.test/dashboard?account_id=A")
    page.evaluate("""() => {
      window.startGrid = document.querySelector('[data-provider-grid]');
      window.startCard = startGrid.querySelector('[data-provider-card=codex]');
      window.removedFrames = 0;
      new MutationObserver(records => {
        for (const r of records) for (const el of r.removedNodes) {
          if (el === startGrid || el === startCard) removedFrames++;
        }
      }).observe(document.querySelector('.main'), {childList:true, subtree:true});
    }""")
    for phase in ("ssr", "first", "repeat", "304"):
        if phase == "first":
            wire.reply(data)
        elif phase != "ssr":
            n = len(wire.calls)
            page.clock.run_for(1200)
            assert len(wire.calls) == n + 1 and wire.calls[-1] == ["GET", "/api/v1/dashboard", '"A"']
            if phase == "repeat":
                wire.reply(data)
            else:
                wire.reply(status=304)
        assert page.evaluate("""() => !removedFrames && startGrid === document.querySelector('[data-provider-grid]')
            && startCard === document.querySelector('[data-provider-card=codex]')"""), phase
        assert hint in page.locator(".provider-empty-inline").inner_text()
        assert page.locator("[data-provider-badge=codex].syncing").inner_text() == "更新中…"
        assert page.locator("[data-provider-tag=codex]").text_content() == "未连接"
        assert not page.locator("[data-metric-key], [data-reset-credits], [data-empty-state]").count()
    codex["syncing"] = False
    wire.send(data)
    assert not page.locator("[data-provider-grid]").count()
    assert hint in page.locator("[data-empty-state]").inner_text()


def test_ag_only_withdrawal_preserves_prior_codex_guidance(wire, monkeypatch):
    page = wire.page
    for state, instruction in (("source_changed", "确认账号"), ("reauth_required", "登录")):
        denied = dict(two_sources(), state=state)
        for initial in ("ssr", "api"):
            if initial == "ssr":
                monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: denied)
                page.goto("http://tokenbi.test/dashboard?account_id=A")
            else:
                wire.send(denied)
            hint = page.locator("[data-provider-body=codex] .provider-empty-inline").inner_text()
            assert instruction in hint
            if initial == "api":
                wire.start()
            wire.reply({"providers": {"antigravity": {"enabled": False}}})
            assert not page.locator("[data-provider-grid]").count()
            assert page.locator("[data-empty-state] span").inner_text() == hint
            assert "未连接" not in page.locator("[data-empty-state]").inner_text()


def test_withdrawal_only_retains_safe_antigravity_hints(wire):
    page = wire.page
    data = two_sources()
    ag = data["providers"]["antigravity"]
    ag.update(groups=[{"metrics": [{"metric_type": "other"}]}])
    wire.reply(data)
    hint = page.locator("[data-provider-body=antigravity] .provider-empty-inline")
    assert hint.inner_text() == "暂无可展示的 5h / 7d 额度"
    wire.send({"state": "source_changed"})
    assert hint.inner_text() == "暂无可展示的 5h / 7d 额度"
    ag.update(groups=[], message="other**** 上次同步提示")
    wire.send(data)
    assert "other****" in hint.inner_text()
    wire.send({"providers": {"antigravity": {"enabled": True, "state": "source_changed"}}})
    assert hint.inner_text() == "等待同步 Antigravity 额度"
    assert "other****" not in page.locator("body").evaluate("node=>node.outerHTML")


def test_ssr_and_live_window_and_last_sync_use_the_same_strict_dates(wire, monkeypatch):
    page = wire.page
    for stamp, valid in [
        ("2027-02-29T12:00:00Z", False), ("2028-02-30T12:00:00Z", False),
        ("2028-02-29T12:00:00", False), ("2028-02-29T12:00:00.123456+08:00", True),
        ("2028-02-29T12:00:00-03:30", True),
    ]:
        data = two_sources()
        data["metrics"][0]["reset_at"] = stamp
        data["summary"]["last_success_at"] = stamp
        monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: data)
        page.goto("http://tokenbi.test/dashboard?account_id=A")
        last = page.locator("[data-last-sync]")
        clock = page.locator("[data-metric-card] .row-countdown")
        for stage in ("ssr", "first", "304"):
            if stage == "first":
                wire.reply(data)
            elif stage == "304":
                wire.send(status=304)
            page.clock.run_for(1000)
            assert last.get_attribute("data-updated-at") == (stamp if valid else None)
            assert clock.get_attribute("data-reset-at") == (stamp if valid else None)
            if valid:
                expected = page.evaluate("""stamp => {
                  const d = new Date(stamp), pad = n => String(n).padStart(2,'0');
                  return '预计 '+(d.getMonth()+1)+'月'+d.getDate()+'日 '+pad(d.getHours())+':'+pad(d.getMinutes())+' 重置';
                }""", stamp)
                assert clock.get_attribute("title") == expected
            else:
                assert not clock.get_attribute("title") and not clock.text_content()
                assert last.text_content() == "等待首次同步"
        # A malformed pre-existing DOM attribute must also fail closed on the next tick.
        last.evaluate("node=>node.setAttribute('data-updated-at','2028-02-30T12:00:00Z')")
        page.clock.run_for(1100)
        assert not last.get_attribute("data-updated-at") and last.text_content() == "等待首次同步"
