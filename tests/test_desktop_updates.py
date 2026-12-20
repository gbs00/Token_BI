"""Update UI and onboarding use an isolated bridge, without network or accounts."""
import json
import os
from pathlib import Path
import pytest

from test_desktop_shell import panel  # noqa: F401

pytestmark = pytest.mark.parametrize("panel", ["chromium", "webkit"], indirect=True)


def screenshot(page, name):
    if os.getenv("TOKEN_BI_UPDATE_QA") == "1":
        output = Path(__file__).resolve().parents[1] / "docs/design-previews/v121-qa/production"
        output.mkdir(exist_ok=True)
        engine = page.context.browser.browser_type.name
        page.screenshot(path=str(output / f"{name}-{engine}.png"))


def test_onboarding_is_ready_before_backend_and_only_acknowledges_user_action(panel):
    panel.set_viewport_size({"width": 284, "height": 214})
    panel.goto("http://tokenbi.test/onboarding.html")
    panel.wait_for_function("calls.some(c=>c[0]==='onboarding_action' && c[1]==='ready')")
    assert "我在这里哦" in panel.locator("h1").inner_text()
    assert not panel.evaluate("calls.some(c=>c[0]==='panel_action')")
    assert panel.evaluate("document.documentElement.scrollHeight <= innerHeight")
    screenshot(panel, "onboarding")
    panel.locator('[data-action="open"]').click()
    assert panel.evaluate("calls.some(c=>c[0]==='onboarding_action' && c[1]==='open')")


def test_updates_keep_badge_when_hidden_and_require_explicit_install(panel):
    panel.clock.install()
    panel.add_init_script("window.updateState={phase:'available',available:true,current_version:'1.2.1',version:'1.2.2',notes:'<img src=x onerror=alert(1)>'}")
    panel.goto("http://tokenbi.test/index.html")
    assert panel.locator("#update-dot").is_visible()
    panel.locator("#settings-button").click()
    assert panel.locator("#update-action span").inner_text() == "立即更新"
    panel.locator("#toggle-notes").click()
    assert panel.locator("#notes-copy img").count() == 0
    assert "<img" in panel.locator("#notes-copy").inner_text()
    panel.locator("#update-action").click()
    assert panel.locator("#update-action").is_disabled()
    panel.evaluate("window.visible=false; window.updateState={...window.updateState,phase:'ready'}")
    panel.clock.run_for(2000)
    assert panel.evaluate("calls.filter(c=>c[0]==='update_action' && c[1]==='download').length") == 1
    assert not panel.evaluate("calls.some(c=>c[0]==='update_action' && c[1]==='install')")
    assert panel.locator("#update-dot").is_visible()
    panel.evaluate("window.visible=true")
    panel.clock.run_for(2000)
    assert panel.locator("#update-action span").inner_text() == "重启完成更新"
    panel.locator("#update-later").click()
    assert panel.locator("#home").is_visible()
    panel.locator("#settings-button").click()
    panel.locator("#update-action").click()
    assert panel.evaluate("calls.filter(c=>c[0]==='update_action' && c[1]==='install').length") == 1


def assert_loaded_update_icons(page, expected_status_icon, expected_action_icon):
    for selector, expected in (
        ("#update-icon", expected_status_icon),
        ("#update-action img", expected_action_icon),
    ):
        page.wait_for_function(
            "([sel, name]) => { const img = document.querySelector(sel); return Boolean(img && img.getAttribute('src') === `./assets/${name}.svg` && img.complete && img.naturalWidth > 0); }",
            arg=[selector, expected],
        )


@pytest.mark.parametrize("phase", ["idle", "checking", "latest", "available", "downloading", "ready", "installing", "check_error", "download_error", "install_error"])
@pytest.mark.parametrize("height", [600, 400])
@pytest.mark.parametrize("width", [311, 356])
def test_update_states_fit_compact_panel_with_accessible_controls(panel, phase, height, width):
    expected_icons = {
        "idle": ("refresh-cw", "refresh-cw"),
        "checking": ("refresh-cw", "refresh-cw"),
        "latest": ("check", "refresh-cw"),
        "available": ("download", "download"),
        "downloading": ("download", "download"),
        "ready": ("arrow-up-to-line", "arrow-up-to-line"),
        "installing": ("refresh-cw", "refresh-cw"),
        "check_error": ("triangle-alert", "download"),
        "download_error": ("triangle-alert", "download"),
        "install_error": ("triangle-alert", "download"),
    }
    state = dict(phase=phase, current_version="1.2.1", version="1.2.2", available=phase not in {"idle", "checking", "latest"}, received=42, total=100, error="网络超时，请稍后重试。" if phase.endswith("_error") else "")
    panel.add_init_script(f"window.updateState={json.dumps(state)}")
    panel.set_viewport_size({"width": width, "height": height})
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    panel.locator("#update-action").scroll_into_view_if_needed()
    assert_loaded_update_icons(panel, *expected_icons[phase])
    assert panel.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert panel.locator("footer").bounding_box()["y"] < height - 30
    assert panel.locator("#update-action").evaluate("e => e.scrollWidth <= e.clientWidth")
    assert panel.locator("#update-dot").is_visible() == state["available"]
    assert panel.locator('[data-action="pin"], #keep-open').count() == 0
    assert panel.locator("#update-recheck").is_visible() == (
        phase in {"available", "ready", "check_error", "download_error", "install_error"}
    )
    if phase in {"available", "ready", "download_error"} and height == 600 and width == 311:
        screenshot(panel, phase)


