from __future__ import annotations

import json
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from scripts import verify_bundle
from app.models.account import AccountRecord, AccountStatus
from app.models.usage_snapshot import DashboardSummary, MetricCard, PageState, ProviderSnapshot, QuotaGroup


def _write_active_account_with_snapshot(app, account_id: str, email: str, session_pct: int, weekly_pct: int) -> None:
    # The fixture's first refresh validates the account, just as in the app.
    now = datetime.now(timezone.utc)
    app.state.container.account_service._write_accounts(
        [
            AccountRecord(
                account_id=account_id,
                account_alias=email,
                masked_email=email,
                status=AccountStatus.PENDING,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
            )
        ]
    )
    snapshot_path = app.state.container.settings.runtime_local_connector_dir / f"{account_id}.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "session_remaining_pct": session_pct,
                "session_reset_at": "2026-04-26T16:00:00+08:00",
                "weekly_remaining_pct": weekly_pct,
                "weekly_reset_at": "2026-04-30T16:00:00+08:00",
                "updated_at": "2026-04-26T10:24:35+08:00",
            }
        ),
        encoding="utf-8",
    )
    app.state.container.usage_sync_coordinator.refresh(account_id)


def _write_active_account_with_weekly_only_snapshot(app, account_id: str, email: str, weekly_pct: int) -> None:
    now = datetime.now(timezone.utc)
    app.state.container.account_service._write_accounts(
        [
            AccountRecord(
                account_id=account_id,
                account_alias=email,
                masked_email=email,
                status=AccountStatus.PENDING,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
            )
        ]
    )
    snapshot_path = app.state.container.settings.runtime_local_connector_dir / f"{account_id}.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "weekly_remaining_pct": weekly_pct,
                "weekly_reset_at": "2026-04-30T16:00:00+08:00",
                "updated_at": "2026-04-26T10:24:35+08:00",
            }
        ),
        encoding="utf-8",
    )
    app.state.container.usage_sync_coordinator.refresh(account_id)


def _write_active_account_with_windows(app, account_id: str, email: str, windows: list[dict]) -> None:
    now = datetime.now(timezone.utc)
    app.state.container.account_service._write_accounts(
        [
            AccountRecord(
                account_id=account_id,
                account_alias=email,
                masked_email=email,
                status=AccountStatus.PENDING,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
            )
        ]
    )
    snapshot_path = app.state.container.settings.runtime_local_connector_dir / f"{account_id}.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "windows": windows,
                "updated_at": "2026-05-24T10:24:35+08:00",
            }
        ),
        encoding="utf-8",
    )
    app.state.container.usage_sync_coordinator.refresh(account_id)


def test_uncached_sync_template_waits_for_identity_and_keeps_reauth_guidance(app, monkeypatch):
    container = app.state.container
    snapshot = container.get_aggregated_dashboard()
    snapshot.providers["codex"].syncing = True
    monkeypatch.setattr(container, "get_aggregated_dashboard", lambda **kwargs: snapshot)
    client = TestClient(app)
    html = client.get("/dashboard").text
    assert "等待同步 Codex 额度" in html
    assert "未登录" not in html and "未连接" not in html
    snapshot.state = PageState.REAUTH_REQUIRED
    assert "请在 Mac 端登录" in client.get("/dashboard").text


def test_dashboard_directly_displays_masked_account_without_switcher(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 86, 72)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert "8754****@qq.com" in html
    assert "account-switcher" not in html
    assert "selected-account-bar" not in html
    assert "data-account-pill" in html


def test_dashboard_sync_button_and_clam_grouped_provider_cards(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 86, 72)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert "同步额度" in html
    assert ">Refresh<" not in html
    assert 'data-provider-card="codex"' in html
    assert 'class="quota-group-card"' in html
    assert 'class="row-track"' in html
    assert 'class="row-fill"' in html


