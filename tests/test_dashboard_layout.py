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
        page = browser.new_page(viewport={"width": 568, "height": 320}, reduced_motion="reduce",
                                has_touch=True, timezone_id="UTC")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        client = TestClient(app, base_url="http://tokenbi.test")

        def serve(route):
            url = urlsplit(route.request.url)
            if url.scheme != "http" or url.netloc != "tokenbi.test":
                route.abort()
                return
            response = client.get(url.path)
            route.fulfill(
                body=response.content,
                status=response.status_code,
                content_type=response.headers.get("content-type", "text/plain"),
            )

        page.route("**/*", serve)
        page.add_init_script("""window.payload = {
          state:'ready', message:null, account:{status:'active',masked_email:'demo****@example.com'},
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
        };
        window.reads = 0;
        window.fetch = () => { reads++; return Promise.resolve(new Response(JSON.stringify(window.payload))); };
        """)
        yield page, request.param
        browser.close()
        assert not errors


def wait_layout(page, layout=None, count=None):
    page.wait_for_function("""([layout,count]) => {
      const viewport = window.visualViewport;
      const expectedHeight = Math.floor(viewport ? viewport.height : innerHeight);
      if ((!viewport || viewport.scale === 1) && Math.abs(document.querySelector('.dashboard-shell').getBoundingClientRect().height - expectedHeight) > 1) return false;
      const grid = document.querySelector('[data-provider-grid]');
      return grid && (!layout || grid.dataset.layout === layout) &&
        (count == null || +grid.dataset.agCount === count) && document.querySelector('.quota-row');
    }""", arg=[layout, count])
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def geometry(page):
    return page.evaluate("""() => {
      const box = el => el.getBoundingClientRect();
      const all = s => [...document.querySelectorAll(s)];
      const cards = all('[data-provider-card]');
      const rows = all('.quota-row');
      const main = document.querySelector('.main');
      const top = document.querySelector('.topbar-inner');
      const button = document.querySelector('[data-refresh-link]');
      const b = box(button);
      const hit = [[.5,.5],[0,.5],[1,.5],[.5,0],[.5,1]].every(([x,y]) =>
        button.contains(document.elementFromPoint(b.left+1+x*(b.width-2),b.top+1+y*(b.height-2))));
      const spread = values => Math.max(...values)-Math.min(...values);
      const baselines = ['session', 'weekly'].map(type => {
        const slots = all('[data-window-slot="'+type+'"]');
        const points = slots.map(row => {
          const num = row.querySelector('.row-number');
          const probe = document.createElement('i');
          probe.style.cssText = 'display:inline-block;width:0;height:0;vertical-align:baseline';
          num.appendChild(probe);
          const baseline = box(probe).top;
          probe.remove();
          return [box(row).top, box(row.querySelector('.row-label')).top, baseline, box(row.querySelector('.row-track')).top];
        });
        return points[0].map((_,i) => spread(points.map(p=>p[i])));
      });
      const first = rows[0];
      const fill = box(first.querySelector('.row-track'));
      return {
        width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight,
        scroll: main.scrollHeight - main.clientHeight, lastBottom: box(rows[rows.length-1]).bottom,
        cardCount: cards.length, cardTops: cards.map(el=>box(el).top), cardWidths: cards.map(el=>box(el).width),
        rowCount: rows.length, baselines, columns: all('.quota-column').map(el=>box(el).width),
        digits: getComputedStyle(first.querySelector('.row-pct')).fontSize,
        weight: getComputedStyle(first.querySelector('.row-pct')).fontWeight,
        track: [fill.width,fill.height], button:[b.width,b.height,hit],
        clean: all('.quota-group-card').every(el=>getComputedStyle(el).padding==='0px') &&
          all('.provider-head > * + *').every(el=>getComputedStyle(el).marginLeft==='0px'),
        meta: [...top.children].map(el=>box(el).width>0),
        tracks: getComputedStyle(top).gridTemplateColumns.split(" ").length,
        topRow: [...top.children].every(el=>!box(el).width || Math.abs(box(el).top+box(el).height/2-box(top).top-box(top).height/2)<=1),
        wide: box(top).width <= 1040 && box(main).width <= 1040 &&
          all('.info-detail, .last-sync-label, .account-name, [data-refresh-label]').every(el=>box(el).width>0 && box(el).height>0),
        flex: all('.provider-grid, [data-provider-rows="antigravity"]').every(el=>{
          const s=getComputedStyle(el);
          return s.display==='flex' && s.flexDirection==='column' && s.gap==='0px' && s.rowGap==='0px' && s.columnGap==='0px';
        }),
        slotPairs: all('.quota-slots').map(el=>{
          const s=getComputedStyle(el), [left,right]=[...el.children].map(box);
          return s.display==='grid' && s.gridTemplateColumns.split(' ').length===2 &&
            Math.abs(left.top-right.top)<=1 && Math.abs(left.width-right.width)<=1 && left.right<right.left;
        }),
        rowsFit: [main, ...cards, ...rows].every(el=>el.scrollWidth <= el.clientWidth+1) && rows.every(row => {
          const r = box(row);
          const label = box(row.querySelector('.row-label'));
          const clock = box(row.querySelector('.row-countdown'));
          const track = box(row.querySelector('.row-track'));
          const pct = box(row.querySelector('.row-pct'));
          return label.right <= clock.left+1 && Math.max(label.bottom,clock.bottom)<=pct.top+1 &&
            pct.bottom <= track.top+1 && track.bottom <= r.bottom+1 && label.top >= r.top-1 &&
            Math.min(label.left,pct.left,track.left)>=r.left-1 && Math.max(pct.right,track.right,clock.right)<=r.right+1;
        })
      };
    }""")