@pytest.mark.parametrize("ready", [False, True])
def test_settings_entry_reshow_and_silent_check_conflict_keep_primary_action(panel, ready):
    initial = "ready" if ready else "available"
    label = "重启完成更新" if ready else "立即更新"
    action = "install" if ready else "download"
    panel.clock.install()
    panel.add_init_script(f"""
      window.updateState={{phase:'{initial}',available:true,package_ready:{str(ready).lower()},
        current_version:'1.2.1',version:'1.2.9',notes:'旧版说明',revision:'9'}};
      window.updateHandler = args => {{
        if (args.action === 'check_if_stale') {{
          window.updateState = {{...window.updateState, checking:true}};
          return;
        }}
        if (window.updateState.checking) throw new Error('点击时正在检查更新，请在检查完成后再试。');
        if (args.action === 'check') window.updateState = {{...window.updateState, checking:true}};
      }};
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    panel.wait_for_function("calls.some(c=>c[1]==='check_if_stale')")
    panel.clock.run_for(2100)
    assert panel.locator("#update-action span").inner_text() == label
    assert panel.locator("#update-action").is_enabled()
    assert "1.2.9" in panel.locator("#release-version").inner_text()
    assert panel.locator("#update-recheck").is_disabled()
    panel.locator("#update-action").click()
    assert "正在检查更新" in panel.locator("#update-notice").inner_text()
    assert panel.evaluate(f"calls.find(c=>c[1]==='{action}')[2].revision") == "9"

    panel.evaluate("window.visible=false")
    panel.clock.run_for(2100)
    count = panel.evaluate("calls.filter(c=>c[1]==='check_if_stale').length")
    panel.evaluate("window.visible=true; window.dispatchEvent(new Event('focus'))")
    assert panel.evaluate("calls.filter(c=>c[1]==='check_if_stale').length") > count
    assert panel.locator("#settings").is_visible()

    failure = "暂时无法确认最新版本，上次发现版本为 1.2.9。"
    panel.evaluate("""failure => {
      window.updateState={...window.updateState,checking:false,error:failure};
    }""", failure)
    panel.clock.run_for(2100)
    assert panel.locator("#update-notice").is_hidden()
    assert panel.locator("#update-description").inner_text() == failure
    assert panel.locator("#update-title").inner_text() == (
        "更新已准备好 1.2.9" if ready else "发现新版本 1.2.9"
    )
    assert panel.locator("#update-symbol").get_attribute("data-tone") == "error"
    assert_loaded_update_icons(panel, "triangle-alert", "arrow-up-to-line" if ready else "download")
    assert panel.locator("#update-action span").inner_text() == label
    assert panel.locator("#update-action").is_enabled()
    panel.locator("#update-recheck").click()
    assert panel.evaluate("calls.some(c=>c[1]==='check')")
    assert panel.locator("#update-description").inner_text() == failure

    panel.evaluate("""window.updateState={...window.updateState,checking:false,error:null,
      phase:'available',package_ready:false,revision:'10',version:'1.3.0',notes:'新版说明'}""")
    panel.clock.run_for(2100)
    assert "1.3.0" in panel.locator("#release-version").inner_text()
    assert panel.locator("#update-notice").is_hidden()
    assert failure not in panel.locator("#update-description").inner_text()
    assert panel.locator("#update-action span").inner_text() == "立即更新"
    panel.locator("#toggle-notes").click()
    assert panel.locator("#notes-copy").inner_text() == "新版说明"


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("choice", ["recheck", "continue"])
def test_offline_options_require_an_explicit_click_and_send_matching_approval(panel, ready, choice):
    version = "1.3.0-beta.12345678901234567890+build.12345678901234567890"
    action = "continue_install" if ready else "continue_download"
    state = dict(phase="install_error" if ready else "download_error", available=True,
                 package_ready=ready, version=version, current_version="1.2.9", revision="11",
                 error=f"暂时无法确认最新版本，上次发现版本为 {version}。",
                 notes="<script>alert(1)</script>" + "description_" * 40)
    state["continue"] = dict(token="12", version=version, action=action)
    panel.add_init_script(f"window.updateState={json.dumps(state)}")
    panel.set_viewport_size({"width": 311, "height": 400})
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    assert "暂时无法确认最新版本" in panel.locator("#update-description").inner_text()
    assert panel.locator("#update-recheck").inner_text() == "重新检查"
    assert_loaded_update_icons(panel, "triangle-alert", "arrow-up-to-line" if ready else "download")
    assert panel.locator("#update-action span").inner_text() == f"{'继续安装' if ready else '继续下载'} {version}"
    assert not panel.evaluate("calls.some(c=>['download','install','continue_download','continue_install'].includes(c[1]))")
    panel.locator("#toggle-notes").click()
    assert panel.locator("#notes-copy script").count() == 0
    for selector in ["#update-action", "#release-version", "#notes-copy", ".scroll-body"]:
        assert panel.locator(selector).evaluate("e => e.scrollWidth <= e.clientWidth"), selector

    panel.locator("#update-recheck" if choice == "recheck" else "#update-action").click()
    if choice == "recheck":
        assert not panel.evaluate("calls.some(c=>c[1]?.startsWith('continue_'))")
        assert panel.evaluate("calls.some(c=>c[1]==='check' && !c[2].approval)")
    else:
        args = panel.evaluate(f"calls.find(c=>c[1]==='{action}')[2]")
        assert args == dict(action=action, revision="11", approval="12")


@pytest.mark.parametrize("ready", [False, True])
def test_silent_check_keeps_offline_choice_until_withdrawal(panel, ready):
    action = "continue_install" if ready else "continue_download"
    label = f"{'继续安装' if ready else '继续下载'} 1.2.9"
    error = "暂时无法确认最新版本，上次发现版本为 1.2.9。"
    state = dict(phase="install_error" if ready else "download_error", available=True,
                 package_ready=ready, version="1.2.9", revision="9", error=error)
    state["continue"] = dict(token="10", version="1.2.9", action=action)
    panel.clock.install()
    panel.add_init_script(f"""
      window.updateState={json.dumps(state)};
      window.updateHandler = args => {{
        if (args.action === 'check_if_stale') {{
          window.updateState={{...window.updateState,checking:true}};
        }} else if (window.updateState.checking) {{
          throw new Error('点击时正在检查更新，请在检查完成后再试。');
        }}
      }};
    """)
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    panel.clock.run_for(2100)
    assert panel.locator("#update-description").inner_text() == error
    assert panel.locator("#update-action span").inner_text() == label
    assert panel.locator("#update-recheck").is_disabled()
    panel.locator("#update-action").click()
    assert "正在检查更新" in panel.locator("#update-notice").inner_text()
    assert panel.evaluate(f"calls.find(c=>c[1]==='{action}')[2].approval") == "10"

    panel.evaluate("""window.updateState={phase:'latest',available:false,
      package_ready:false,revision:'11',checked_at:1}""")
    panel.clock.run_for(2100)
    assert panel.locator("#update-notice").is_hidden()
    assert panel.locator("#update-dot").is_hidden()
    assert panel.locator("#update-recheck").is_hidden()
    assert panel.locator("#release-notes").is_hidden()
    assert panel.locator("#update-action span").inner_text() == "检查更新"
    panel.locator("#update-action").click()
    assert panel.evaluate("calls.filter(c=>c[1]?.startsWith('continue_')).length") == 1
    assert panel.evaluate("calls.some(c=>c[1]==='check' && !c[2].approval)")

def test_hidden_panel_dismisses_stale_confirmation(panel):
    panel.clock.install()
    panel.goto("http://tokenbi.test/index.html")
    panel.locator('[data-action="quit"]').click()
    assert panel.locator("#confirm-dialog").is_visible()
    panel.evaluate("window.visible=false")
    panel.clock.run_for(2000)
    assert panel.locator("#confirm-dialog").is_hidden()


def test_manual_recheck_clears_stale_error_icon_and_tone(panel):
    panel.add_init_script("window.updateState={phase:'checking',checking:true,available:false,current_version:'1.3.2',error:'上次网络超时'}")
    panel.goto("http://tokenbi.test/index.html")
    panel.locator("#settings-button").click()
    assert_loaded_update_icons(panel, "refresh-cw", "refresh-cw")
    assert panel.locator("#update-symbol").get_attribute("data-tone") == "neutral"
    assert panel.locator("#update-description").inner_text() == "正在连接更新服务…"
