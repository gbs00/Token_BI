from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def page(app):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip("本地 Chromium 未安装，需单独执行浏览器回归")
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 568, "height": 320})
        client = TestClient(app, base_url="http://tokenbi.test")
        page.set_default_timeout(5000)
        def serve(route):
            if urlsplit(route.request.url).hostname != "tokenbi.test":
                route.abort()
                return
            path = urlsplit(route.request.url).path
            response = client.get(path)
            route.fulfill(body=response.content, status=response.status_code,
                          content_type=response.headers.get("content-type", "text/plain"))
        page.route("**/*", serve)
        page.clock.install()
        yield page
        browser.close()


def dashboard_payload(state="ready"):
    return {
        "account": {"account_id": "acc_test", "masked_email": "user****@example.com"},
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
          const provider = { syncing: pending, availability: pending ? %s : "available", groups: [] };
          const payload = { state: "empty", metrics: [], providers: { [source]: provider } };
          if (!pending) {
            const metric = { metric_type: "weekly", label: "周额度", remaining_pct: 67 };
            provider.state = "ready";
            provider.groups = [{ metrics: [metric] }];
            if (source === "codex") {
              payload.state = "ready";
              payload.account = { masked_email: "demo****@example.com" };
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
            codex: { state:'ready', syncing:true, attempt_id:'c', attempt_status:'running' },
            antigravity: { state:'ready', syncing:true, attempt_id:'a', attempt_status:'running', groups:[] }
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
      const data = {state:'ready', metrics:rows, providers:{
        codex:{syncing:true},
        antigravity:{availability:'available', state:'stale', syncing:true, groups:[{metrics:rows}]}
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