VIEWPORTS = [
    (568, 320), (667, 375), (681, 461), (720, 480), (844, 390), (844, 320), (896, 414), (932, 430),
    (1024, 768), (1920, 1080), (320, 568), (390, 844), (430, 932), (768, 1024),
]


@pytest.mark.parametrize("width,height", VIEWPORTS)
@pytest.mark.parametrize("mode", ["single", "dual"])
def test_normal_quota_fits_one_viewport(layout_page, width, height, mode):
    page, engine = layout_page
    page.set_viewport_size({"width": width, "height": height})
    if mode == "single":
        page.add_init_script("window.payload.providers.antigravity.availability = 'not_installed';")
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page, "single" if mode == "single" else "triple", 0 if mode == "single" else 2)
    result = geometry(page)
    assert result["clean"] and result["scroll"] <= 1, result
    assert result["lastBottom"] <= height, result
    bw, bh, hit = result["button"]
    assert hit and bw >= (34 if width > height else 36) and bh >= (28 if width > height else 36), result
    if width < height:
        assert result["flex"], result
        assert result["slotPairs"] == [True] * (1 if mode == "single" else 3), result
    if width >= 960 or (width < height and width >= 768):
        assert result["wide"] and all(result["meta"]) and result["tracks"] == 5, result
        assert bh >= 34, result
    else:
        assert result["meta"] == [True, False, False, True, True] and result["tracks"] == 3, result
    assert result["topRow"], result
    if (width, height) == (568, 320):
        assert result["scroll"] == 0 and result["height"] == height, result
    assert result["width"] <= width, result
    assert result["height"] <= height + 1, result
    assert result["rowsFit"], result
    if mode == "dual":
        assert result["cardCount"] == 2
        assert result["rowCount"] == 6
        assert (abs(result["cardTops"][0] - result["cardTops"][1]) < 2) == (width > height)
        if width > height:
            left, right = result["cardWidths"]
            assert abs(2 * left - right) < 2, result
            assert max(result["columns"]) - min(result["columns"]) < 2, result
            assert all(max(row) <= 1 for row in result["baselines"]), result
            if (width, height) == (568, 320):
                assert result["digits"] == "30px" and result["weight"] == "700"
                assert abs(result["track"][0] - 144) <= 2 and result["track"][1] == 7
    else:
        assert result["cardCount"] == 1
        assert result["rowCount"] == 2
    if os.getenv("TOKEN_BI_VISUAL_QA") == "1" and (width, height) in [(568, 320), (844, 390), (390, 844), (1920, 1080)]:
        output = ROOT / "docs/design-previews/dashboard-qa"
        output.mkdir(exist_ok=True)
        page.screenshot(path=str(output / f"{engine}-{width}x{height}-{mode}.png"))