def test_dashboard_renders_weekly_only_quota_without_session_row(app) -> None:
    _write_active_account_with_weekly_only_snapshot(app, "acc_real", "8754****@qq.com", 89)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert 'data-metric-card="weekly"' in html
    assert 'data-metric-card="session"' not in html
    assert ">7d<" in html
    assert "89%" in html
    assert html.index('data-window-slot="session"') < html.index('data-window-slot="weekly"')
    placeholder = html.split('data-window-slot="session"', 1)[1].split('data-window-slot="weekly"', 1)[0]
    assert 'data-placeholder="1"' in placeholder and ">—<" in placeholder
    assert "data-metric-" not in placeholder and "data-reset-" not in placeholder
    assert html.count("data-metric-title") == html.count("data-metric-percent") == 1
    assert 'class="provider-grid single"' in html


def test_dashboard_api_filters_unknown_windows_and_normalizes_quota_labels(app) -> None:
    _write_active_account_with_windows(
        app,
        "acc_real",
        "8754****@qq.com",
        [
            {
                "display_name": "5h window",
                "remaining_pct": 84,
                "reset_at": "2026-05-24T16:00:00+08:00",
                "window_minutes": 300,
            },
            {
                "display_name": "Weekly",
                "remaining_pct": 61,
                "reset_at": "2026-05-30T16:00:00+08:00",
                "window_minutes": 10080,
            },
            {
                "display_name": "Primary window",
                "remaining_pct": 41,
                "reset_at": "2026-05-25T16:00:00+08:00",
                "window_minutes": 60,
            },
        ],
    )

    response = TestClient(app).get("/api/v1/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert [metric["metric_type"] for metric in payload["metrics"]] == ["session", "weekly"]
    assert [metric["label"] for metric in payload["metrics"]] == ["5h 额度", "周额度"]
    assert "Primary window" not in json.dumps(payload, ensure_ascii=False)


def test_dashboard_renders_both_codex_and_antigravity_with_official_assets(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 93, 83)
    now = datetime.now(timezone.utc)
    agy = ProviderSnapshot(
        provider_id="antigravity",
        label="Antigravity",
        state=PageState.READY,
        availability="available",
        enabled=True,
        account_label="demo****@example.com",
        cli_version="1.5.30",
        summary=DashboardSummary(
            source_type="cli", source_detail="agy_usage_json", updated_at=now, last_success_at=now,
        ),
        groups=[
            QuotaGroup(
                group_id="gemini",
                label="Gemini",
                metrics=[
                    MetricCard(metric_type="session", key="antigravity:gemini:session", group_id="gemini", label="Gemini · 5h", remaining_pct=97),
                    MetricCard(metric_type="weekly", key="antigravity:gemini:weekly", group_id="gemini", label="Gemini · 7d", remaining_pct=2),
                ],
            ),
            QuotaGroup(
                group_id="claude_gpt",
                label="Claude/GPT",
                metrics=[
                    MetricCard(metric_type="session", key="antigravity:claude_gpt:session", group_id="claude_gpt", label="Claude/GPT · 5h", remaining_pct=100),
                    MetricCard(metric_type="weekly", key="antigravity:claude_gpt:weekly", group_id="claude_gpt", label="Claude/GPT · 7d", remaining_pct=100),
                ],
            ),
        ],
    )
    app.state.container.antigravity_sync_coordinator._current = agy

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert 'data-provider-card="codex"' in html
    assert 'data-provider-card="antigravity"' in html
    assert "provider-antigravity.png" in html
    assert "Gemini · 5h" in html
    assert "Gemini · 7d" in html
    assert "Claude/GPT · 5h" in html
    assert "Claude/GPT · 7d" in html
    assert "tone-critical" in html
    assert "is-dot" in html
    assert 'class="provider-grid single"' not in html


def test_dashboard_tone_follows_clam_remaining_thresholds(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 9, 20)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert 'class="quota-row tone-critical"' in html
    assert 'class="quota-row tone-warn"' in html
    assert 'class="row-fill is-dot"' in html


def test_dashboard_uses_clam_light_and_dark_responsive_styles() -> None:
    css = Path("app/static/css/dashboard.css").read_text(encoding="utf-8")

    assert ".topbar" in css
    assert ".provider-grid" in css
    assert ".quota-group-card" in css
    assert ".quota-row" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in css
    assert ".theme-light" in css
    assert ".theme-dark" in css
    assert "height: var(--viewport-height)" in css
    assert "min-height: 100dvh" in css
    assert "conic-gradient" not in css
    assert "font-size: clamp" not in css
    for feature in ["clamp(", "aspect-ratio", "backdrop-filter", ":has(", "subgrid", "@container", "color-mix("]:
        assert feature not in css


def test_dashboard_latest_ui_keeps_source_detail_sync_state_and_reset_countdown(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 86, 72)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert 'class="topbar"' in html
    assert "data-source-detail" in html
    assert "data-last-sync" in html
    assert 'class="sync-button"' in html
    assert html.count("data-refresh-label") == 1
    assert '<span class="sync-idle">同步额度</span>' in html
    assert '<span class="sync-busy">同步中…</span>' in html
    assert html.count("data-reset-copy") == 2


def test_dashboard_sync_button_forces_live_refresh_and_stays_es5_safe() -> None:
    js = Path("app/static/js/dashboard.js").read_text(encoding="utf-8")

    assert "/api/v1/dashboard/refresh" in js
    assert 'forceRefresh ? "POST" : "GET"' in js
    assert "XMLHttpRequest" in js
    assert "async function" not in js
    assert "=>" not in js
    assert "?." not in js


def test_dashboard_polls_local_state_and_uses_server_sync_schedule() -> None:
    js = Path("app/static/js/dashboard.js").read_text(encoding="utf-8")

    assert "var localPollIntervalMs = 15000" in js
    assert "payload.summary.next_sync_at" in js
    assert "refreshIntervalMs = 180000" not in js


def test_dashboard_visible_source_label_uses_actual_connector(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 86, 72)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    assert "本地测试数据" in response.text
    assert "data-source-label" in response.text
    assert "data-source-dot" in response.text


def test_dashboard_js_updates_visible_source_and_state_dot() -> None:
    js = Path("app/static/js/dashboard.js").read_text(encoding="utf-8")

    assert 'document.querySelector("[data-source-label]")' in js
    assert 'document.querySelector("[data-source-dot]")' in js
    assert "sourceLabel(payload.summary && payload.summary.source_type)" in js
    assert 'document.querySelector("[data-source-detail]")' in js
    assert 'document.querySelector("[data-last-sync]")' in js
    assert "function setSyncing(next)" in js
    assert "function showToast(message, danger)" in js
    assert "function renderProviders(payload" in js
    assert "codexSyncing" in js
    assert "data-metric-key" in js


class _SeedParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.seeds = []

    def handle_starttag(self, tag, attrs):
        if "data-reset-seed" in dict(attrs):
            self.seeds.append(json.loads(dict(attrs)["data-reset-seed"]))


def _template_payload():
    return {
        "state": "ready", "account": {"account_id": "test-a", "status": "active", "masked_email": "a****"},
        "metrics": [{"metric_type": "weekly", "remaining_pct": 89}], "summary": {}, "providers": {},
        "reset_credits": {
            "available_count": 2, "expires_at": ["2031-05-01T12:00:00Z", None],
            "details_stale": True, "details_updated_at": "2031-01-01T10:00:00Z",
        },
    }


def _template_html(app, monkeypatch, payload):
    # Cross the actual template boundary without Pydantic coercing hostile types first.
    monkeypatch.setattr("app.routes.page_routes._public_dashboard", lambda _: payload)
    return TestClient(app).get("/dashboard").text


@pytest.mark.parametrize("count", [True, False, 1.0, 1.5, "1", "bad", 0, -1, None])
def test_dashboard_ssr_rejects_invalid_reset_count(app, monkeypatch, count):
    payload = _template_payload()
    payload["reset_credits"]["available_count"] = count
    html = _template_html(app, monkeypatch, payload)
    assert "data-reset-seed" not in html and "data-reset-credits" not in html
    assert "2031-" not in html


@pytest.mark.parametrize("bad", [
    [], "bad", {"expires_at": "bad"}, {"expires_at": False}, {"expires_at": {}}, {"expires_at": 123},
    {"details_updated_at": []}, {"details_stale": "false"},
])
def test_dashboard_ssr_hides_structurally_broken_reset_details(app, monkeypatch, bad):
    payload = _template_payload()
    if isinstance(bad, dict):
        payload["reset_credits"].update(bad)
    else:
        payload["reset_credits"] = bad
    html = _template_html(app, monkeypatch, payload)
    assert "data-reset-seed" not in html and "data-reset-credits" not in html
    assert "2031-" not in html and "89%" in html


@pytest.mark.parametrize("block", ["pending", "expired", "source_changed", "reauth_required", "mismatch",
                                    "disabled", "no_rows", "no_resets"])
def test_dashboard_ssr_has_no_unauthorized_seed(app, monkeypatch, block):
    payload = _template_payload()
    if block in ("pending", "expired"):
        payload["account"]["status"] = block
    elif block == "no_rows":
        payload["metrics"] = []
    elif block == "no_resets":
        payload["reset_credits"] = None
    elif block in ("disabled", "mismatch"):
        payload["providers"]["codex"] = {
            "enabled": block != "disabled", "state": "source_changed" if block == "mismatch" else "ready",
            "availability": "available",
        }
    else:
        payload["state"] = block
    html = _template_html(app, monkeypatch, payload)
    assert "data-reset-seed" not in html and "data-reset-credits" not in html and "2031-" not in html
    if block not in ("no_resets", "no_rows"):
        assert 'data-account-access="denied"' in html
    if block != "no_resets":
        assert "89%" not in html and "a****" not in html and "test-a" not in html


def test_dashboard_ssr_seed_is_whitelisted_and_has_no_controls(app, monkeypatch):
    payload = _template_payload()
    payload["reset_credits"].update(extra="do-not-copy")
    payload["reset_credits"]["expires_at"][1] = {"private": "do-not-copy"}
    html = _template_html(app, monkeypatch, payload)
    parser = _SeedParser()
    parser.feed(html)
    assert parser.seeds == [_template_payload()["reset_credits"]]
    assert "do-not-copy" not in html
    assert html.count("data-reset-credits") == html.count("<button") == 1
    assert 'role="dialog"' not in html and "aria-expanded" not in html
    assert "Token BI · 剩余额度" in html
    assert html.index("data-source-dot") < html.index("data-refresh-countdown") < html.index("data-last-sync")


def test_dashboard_assets_are_versioned_in_load_order(app):
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    url = "http://127.0.0.1:8765/dashboard"
    html = client.get(url).text
    paths = ["/static/" + path + "?v=20270102-aplus2"
             for path in ("css/dashboard.css", "js/refresh.js", "js/dashboard.js")]
    assert all(html.count(path) == 1 for path in paths)
    assert "20270101-aplus" not in html and "20261227-perf" not in html
    assert html.index(paths[1]) < html.index(paths[2])
    requests = []

    class Opener:
        def open(self, address, timeout):
            requests.append(address)
            return _AssetResponse(client.get(address))

    verify_bundle.verify_dashboard_assets(html, url, Opener())
    assert requests == ["http://127.0.0.1:8765" + path for path in paths]


class _AssetResponse:
    def __init__(self, response):
        self.response = response
        self.status = response.status_code
        self.headers = response.headers

    def geturl(self):
        return str(self.response.url)

    def read(self):
        return self.response.content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.mark.parametrize("fault", [
    "old", "missing", "duplicate", "reverse", "foreign", "fragment", "async", "defer", "module", "wrong_body", "wrong_mime",
])
def test_bundle_rejects_invalid_dashboard_assets(app, fault):
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    url = "http://127.0.0.1:8765/dashboard"
    html = client.get(url).text
    if fault == "old":
        html = html.replace("20270102-aplus2", "20270101-aplus", 1)
    elif fault == "missing":
        html = html.replace("?v=20270102-aplus2", "", 1)
    elif fault == "duplicate":
        html += '<script src="/static/js/refresh.js?v=20270102-aplus2"></script>'
    elif fault == "reverse":
        html = html.replace("refresh.js", "temp.js").replace("dashboard.js", "refresh.js").replace("temp.js", "dashboard.js")
    elif fault == "foreign":
        html = html.replace("127.0.0.1:8765/static/js/", "example.invalid/static/js/")
    elif fault == "fragment":
        html = html.replace("20270102-aplus2", "20270102-aplus2#fragment", 1)
    elif fault in ("async", "defer", "module"):
        flag = 'type="module"' if fault == "module" else fault
        html = html.replace("<script src=", f"<script {flag} src=", 1)

    class Opener:
        def open(self, address, timeout):
            if fault not in ("wrong_body", "wrong_mime"):
                pytest.fail("Invalid resource links should be rejected before any requests")
            resource = _AssetResponse(client.get(address))
            if fault == "wrong_mime":
                resource.headers["content-type"] = "text/plain"
            else:
                resource.read = lambda: b"body { color: red; }"
            return resource

    with pytest.raises(AssertionError):
        verify_bundle.verify_dashboard_assets(html, url, Opener())


def test_bundle_dashboard_asset_redirect_rejected_before_second_hop(app):
    requests = []

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            if self.path == "/must-not-follow":
                self.send_error(500)
            else:
                self.send_response(302)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/dashboard"
            html = TestClient(app, base_url=url.rsplit("/", 1)[0]).get("/dashboard").text
            with pytest.raises(HTTPError) as failure:
                verify_bundle.verify_dashboard_assets(html, url, verify_bundle.bundle_opener())
            assert failure.value.code == 302
            failure.value.close()
            assert requests == ["/static/css/dashboard.css?v=20270102-aplus2"]
        finally:
            server.shutdown()
            thread.join()
            thread.join(timeout=2)


@pytest.mark.parametrize("stamp,valid", [
    ("2027-02-29T12:00:00Z", False), ("2028-02-30T12:00:00Z", False),
    ("1900-02-29T00:00:00Z", False), ("2000-02-29T00:00:00Z", True),
    ("2028-02-29T12:00:00", False), ("2028-02-29T12:00:00.123456", False),
    ("2028-02-29T12:00:00.Z", False), ("2028-02-29T24:00:00Z", False),
    ("2028-02-29T12:00:00+14:01", False), ("2028-02-29T12:00:00-02:60", False),
    ("2028-02-29T12:00:00.123456+08:00", True), ("2028-02-29T12:00:00-14:00", True),
    ("2028-02-29T12:00:00.1Z", True), ("2028-02-29 12:00:00Z", False),
])
def test_ssr_time_attributes_and_seed_require_zoned_calendar_dates(app, monkeypatch, stamp, valid):
    payload = _template_payload()
    payload["metrics"][0]["reset_at"] = stamp
    payload["summary"]["last_success_at"] = stamp
    payload["reset_credits"].update(expires_at=[stamp, None], details_updated_at=stamp)
    html = _template_html(app, monkeypatch, payload)
    assert ("data-reset-at=" in html) is valid
    assert ("data-updated-at=" in html) is valid
    parser = _SeedParser()
    parser.feed(html)
    expected = stamp if valid else None
    assert parser.seeds[0]["expires_at"] == [expected, None]
    assert parser.seeds[0]["details_updated_at"] == expected
    if valid:
        assert f'data-reset-at="{stamp}"' in html and f'data-updated-at="{stamp}"' in html
    else:
        assert stamp not in html
        payload["summary"]["updated_at"] = "2028-01-01T01:02:03Z"
        assert 'data-updated-at="2028-01-01T01:02:03Z"' in _template_html(app, monkeypatch, payload)
