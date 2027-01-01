"""Rendered viewport checks using isolated backend fixtures, never real accounts."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=["chromium", "webkit"])
def layout_page(app, request):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        engine = getattr(runtime, request.param)
        if not Path(engine.executable_path).exists():
            pytest.skip(f"{request.param} not installed")
        browser = engine.launch(headless=True)
        page = browser.new_page(viewport={"width": 568, "height": 320}, reduced_motion="reduce")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        client = TestClient(app, base_url="http://tokenbi.test")

        def serve(route):
            response = client.get(urlsplit(route.request.url).path)
            route.fulfill(
                body=response.content,
                status=response.status_code,
                content_type=response.headers.get("content-type", "text/plain"),
            )

        page.route("http://tokenbi.test/**", serve)
        page.add_init_script("""window.payload = {
          state:'ready', message:null, account:{masked_email:'demo****@example.com'},
          summary:{source_type:'oauth',last_success_at:new Date().toISOString()},
          metrics:[{metric_type:'session',remaining_pct:93,reset_at:new Date(Date.now()+7860000).toISOString()},
                   {metric_type:'weekly',remaining_pct:83,reset_at:new Date(Date.now()+565200000).toISOString()}],
          providers:{
            antigravity:{
              provider_id:'antigravity', label:'Antigravity', enabled:true, availability:'available', state:'ready',
              account_label:'demo****@example.com',
              groups:[
                {group_id:'gemini', label:'Gemini', metrics:[
                  {key:'antigravity:gemini:session', metric_type:'session', label:'Gemini · 5h', remaining_pct:97, reset_at:new Date(Date.now()+7920000).toISOString()},
                  {key:'antigravity:gemini:weekly', metric_type:'weekly', label:'Gemini · 7d', remaining_pct:2, reset_at:new Date(Date.now()+32880000).toISOString()}
                ]},
                {group_id:'claude_gpt', label:'Claude/GPT', metrics:[
                  {key:'antigravity:claude_gpt:session', metric_type:'session', label:'Claude/GPT · 5h', remaining_pct:100, reset_at:null},
                  {key:'antigravity:claude_gpt:weekly', metric_type:'weekly', label:'Claude/GPT · 7d', remaining_pct:100, reset_at:null}
                ]}
              ]
            }
          }
        }; window.fetch = () => Promise.resolve(new Response(JSON.stringify(window.payload)));
        """)
        yield page, request.param
        browser.close()
        assert not errors


def wait_layout(page):
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    page.wait_for_function("""() => {
      const viewport = window.visualViewport;
      const expectedHeight = Math.floor(viewport ? viewport.height : innerHeight);
      if ((!viewport || viewport.scale === 1) && Math.abs(document.querySelector('.dashboard-shell').getBoundingClientRect().height - expectedHeight) > 1) return false;
      return document.querySelectorAll('.quota-row').length > 0;
    }""")


def geometry(page):
    return page.evaluate("""() => {
      const box = el => el.getBoundingClientRect();
      const cards = [...document.querySelectorAll('[data-provider-card]')];
      const rows = [...document.querySelectorAll('.quota-row')];
      return {
        width: document.documentElement.scrollWidth,
        height: document.documentElement.scrollHeight,
        cardCount: cards.length,
        cardTops: cards.map(el => box(el).top),
        cardWidths: cards.map(el => box(el).width),
        rowCount: rows.length,
        rowsFit: rows.every(row => {
          const r = box(row);
          const label = box(row.querySelector('.row-label'));
          const track = box(row.querySelector('.row-track'));
          const pct = box(row.querySelector('.row-pct'));
          return label.right <= track.left + 1 && track.right <= pct.left + 1 && pct.right <= r.right + 1;
        })
      };
    }""")


@pytest.mark.parametrize("width,height", [
    (568, 320), (667, 375), (681, 461), (720, 480), (844, 390), (844, 320), (896, 414), (932, 430),
    (1024, 768), (1920, 1080), (320, 568), (390, 844), (430, 932), (768, 1024),
])
@pytest.mark.parametrize("mode", ["single", "dual"])
def test_normal_quota_fits_one_viewport(layout_page, width, height, mode):
    page, engine = layout_page
    page.set_viewport_size({"width": width, "height": height})
    if mode == "single":
        page.add_init_script("window.payload.providers.antigravity.availability = 'not_installed';")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page)
    result = geometry(page)
    assert result["width"] <= width, result
    assert result["height"] <= height + 1, result
    assert result["rowsFit"], result
    if mode == "dual":
        assert result["cardCount"] == 2
        assert result["rowCount"] == 6
        assert (abs(result["cardTops"][0] - result["cardTops"][1]) < 2) == (width > height)
        if width > height:
            assert abs(result["cardWidths"][0] - result["cardWidths"][1]) < 2
    else:
        assert result["cardCount"] == 1
        assert result["rowCount"] == 2
    if os.getenv("TOKEN_BI_VISUAL_QA") == "1" and (width, height) in [(568, 320), (844, 390), (390, 844), (1920, 1080)]:
        output = ROOT / "docs/design-previews/dashboard-qa"
        output.mkdir(exist_ok=True)
        page.screenshot(path=str(output / f"{engine}-{width}x{height}-{mode}.png"))


def test_dashboard_never_displays_preview_and_keeps_expired_quota_while_syncing(layout_page):
    page, _ = layout_page
    page.add_init_script("""
      const agy = window.payload.providers.antigravity;
      Object.assign(agy, {state:'stale', syncing:true, account_label:'past****@example.test',
                          unverified_preview:true, availability:'detecting'});
      agy.groups[0].metrics[0].reset_at = new Date(Date.now()-1000).toISOString();
    """)
    page.goto("http://tokenbi.test/dashboard")
    card = page.locator('[data-provider-card="antigravity"]')
    card.wait_for()
    assert "past****" not in card.text_content() and card.locator(".quota-row").count() == 0
    page.evaluate("payload.providers.antigravity.availability='available'")
    page.locator("[data-refresh-link]").click()
    page.locator('[data-refresh-link][aria-busy="false"]').wait_for()
    assert "past****" not in card.text_content() and card.locator(".quota-row").count() == 0
    page.evaluate("payload.providers.antigravity.unverified_preview=false")
    page.locator("[data-refresh-link]").click()
    card.locator(".quota-row").first.wait_for()
    assert card.locator(".provider-badge.syncing").inner_text() == "上次数据 · 更新中…"
    assert card.locator(".row-countdown").first.inner_text() == "等待更新"
    assert card.locator(".row-pct").first.inner_text() == "97%"
    page.evaluate("payload.providers.antigravity.syncing=false")
    page.locator("[data-refresh-link]").click()
    card.get_by_text("上次记录", exact=True).wait_for()
    assert not card.locator(".provider-badge.syncing").count()
    page.evaluate("payload.providers.antigravity.availability='probe_failed'")
    page.locator("[data-refresh-link]").click()
    card.locator(".quota-row").first.wait_for(state="detached")
    assert "past****" not in card.text_content()


def test_rotation_and_metric_count_changes_reflow_without_fetching_for_resize(layout_page):
    page, _ = layout_page
    page.add_init_script("window.reads=0; window.fetch=()=>{window.reads++; return Promise.resolve(new Response(JSON.stringify(window.payload)));};")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page)
    reads = page.evaluate("window.reads")
    for width, height in [(390, 844), (844, 390), (568, 320)]:
        page.set_viewport_size({"width": width, "height": height})
        wait_layout(page)
        result = geometry(page)
        assert result["height"] <= height + 1, result
        assert result["rowsFit"], result
    assert page.evaluate("window.reads") == reads
    page.evaluate("window.payload.providers.antigravity.availability='disabled';")
    page.locator("[data-refresh-link]").click()
    page.wait_for_function("document.querySelectorAll('[data-provider-card]').length===1")
    wait_layout(page)
    assert geometry(page)["height"] <= 321


def test_legacy_resize_fallback_without_modern_viewport_apis(layout_page):
    page, _ = layout_page
    page.add_init_script("Object.defineProperty(window,'visualViewport',{value:undefined}); window.ResizeObserver=undefined;")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page)
    page.set_viewport_size({"width": 844, "height": 320})
    wait_layout(page)
    assert page.evaluate("document.documentElement.style.getPropertyValue('--viewport-height')") == "320px"
    assert geometry(page)["height"] <= 321


def test_browser_chrome_resize_and_pinch_zoom_are_distinguished(layout_page):
    page, _ = layout_page
    page.set_viewport_size({"width": 844, "height": 390})
    page.add_init_script("window.testViewport=new EventTarget(); Object.assign(testViewport,{height:390,scale:1}); Object.defineProperty(window,'visualViewport',{value:testViewport});")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page)
    page.evaluate("testViewport.height=320; testViewport.dispatchEvent(new Event('resize'))")
    wait_layout(page)
    assert page.locator(".dashboard-shell").bounding_box()["height"] == 320
    page.evaluate("testViewport.scale=2; testViewport.height=160; testViewport.dispatchEvent(new Event('resize'))")
    wait_layout(page)
    assert page.locator(".dashboard-shell").bounding_box()["height"] == 320


def test_long_error_and_tiny_height_scroll_instead_of_clipping(layout_page):
    page, _ = layout_page
    page.set_viewport_size({"width": 568, "height": 220})
    page.add_init_script("window.payload.message='暂时无法连接，请检查网络，稍后将自动重试。'.repeat(8)")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page)
    result = geometry(page)
    assert result["width"] <= 568
    assert result["rowsFit"]
    page.locator(".quota-row").last.scroll_into_view_if_needed()
    assert page.locator(".quota-row").last.bounding_box()["y"] < 220


def test_dark_and_light_landscape_keep_insets_and_critical_dot(layout_page):
    page, engine = layout_page
    page.set_viewport_size({"width": 844, "height": 390})
    for theme in ("light", "dark"):
        page.goto(f"http://tokenbi.test/dashboard?theme={theme}")
        page.add_style_tag(content=".topbar{padding-left:44px;padding-right:44px}.main{padding-left:44px;padding-right:44px;padding-bottom:21px}")
        wait_layout(page)
        result = geometry(page)
        assert result["height"] <= 391 and result["width"] <= 844
        assert result["rowsFit"]
        assert page.locator('.quota-row.tone-critical .row-fill.is-dot').count() == 1
        assert theme in page.locator("html").get_attribute("class")
    if os.getenv("TOKEN_BI_VISUAL_QA") == "1":
        output = ROOT / "docs/design-previews/dashboard-qa"
        output.mkdir(exist_ok=True)
        page.screenshot(path=str(output / f"{engine}-dark-insets.png"))