def refresh_button_state(button, wide, busy, stretched):
    label = button.locator("[data-refresh-label]")
    idle, pending = label.locator(".sync-idle"), label.locator(".sync-busy")
    assert (button.get_attribute("aria-busy") == "true") == busy
    assert button.get_attribute("aria-label") == "同步额度"
    assert idle.is_visible() == (wide and not busy)
    assert pending.is_visible() == (wide and busy)
    state = button.evaluate("""b => {
      const box = b.getBoundingClientRect(), icon = b.querySelector('.sync-icon').getBoundingClientRect();
      const label = b.querySelector('[data-refresh-label]'), cells = [...label.children];
      // A grid item stretches to the track. Measure the text itself, including the hidden alternative.
      const text = cells.map(cell => {
        const range = document.createRange();
        range.selectNodeContents(cell);
        return range.getBoundingClientRect();
      });
      return {
        width: box.width, offset: icon.left - box.left,
        visibility: cells.map(cell => getComputedStyle(cell).visibility),
        widths: text.map(r => r.width),
        fits: text.every(r => r.width > 0 && r.left >= icon.right && r.right <= box.right &&
                             r.top >= box.top && r.bottom <= box.bottom)
      };
    }""")
    accessible = label.aria_snapshot()
    if wide:
        shown, hidden = ("同步中…", "同步额度") if busy else ("同步额度", "同步中…")
        assert label.inner_text().strip() == shown
        assert shown in accessible and hidden not in accessible
        assert state["visibility"] == (["hidden", "visible"] if busy else ["visible", "hidden"])
        assert state["fits"], state
        if stretched:
            index = 0 if stretched == "idle" else 1
            assert state["widths"][index] > state["widths"][1 - index] + 5, state
    else:
        assert not accessible and state["widths"] == [0, 0]
    return state["width"], state["offset"]


