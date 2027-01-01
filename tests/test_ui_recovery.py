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
