from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.models.account import AccountRecord, AccountStatus
from app.models.usage_snapshot import DashboardSummary, MetricCard, PageState, ProviderSnapshot, QuotaGroup


def _write_active_account_with_snapshot(app, account_id: str, email: str, session_pct: int, weekly_pct: int) -> None:
    now = datetime.now(timezone.utc)
    app.state.container.account_service._write_accounts(
        [
            AccountRecord(
                account_id=account_id,
                account_alias=email,
                masked_email=email,
                status=AccountStatus.ACTIVE,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
                last_validated_at=now,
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
                status=AccountStatus.ACTIVE,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
                last_validated_at=now,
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
                status=AccountStatus.ACTIVE,
                session_storage_path=f"/tmp/{account_id}",
                created_at=now,
                last_validated_at=now,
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


def test_dashboard_latest_ui_keeps_source_detail_sync_state_and_reset_countdown(app) -> None:
    _write_active_account_with_snapshot(app, "acc_real", "8754****@qq.com", 86, 72)

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    html = response.text
    assert 'class="topbar"' in html
    assert "data-source-detail" in html
    assert "data-last-sync" in html
    assert 'class="sync-button"' in html
    assert html.count("data-reset-copy") == 2


def test_dashboard_sync_button_forces_live_refresh_and_stays_es5_safe() -> None:
    js = Path("app/static/js/dashboard.js").read_text(encoding="utf-8")

    assert "/api/v1/dashboard/refresh" in js
    assert 'forceRefresh ? "POST" : "GET"' in js
    assert "XMLHttpRequest" in js
    assert "async function" not in js
    assert "=>" not in js
    assert "?. " not in js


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