@pytest.mark.parametrize("width,height,theme,stretched", [
    (width, height, theme, None)
    for width, height in VIEWPORTS + [(520, 320), (960, 540)]
    for theme in ("dark", "light")
] + [
    (width, height, "dark", stretched)
    for width, height in [(960, 540), (1024, 768), (1920, 1080), (768, 1024)]
    for stretched in ("idle", "busy")
])
def test_refresh_button_geometry_and_busy_animation(layout_page, width, height, theme, stretched):
    page, _ = layout_page
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="no-preference")
    page.goto(f"http://tokenbi.test/dashboard?theme={theme}")
    if stretched:
        page.add_style_tag(content=f".sync-label .sync-{stretched} {{ letter-spacing: 4px; }}")
    wait_layout(page, "triple", 2)
    wide = height >= 540 and width >= (960 if width > height else 768)
    compact = not wide and width > height and width >= 520
    button = page.locator("button.sync-button[data-refresh-link]")
    label = button.locator(".sync-label[data-refresh-label]")
    icon = button.locator('.sync-button-inner > .sync-icon[aria-hidden="true"]')
    svg = icon.locator('svg[aria-hidden="true"]')
    bw, bh, hit = geometry(page)["button"]
    assert hit and bh == (28 if compact else 36)
    assert label.is_visible() == wide
    if not wide:
        assert bw == (34 if compact else 36)
    metrics = button.evaluate("""b => {
      const inner = b.querySelector('.sync-button-inner'), icon = inner.querySelector('.sync-icon');
      const svg = icon.querySelector('svg'), label = inner.querySelector('[data-refresh-label]');
      const [box, frame, art, text] = [b,icon,svg,label].map(e=>e.getBoundingClientRect());
      const [bs, frameStyle, ss] = [b,icon,svg].map(e=>getComputedStyle(e));
      const edge = parseFloat(frameStyle.borderTopWidth);
      const ink = svg.getBBox(), scale = svg.getScreenCTM();
      return {
        layout: [bs.webkitAppearance,bs.margin,bs.display,getComputedStyle(inner).display],
        button: [bs.padding,bs.borderTopWidth],
        frame: [frame.width,frame.height,frameStyle.borderTopWidth,frameStyle.borderRadius],
        art: [art.width,art.height],
        drawing: [ink.x,ink.y,ink.width,ink.height],
        scale: [scale.a,scale.d],
        insets: [art.left-frame.left,frame.right-art.right,art.top-frame.top,frame.bottom-art.bottom]
          .map(n=>n-edge),
        center: [(frame.left+(text.width ? text.right : frame.right)-box.left-box.right)/2,
                 (frame.top+frame.bottom-box.top-box.bottom)/2],
        labelGap: text.left-frame.right,
        fits: [b,inner,icon].every(e=>e.scrollWidth<=e.clientWidth && e.scrollHeight<=e.clientHeight),
        svgStyle: [ss.display,ss.flexShrink,ss.padding,ss.borderTopWidth,ss.borderRadius,
                   ss.backgroundColor,ss.backgroundImage,ss.transformOrigin],
        svgAttrs: ['width','height','viewBox','fill','stroke','stroke-width','stroke-linecap','stroke-linejoin']
          .map(attr=>svg.getAttribute(attr))
      };
    }""")
    transparent = "rgba(0, 0, 0, 0)"
    assert metrics["layout"] == ["none", "0px", "block", "flex"]
    assert metrics["button"] == (["0px 10px", "1px"] if wide else ["0px", "0px"])
    side = 14 if wide else 22 if compact else 26
    assert metrics["frame"] == [side, side, "0px" if wide else "1px", "0px" if wide else "6px"]
    assert metrics["art"] == pytest.approx([14, 14], abs=0.5)
    assert abs(metrics["art"][0] - metrics["art"][1]) <= 0.5
    assert metrics["drawing"] == pytest.approx([3, 3, 18, 18], abs=0.01)
    assert metrics["scale"] == pytest.approx([14 / 24, 14 / 24])
    assert metrics["insets"] == [0 if wide else 3 if compact else 5] * 4
    assert metrics["fits"] and metrics["center"] == pytest.approx([0, 0], abs=0.5)
    if wide:
        assert metrics["labelGap"] == 6
    assert metrics["svgStyle"] == ["block", "0", "0px", "0px", "0px", transparent, "none", "7px 7px"]
    assert metrics["svgAttrs"] == ["14", "14", "0 0 24 24", "none", "currentColor", "1.9", "round", "round"]

    colors = "b => [b, b.querySelector('.sync-icon')].map(e=>getComputedStyle(e).backgroundColor)"
    ink = "rgb(241, 241, 244)" if theme == "dark" else "rgb(29, 29, 31)"
    assert svg.evaluate("e=>getComputedStyle(e).color") == ink
    brick = page.locator(".quota-row").first.evaluate("e=>getComputedStyle(e).backgroundColor")
    border = page.locator(".topbar").evaluate("e=>getComputedStyle(e).borderBottomColor")
    assert button.evaluate(colors) == ([brick, transparent] if wide else [transparent, brick])
    button.hover()
    assert button.evaluate(colors) == ([border, transparent] if wide else [transparent, border])
    button.focus()
    assert button.evaluate("b=>getComputedStyle(b).outlineWidth") == "2px"

    # Hold the manual POST to inspect the real busy state, including the label change.
    page.evaluate("""() => {
      const fetch = window.fetch;
      window.fetch = (url,opts) => opts.method === 'POST'
        ? new Promise(resolve=>{ window.finishRefresh = () => resolve(fetch(url,opts)); })
        : fetch(url,opts);
    }""")
    before = icon.bounding_box()
    size = refresh_button_state(button, wide, False, stretched)
    button.click()
    assert refresh_button_state(button, wide, True, stretched) == size
    assert icon.bounding_box() == pytest.approx(before, abs=0.5)
    assert svg.evaluate("e=>getComputedStyle(e).color") == ink
    assert button.evaluate(colors) == ([border, transparent] if wide else [transparent, border])
    assert button.evaluate("""b => [b, ...b.querySelectorAll('span')].every(e=>
      getComputedStyle(e).animationName==='none' && getComputedStyle(e).transform==='none')""")
    assert svg.evaluate("e=>getComputedStyle(e).animationName") == "tokenbi-dash-spin"
    # At 45 degrees the bounding square grows, but its center must stay fixed.
    spin = svg.evaluate("""async e => {
      const animation = e.getAnimations()[0];
      animation.pause();
      animation.currentTime = animation.effect.getTiming().duration / 8;
      await new Promise(requestAnimationFrame);
      const art = e.getBoundingClientRect(), frame = e.parentElement.getBoundingClientRect();
      return [art.width,art.height,art.x+art.width/2-frame.x-frame.width/2,
              art.y+art.height/2-frame.y-frame.height/2];
    }""")
    assert spin == pytest.approx([14 * 2**0.5, 14 * 2**0.5, 0, 0], abs=0.5)
    page.emulate_media(reduced_motion="reduce")
    assert svg.evaluate("e=>getComputedStyle(e).animationName") == "none"
    page.evaluate("finishRefresh()")
    page.locator('[data-refresh-link][aria-busy="false"]').wait_for()
    page.emulate_media(reduced_motion="no-preference")
    assert svg.evaluate("e=>getComputedStyle(e).animationName") == "none"
    assert refresh_button_state(button, wide, False, stretched) == size
    assert icon.bounding_box() == pytest.approx(before, abs=0.5)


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
    assert result["scroll"] > 0
    assert page.locator(".main").evaluate("el => getComputedStyle(el).overflowY") == "auto"
    assert page.locator(".message-banner").bounding_box()["y"] >= 0
    page.locator(".quota-row").last.scroll_into_view_if_needed()
    last = page.locator(".quota-row").last.bounding_box()
    assert last["y"] + last["height"] <= 220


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


def refresh(page, change):
    page.evaluate("() => { const ag = payload.providers.antigravity; " + change + " }")
    page.locator("[data-refresh-link]").click()
    page.locator('[data-refresh-link][aria-busy="false"]').wait_for()


def brick_heights(page):
    return page.locator(".quota-row").evaluate_all("els => els.map(el => el.getBoundingClientRect().height)")


@pytest.mark.parametrize("width,height,normal", [(568, 320, 99), (667, 375, 120)])
def test_fixed_implicit_brick_tracks_survive_invalid_room(layout_page, width, height, normal):
    page, _ = layout_page
    page.set_viewport_size({"width": width, "height": height})
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page, "triple", 2)
    assert brick_heights(page) == [normal] * 6
    page.add_style_tag(content=".quota-slots { --brick-room: invalid !important; }")
    wait_layout(page, "triple", 2)
    assert brick_heights(page) == [99] * 6
    assert page.locator(".quota-slots").evaluate_all("""els => els.every(el =>
      getComputedStyle(el).gridAutoRows === '99px' &&
      el.lastElementChild.getBoundingClientRect().top - el.firstElementChild.getBoundingClientRect().bottom === 7)""")
    assert geometry(page)["scroll"] == 0


def test_safe_area_variables_affect_track_heights_and_scroll(layout_page):
    page, _ = layout_page
    page.set_viewport_size({"width": 844, "height": 320})
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page, "triple", 2)
    sheet = page.add_style_tag(content=":root { --safe-t:8px; --safe-r:44px; --safe-b:20px; --safe-l:44px; }")
    wait_layout(page)
    assert page.evaluate("""() => {
      const bar = document.querySelector('.topbar'), main = document.querySelector('.main');
      const s = getComputedStyle(bar);
      return [bar.offsetHeight, s.paddingLeft, s.paddingRight, getComputedStyle(main).padding,
        main.clientHeight, main.scrollHeight];
    }""") == [37, "52px", "52px", "7px 52px 27px", 283, 283]
    assert brick_heights(page) == pytest.approx([85] * 6, abs=1)
    result = geometry(page)
    assert result["rowsFit"] and result["lastBottom"] == pytest.approx(284.5, abs=1), result
    sheet.evaluate("el => el.remove()")
    wait_layout(page)
    assert brick_heights(page) == [99] * 6


@pytest.mark.parametrize("width,height", [(520, 320), (568, 320), (320, 568)])
def test_one_line_static_reset_summary_and_long_badges(layout_page, width, height):
    page, _ = layout_page
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script("""
      Date.now = () => Date.parse('2027-01-01T00:00:00Z');
      payload.reset_credits = {available_count:3, details_stale:true, details_updated_at:'2026-12-31T12:00:00Z',
        expires_at:['2027-01-01T08:00:00Z',null,'2027-01-02T06:30:00Z']};
      payload.providers.codex = {enabled:true,availability:'available',state:'ready',syncing:true};
      Object.assign(payload.providers.antigravity, {state:'stale',syncing:true});
    """)
    page.goto("http://tokenbi.test/dashboard")
    page.evaluate("document.fonts.ready")
    wait_layout(page, "triple", 2)
    root = page.locator("[data-reset-credits]")
    assert root.locator(".card-resets-times").inner_text() == "部分待同步"
    assert root.locator(".card-resets-stale").inner_text() == "上次记录"
    title = root.get_attribute("title")
    assert root.get_attribute("aria-label") == title
    for word in ["重置 ×3", "部分到期时间未同步", "2027-01-01 08:00:00", "2027-01-02 06:30:00",
                 "1 次到期时间暂未同步", "上次记录", "明细最后同步于 2026-12-31 12:00:00"]:
        assert word in title
    assert page.locator(".provider-badge").all_inner_texts() == ["更新中…", "上次数据 · 更新中…"]
    assert page.locator(".provider-badge").evaluate_all("""els => els.every(el =>
      el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight &&
      el.getBoundingClientRect().left >= el.previousElementSibling.querySelector('h2').getBoundingClientRect().right)""")
    result = geometry(page)
    assert result["scroll"] == 0 and result["rowsFit"], result
    if width > height:
        assert max(result["columns"]) - min(result["columns"]) < 2 and all(max(row) <= 1 for row in result["baselines"])
    check_line = """el => {
      const rect = e => e.getBoundingClientRect();
      const line = el.parentNode, box = rect(line);
      const card = el.closest('article');
      const parts = [...el.children].flatMap(node => {
        const range = document.createRange();
        range.selectNodeContents(node);
        return [...range.getClientRects()];
      });
      const centers = parts.map(r=>r.top+r.height/2);
      const noCollision = a => a.right<=box.left || a.left>=box.right || a.bottom<=box.top || a.top>=box.bottom;
      return {
        oneLine: parts.length>=4 && Math.max(...centers)-Math.min(...centers)<=1,
        inside: parts.every((r,i) => r.left>=box.left-0.5 && r.right<=box.right+0.5 &&
          r.top>=box.top && r.bottom<=box.bottom && (!i || parts[i-1].right<=r.left+0.5)),
        fits: rect(el).height<=22 && box.height===22 && [el,line].every(e =>
          e.scrollWidth<=e.clientWidth && e.scrollHeight<=e.clientHeight &&
          getComputedStyle(e).overflow==='visible' && getComputedStyle(e).textOverflow!=='ellipsis'),
        separate: ['.provider-name','.provider-badge','.quota-row'].every(s=>noCollision(rect(card.querySelector(s)))),
        belowBadge: box.top>=rect(card.querySelector('.provider-badge')).bottom
      };
    }"""
    measured = root.evaluate(check_line)
    assert all(measured.values()), measured
    assert not page.locator('[role="dialog"],[aria-expanded],[aria-haspopup],.popover,.overlay').count()
    assert root.evaluate("""el => {
      const interactive='button,a,[tabindex],[role="button"]';
      return !el.closest(interactive) && !el.querySelector(interactive) &&
        ['::before','::after'].every(p=>getComputedStyle(el,p).content==='none');
    }""")
    refresh(page, "payload.providers.codex.syncing = ag.syncing = false")
    wait_layout(page)
    if width < height:
        assert all(root.evaluate(check_line).values())
        assert abs(root.bounding_box()["y"] - page.locator(".provider-name").first.bounding_box()["y"]) <= 2
    # No additional listeners, requests, DOM or feedback when inspecting a native title.
    page.evaluate("""() => {
      window.before = [reads,document.body.querySelectorAll('*').length,document.querySelector('[data-toast]').textContent];
    }""")
    root.hover()
    root.click()
    root.tap()
    assert page.evaluate("""() => JSON.stringify(before) === JSON.stringify(
        [reads,document.body.querySelectorAll('*').length,document.querySelector('[data-toast]').textContent])""")
    refresh(page, "payload.reset_credits = {available_count:2}")
    assert root.locator(".card-resets-times").inner_text() == "到期时间暂未同步"
    tops = page.locator(".quota-row").evaluate_all("els=>els.map(el=>el.getBoundingClientRect().top)")
    refresh(page, "payload.reset_credits.available_count = 0")
    assert root.count() == 0
    line = page.locator("[data-reset-line]")
    assert not line.text_content().strip()
    if width > height:
        assert line.bounding_box()["height"] == 22
    assert page.locator(".quota-row").evaluate_all("els=>els.map(el=>el.getBoundingClientRect().top)") == tops
    refresh(page, "payload.reset_credits.available_count = 3")
    assert root.locator(".card-resets-count").inner_text() == "重置 ×3"


def test_model_count_transitions_keep_surviving_columns_and_slots(layout_page):
    page, _ = layout_page
    page.goto("http://tokenbi.test/dashboard")
    wait_layout(page, "triple", 2)
    page.evaluate("""() => {
      window.rows = document.querySelector('[data-provider-rows="antigravity"]');
      window.kept = [rows.lastElementChild, ...rows.lastElementChild.querySelectorAll('*')];
      window.orig = payload.providers.antigravity.groups.slice();
      window.changed = [];
      new MutationObserver(records=>records.forEach(r=>changed.push(
        [[...r.removedNodes].map(n=>n.dataset.groupKey),[...r.addedNodes].map(n=>n.dataset.groupKey)]))
      ).observe(rows,{childList:true});
    }""")
    refresh(page, "ag.groups = [{...orig[1],metrics:[orig[1].metrics[1]]}]")
    wait_layout(page, "pair", 1)
    assert page.evaluate("changed") == [[["gemini"], []]]
    assert page.evaluate("""() => {
      const nodes = [rows.firstElementChild,...rows.firstElementChild.querySelectorAll('*')];
      return nodes.every((el,i)=>el===kept[i]) && kept.length===nodes.length &&
        rows.firstElementChild.offsetWidth===rows.offsetWidth && getComputedStyle(rows,'::after').content==='none';
    }""")
    left, right = geometry(page)["cardWidths"]
    assert abs(left - right) < 2
    ag = page.locator('[data-provider-rows="antigravity"]')
    assert ag.locator(".row-pct").all_inner_texts() == ["—", "100%"]
    missing = ag.locator("[data-placeholder]")
    assert missing.get_attribute("data-window-slot") == "session"
    assert not missing.locator("[data-metric-title], [data-metric-percent], [data-reset-copy], [title]").count()
    assert not missing.get_attribute("data-metric-key") and not missing.get_attribute("aria-label")
    refresh(page, """window.extra = {...orig[0],group_id:'extra',label:'长模型名'.repeat(20)};
                     window.another = {...extra,group_id:'other'};
                     ag.groups = [extra,orig[1],another]""")
    wait_layout(page, "multi", 3)
    assert page.evaluate("kept.every(el=>el.isConnected) && kept[0]===rows.firstElementChild")
    assert ag.locator('[data-group-key="claude_gpt"] [data-metric-title]').all_inner_texts() == ["5h", "7d"]
    assert geometry(page)["rowsFit"]
    refresh(page, "ag.groups = [another,extra,orig[1],extra]")
    wait_layout(page, "multi", 4)
    assert page.evaluate("[...rows.children].map(el=>el.dataset.groupKey)") == ["claude_gpt", "other", "extra", "extra#2"]
    assert page.evaluate("kept.every(el=>el.isConnected)")
    for w, h, cols in [(568, 320, 2), (1024, 768, 3), (320, 568, 1)]:
        page.set_viewport_size({"width": w, "height": h})
        wait_layout(page)
        result = geometry(page)
        assert result["rowsFit"] and result["width"] <= w and result["rowCount"] == 10, result
        assert page.evaluate("new Set([...rows.children].map(el=>el.getBoundingClientRect().left)).size") == cols
    page.set_viewport_size({"width": 568, "height": 320})
    refresh(page, "ag.groups = []")
    wait_layout(page, "pair", 0)
    assert not ag.count()
    refresh(page, "ag.enabled = false")
    wait_layout(page, "single", 0)
    refresh(page, "ag.enabled = true; ag.groups = orig")
    wait_layout(page, "triple", 2)
    page.evaluate("window.right = document.querySelector('[data-provider-rows=antigravity]')")
    for state, text in [("empty", "未连接"), ("source_changed", "确认账号"), ("reauth_required", "登录")]:
        refresh(page, f"payload.state = '{state}'")
        wait_layout(page, "triple", 2)
        assert text in page.locator(".provider-empty-inline").inner_text()
        assert page.locator("[data-provider-body=codex] .quota-row").count() == 0
    refresh(page, "payload.state='ready'")
    assert page.evaluate("right.isConnected") and geometry(page)["rowCount"] == 6


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_sync_colors_and_quota_thresholds_are_independent(layout_page, theme):
    page, _ = layout_page
    page.goto(f"http://tokenbi.test/dashboard?theme={theme}")
    wait_layout(page)
    colors = {
        "dark": ("52cf85", "e0a94c", "e06562", "f1f1f4", "ebb85e", "f07572", "75a3b6", "8b9ad6", "a4a8b6"),
        "light": ("3ea86b", "c48a2c", "b9423f", "1d1d1f", "946010", "b03633", "588090", "6675ad", "595962"),
    }
    green, amber, red, fg, warn, critical, blue, purple, unknown = (
        "rgb({}, {}, {})".format(*bytes.fromhex(value)) for value in colors[theme]
    )
    for state, color in [("ready", green), ("stale", amber), ("rate_limited", amber),
                         ("reauth_required", amber), ("empty", amber), ("error", red),
                         ("source_changed", red), ("future", amber)]:
        refresh(page, f"payload.state = '{state}'")
        dot = page.locator("[data-source-dot]")
        assert dot.get_attribute("class") == "health-dot state-" + ("empty" if state == "future" else state)
        assert dot.evaluate("e=>getComputedStyle(e).backgroundColor") == color
        assert dot.evaluate("e=>e.nextElementSibling.matches('[data-refresh-countdown]')")
    for pct in (None, 0, 1, 10, 11, 25, 26, 100):
        refresh(page, "payload.state='ready'; payload.metrics[0].remaining_pct = "
                      f"ag.groups[0].metrics[0].remaining_pct = {'null' if pct is None else pct}")
        readings = page.locator("[data-window-slot=session]").evaluate_all("""els => els.slice(0,2).map(el=>{
          const num=el.querySelector('.row-pct'), fill=el.querySelector('.row-fill');
          return [num.textContent, getComputedStyle(num).color, getComputedStyle(fill).backgroundColor,
            fill.getBoundingClientRect().width, fill.classList.contains('is-dot'),getComputedStyle(el).boxShadow];
        })""")
        assert len(readings) == 2
        for (label, text, fill, size, dot, shadow), brand in zip(readings, (blue, purple)):
            assert label == ("—" if pct is None else f"{pct}%")
            assert text == (unknown if pct is None else critical if pct <= 10 else warn if pct <= 25 else fg)
            if pct is not None:
                assert fill == (red if pct <= 10 else amber if pct <= 25 else brand)
            assert dot == (pct is not None and 0 < pct <= 10) and shadow == "none"
            if not pct:
                assert size == 0
            elif pct == 1:
                assert size == 7
