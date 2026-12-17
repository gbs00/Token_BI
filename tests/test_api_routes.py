from __future__ import annotations

import json
import pytest
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.models.account import AccountRecord, AccountStatus
from app.models.browser_session import BrowserSessionSnapshot, BrowserSessionState
from app.services.usage_connectors import ConnectorNetworkError, UsageConnectorResult


def local_client(app):
    return TestClient(app, client=("127.0.0.1", 54321), base_url="http://127.0.0.1")


@pytest.mark.parametrize("host", ["192.0.2.10", "::ffff:192.0.2.10", "2001:db8::10"])
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/v1/accounts"), ("GET", "/api/v1/accounts"),
    ("POST", "/api/v1/account-session/logout"), ("POST", "/api/v1/account-session/login"),
    ("POST", "/api/v1/accounts/acc_missing/reauth"),
    ("GET", "/api/v1/accounts/acc_missing/session"),
    ("GET", "/api/v1/diagnostics"), ("GET", "/api/v1/runtime-status"),
])
def test_lan_cannot_manage_accounts(app, host, method, path, monkeypatch) -> None:
    def no_browser(*_args, **_kwargs):
        raise AssertionError("越权请求不应进入浏览器操作")
    monkeypatch.setattr(app.state.container.web_session_service, "start_login_session", no_browser)
    client = TestClient(app, client=(host, 54321))
    response = client.request(method, path, json={})
    assert response.status_code == 403
    assert app.state.container.account_service.list_accounts() == []


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_loopback_management_includes_ipv4_mapped_ipv6(app, host) -> None:
    response = TestClient(app, client=(host, 54321), base_url="http://localhost").get("/api/v1/accounts")
    assert response.status_code == 200


def test_external_origin_cannot_logout_via_loopback(app) -> None:
    response = local_client(app).post("/api/v1/account-session/logout", headers={"Origin": "https://untrusted.example"})
    assert response.status_code == 403


def test_lan_dashboard_remains_readable_and_refreshable_without_private_paths(app) -> None:
    account_id = _create_account_with_context(app)
    client = TestClient(app, client=("::ffff:192.0.2.10", 54321))
    response = client.post("/api/v1/dashboard/refresh")
    assert response.status_code == 200
    assert response.json()["state"] == "ready"
    for payload in (response.json(), client.get("/api/v1/dashboard").json()):
        assert payload["account"]["account_id"] == account_id
        assert "session_storage_path" not in json.dumps(payload)
        assert "identity_key" not in json.dumps(payload)


def _create_account_with_context(app):
    container = app.state.container
    response = local_client(app).post(
        "/api/v1/accounts",
        json={"masked_email": "guo****@gmail.com"},
    )
    account = response.json()["account"]
    account_id = account["account_id"]
    context_dir = container.session_service.ensure_context_dir(account_id)
    (context_dir / "state.json").write_text("ok", encoding="utf-8")
    snapshot_path = container.settings.runtime_local_connector_dir / f"{account_id}.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "session_remaining_pct": 86,
                "session_reset_at": "2026-04-22T03:00:00+08:00",
                "weekly_remaining_pct": 72,
                "weekly_reset_at": "2026-04-28T00:00:00+08:00",
                "updated_at": "2026-04-21T23:00:00+08:00",
            }
        ),
        encoding="utf-8",
    )
    return account_id


def test_create_and_list_accounts_api(app) -> None:
    client = local_client(app)
    response = client.post(
        "/api/v1/accounts",
        json={"masked_email": "guo****@gmail.com"},
    )
    assert response.status_code == 201

    listing = client.get("/api/v1/accounts")
    assert listing.status_code == 200
    items = listing.json()["items"]
    assert len(items) == 1
    assert items[0]["account_alias"] == "guo****@gmail.com"


def test_main_health_identifies_service_and_process(app) -> None:
    response = local_client(app).get("/api/v1/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["service"] == "token-bi-main-service"
    assert payload["pid"] > 0
    assert payload["port"] == 8787


def test_create_account_without_masked_email_uses_pending_placeholder(app) -> None:
    client = local_client(app)
    response = client.post("/api/v1/accounts", json={})

    assert response.status_code == 201
    account = response.json()["account"]
    assert account["account_id"].startswith("acc_")
    assert account["masked_email"].startswith("Signing in ")
    assert account["account_alias"] == account["masked_email"]
    assert account["status"] == "pending"


def test_dashboard_api_returns_empty_state(app) -> None:
    client = local_client(app)
    response = client.get("/api/v1/dashboard")
    assert response.status_code == 200
    assert response.json()["state"] == "empty"


def test_validate_account_uses_refresh_flow(app) -> None:
    client = local_client(app)
    account_id = _create_account_with_context(app)

    response = client.post(f"/api/v1/accounts/{account_id}/validate")

    assert response.status_code == 200
    payload = response.json()
    assert payload["validated"] is True
    assert payload["dashboard_state"] == "ready"
    assert payload["account"]["status"] == "active"


def test_validate_account_syncs_detected_masked_identity(app) -> None:
    client = local_client(app)
    account = client.post("/api/v1/accounts", json={}).json()["account"]
    account_id = account["account_id"]
    snapshot_path = app.state.container.settings.runtime_local_connector_dir / f"{account_id}.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "account_masked_email": "user****@example.com",
                "session_remaining_pct": 86,
                "session_reset_at": "2026-04-22T03:00:00+08:00",
                "weekly_remaining_pct": 72,
                "weekly_reset_at": "2026-04-28T00:00:00+08:00",
                "updated_at": "2026-04-21T23:00:00+08:00",
            }
        ),
        encoding="utf-8",
    )

    response = client.post(f"/api/v1/accounts/{account_id}/validate")

    assert response.status_code == 200
    payload = response.json()
    assert payload["validated"] is True
    assert payload["account"]["masked_email"] == "user****@example.com"
    assert payload["account"]["account_alias"] == "user****@example.com"


def test_refresh_dashboard_endpoint_returns_live_payload(app) -> None:
    client = local_client(app)
    account_id = _create_account_with_context(app)
    minimized: list[str] = []
    app.state.container.web_session_service.minimize_session = lambda account_id: minimized.append(account_id) or True

    response = client.post(f"/api/v1/dashboard/refresh?account_id={account_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["state"] == "ready"
    assert payload["account"]["status"] == "active"
    assert payload["summary"]["source_type"] == "local_snapshot"
    assert payload["summary"]["source_detail"] == "local_snapshot_json"
    assert minimized == []


def test_account_session_login_creates_pending_account_and_opens_worker(app) -> None:
    client = local_client(app)
    captured = {}

    def fake_start_login_session(account_id: str, context_dir, target_url=None, expected_identity=None):
        captured["account_id"] = account_id
        captured["context_dir"] = str(context_dir)
        captured["target_url"] = target_url
        return BrowserSessionSnapshot(
            account_id=account_id,
            state=BrowserSessionState.AWAITING_LOGIN,
            context_dir=str(context_dir),
            current_url="https://chatgpt.com/#usage",
        )

    app.state.container.web_session_service.start_login_session = fake_start_login_session

    response = client.post("/api/v1/account-session/login")

    assert response.status_code == 200
    payload = response.json()
    assert payload["action"] == "login"
    assert payload["account"]["status"] == "pending"
    assert payload["session"]["state"] == "awaiting_login"
    assert captured["account_id"] == payload["account"]["account_id"]


def test_account_session_login_reuses_single_existing_account(app) -> None:
    client = local_client(app)
    existing = client.post(
        "/api/v1/accounts",
        json={"masked_email": "user****@example.com"},
    ).json()["account"]
    app.state.container.account_service.update_account_status(existing["account_id"], "active")

    app.state.container.web_session_service.start_login_session = (
        lambda account_id, context_dir, target_url=None, expected_identity=None: BrowserSessionSnapshot(
            account_id=account_id,
            state=BrowserSessionState.AWAITING_LOGIN,
            context_dir=str(context_dir),
        )
    )

    response = client.post("/api/v1/account-session/login")

    assert response.status_code == 200
    assert response.json()["account"]["account_id"] == existing["account_id"]
    assert len(app.state.container.account_service.list_accounts()) == 1


@pytest.mark.parametrize("action", ["login", "reauth"])
def test_same_account_login_failure_keeps_cached_quota(app, monkeypatch, action):
    account_id = _create_account_with_context(app)
    container = app.state.container
    ready = container.usage_sync_coordinator.refresh(account_id)
    saved = container.latest_dashboard_store.snapshot_path.read_bytes()

    def offline(_account):
        raise ConnectorNetworkError("offline fixture")

    monkeypatch.setattr(container.usage_connector_manager, "fetch_usage", offline)
    monkeypatch.setattr(container.usage_connector_manager.connectors[1], "cli_available", lambda: True)
    monkeypatch.setattr(container.web_session_service, "start_login_session",
                        lambda account_id, context_dir, **kwargs: BrowserSessionSnapshot(
                            account_id=account_id, context_dir=str(context_dir),
                            state=BrowserSessionState.ERROR,
                        ))
    endpoint = "/api/v1/account-session/login" if action == "login" else f"/api/v1/accounts/{account_id}/reauth"

    response = local_client(app).post(endpoint)
    failed = container.usage_sync_coordinator.refresh(account_id)

    assert response.status_code == 200
    assert failed.state.value == "stale"
    assert failed.metrics == ready.metrics
    assert container.latest_dashboard_store.snapshot_path.read_bytes() == saved


@pytest.mark.parametrize("state,opens_web", [("source_changed", True), ("reauth_required", True),
                                           ("stale", False), ("rate_limited", False)])
def test_manual_login_opens_web_for_identity_or_challenge_but_not_network(app, monkeypatch, state, opens_web):
    from app.models.usage_snapshot import PageState
    client = local_client(app)
    client.post("/api/v1/accounts", json={"masked_email": "user****@example.com"})
    container = app.state.container
    account = container.account_service.preferred_account().model_copy(update={"identity_key": "a" * 64})
    container.account_service._write_accounts([account])
    cli = container.usage_connector_manager.connectors[1]
    monkeypatch.setattr(cli, "cli_available", lambda: True)
    payload = container.usage_sync_coordinator.get_dashboard().model_copy(update={"state": PageState(state)})
    monkeypatch.setattr(container.usage_sync_coordinator, "refresh", lambda: payload)
    identities = []
    def login(account_id, context_dir, *, expected_identity):
        identities.append(expected_identity)
        return BrowserSessionSnapshot(account_id=account_id, context_dir=str(context_dir), state=BrowserSessionState.AWAITING_LOGIN)
    monkeypatch.setattr(container.web_session_service, "start_login_session", login)
    response = client.post("/api/v1/account-session/login")
    assert response.status_code == 200
    assert identities == (["a" * 64] if opens_web else [])


def test_account_session_logout_clears_binding_but_preserves_web_login(app) -> None:
    client = local_client(app)
    account = client.post(
        "/api/v1/accounts",
        json={"masked_email": "user****@example.com"},
    ).json()["account"]
    account_id = account["account_id"]
    context_dir = app.state.container.session_service.ensure_context_dir(account_id)
    marker = context_dir / "Default" / "Cookies"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("cookie", encoding="utf-8")
    closed: list[str] = []
    app.state.container.web_session_service.close_session = lambda account_id=None: closed.append(account_id)

    response = client.post(f"/api/v1/account-session/logout?account_id={account_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["action"] == "logout"
    assert payload["account_id"] == account_id
    assert payload["next_button_label"] == "登录账号"
    assert closed == [None]
    assert app.state.container.account_service.get_account(account_id) is None
    assert marker.read_text() == "cookie"
    assert app.state.container.account_service.access_state()[0] is False
    assert client.post("/api/v1/dashboard/refresh").json()["metrics"] == []


def test_login_after_logout_reuses_oauth_without_opening_chrome(app, monkeypatch):
    container = app.state.container
    class OAuth:
        name = "codex_oauth"
        calls = 0
        def auth_available(self):
            return True
        def fetch_usage(self, _account):
            self.calls += 1
            return UsageConnectorResult("codex_oauth", "oauth", "oauth_usage_api", {
                "account_masked_email": "user****@example.com",
                "account_identity_key": "a" * 64,
                "windows": [{"metric_type": "weekly", "remaining_pct": 80}],
            })
    oauth = OAuth()
    monkeypatch.setattr(container.usage_connector_manager, "_connectors", [oauth])
    def no_browser(*_args, **_kwargs):
        raise AssertionError("存在 OAuth 时不应打开浏览器")
    monkeypatch.setattr(container.web_session_service, "start_login_session", no_browser)
    auth = container.settings.codex_auth_paths[0]
    auth.write_text("synthetic credentials, do not modify", encoding="utf-8")
    client = local_client(app)
    client.post("/api/v1/account-session/logout")
    assert client.post("/api/v1/dashboard/refresh").json()["state"] == "empty"
    assert oauth.calls == 0
    result = client.post("/api/v1/account-session/login").json()
    assert result["ok"] is True
    assert result["action"] == "resume"
    assert result["session"] is None
    assert oauth.calls == 1
    assert auth.read_text(encoding="utf-8") == "synthetic credentials, do not modify"


def test_loopback_host_cannot_be_rebound_by_external_site(app):
    response = local_client(app).get("/api/v1/accounts", headers={"Host": "untrusted.example"})
    assert response.status_code == 403


def test_diagnostics_returns_actionable_copy_for_common_states(app) -> None:
    client = local_client(app)

    response = client.get("/api/v1/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    codes = {item["code"] for item in payload["items"]}
    assert "service_ready" in codes
    assert "webview_available" in codes
    assert "codex_auth_available" in codes
    assert "codex_cli_available" in codes
    assert "oauth_connector_ready" in codes
    assert "cli_rpc_connector_ready" in codes
    assert "web_session_available" in codes
    assert "last_connector_error" in codes
    assert all(item["title"] and item["next_step"] for item in payload["items"])
    by_code = {item["code"]: item for item in payload["items"]}
    assert by_code["oauth_connector_ready"]["severity"] == "warning"
    assert by_code["cli_rpc_connector_ready"]["severity"] == "warning"


def test_runtime_status_reports_only_last_successful_usage(app) -> None:
    client = local_client(app)
    account_id = _create_account_with_context(app)

    before = client.get("/api/v1/runtime-status").json()
    assert before["service"] == "token-bi-main-service"
    assert before["usage"]["state"] == "empty"
    assert before["usage"]["has_data"] is False

    client.post(f"/api/v1/dashboard/refresh?account_id={account_id}")
    after = client.get("/api/v1/runtime-status?viewer=panel").json()

    assert after["account"]["account_id"] == account_id
    assert after["usage"]["state"] == "ready"
    assert after["usage"]["source_type"] == "local_snapshot"
    assert after["usage"]["updated_at"] is not None
    assert after["usage"]["source_updated_at"] == "2026-04-21T23:00:00+08:00"
    assert after["usage"]["next_sync_at"] is not None
    assert after["dashboard"] == client.get("/api/v1/dashboard").json()
    assert after["dashboard"]["account"]["account_id"] == after["account"]["account_id"]


def test_service_startup_only_schedules_sync_without_probing_browser(container, monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    container.account_service._write_accounts(
        [
            AccountRecord(
                account_id="acc_real_active",
                account_alias="user****@example.com",
                masked_email="user****@example.com",
                status=AccountStatus.ACTIVE,
                session_storage_path="/tmp/acc_real_active",
                created_at=now,
                last_validated_at=now,
            )
        ]
    )
    launched: list[str] = []
    monkeypatch.setattr(container.web_session_service, "start_login_session", lambda **kwargs: launched.append(kwargs))
    restored = []
    scheduled = []
    monkeypatch.setattr(container.web_session_service, "get_session_snapshot", lambda account_id: restored.append(account_id))
    monkeypatch.setattr(container.usage_sync_coordinator, "start", lambda: scheduled.append(True))

    container.startup()

    assert launched == []
    assert restored == []
    assert scheduled == [True]


def test_connector_order_prioritizes_oauth_and_cli_before_web_session(container) -> None:
    connector_names = [connector.name for connector in container.usage_connector_manager.connectors]

    assert connector_names[:2] == ["codex_oauth", "codex_cli_rpc"]
    assert connector_names[-1] == "wkwebview"


def test_reauth_endpoint_starts_live_browser_worker(app) -> None:
    client = local_client(app)
    account = client.post(
        "/api/v1/accounts",
        json={"masked_email": "guo****@gmail.com"},
    ).json()["account"]
    account_id = account["account_id"]
    captured = {}

    def fake_start_login_session(account_id: str, context_dir, target_url=None, expected_identity=None):
        captured["account_id"] = account_id
        captured["context_dir"] = str(context_dir)
        captured["target_url"] = target_url
        return BrowserSessionSnapshot(
            account_id=account_id,
            state=BrowserSessionState.AWAITING_LOGIN,
            context_dir=str(context_dir),
            current_url="https://chatgpt.com/#usage",
        )

    app.state.container.web_session_service.start_login_session = fake_start_login_session

    response = client.post(f"/api/v1/accounts/{account_id}/reauth")

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_id"] == account_id
    assert payload["session"]["state"] == "awaiting_login"
    assert captured["account_id"] == account_id
    assert captured["target_url"] is None


def test_get_account_session_returns_worker_snapshot(app) -> None:
    client = local_client(app)
    account = client.post(
        "/api/v1/accounts",
        json={"masked_email": "guo****@gmail.com"},
    ).json()["account"]
    account_id = account["account_id"]

    app.state.container.web_session_service.get_session_snapshot = (
        lambda _: BrowserSessionSnapshot(
            account_id=account_id,
            state=BrowserSessionState.READY,
            context_dir=f"/tmp/{account_id}",
            current_url="https://chatgpt.com/codex/cloud/settings/analytics#usage",
        )
    )

    response = client.get(f"/api/v1/accounts/{account_id}/session")

    assert response.status_code == 200
    payload = response.json()
    assert payload["session"]["state"] == "ready"
    assert payload["session"]["current_url"].endswith("#usage")


def test_dashboard_api_maps_demo_query_to_real_visible_account(app) -> None:
    client = local_client(app)
    now = datetime.now(timezone.utc)
    app.state.container.account_service._write_accounts(
        [
            AccountRecord(
                account_id="acc_demo_main",
                account_alias="demo",
                masked_email="user****@example.com",
                status=AccountStatus.ACTIVE,
                session_storage_path="/tmp/acc_demo_main",
                created_at=now,
            ),
            AccountRecord(
                account_id="acc_real_active",
                account_alias="user****@example.com",
                masked_email="user****@example.com",
                status=AccountStatus.ACTIVE,
                session_storage_path="/tmp/acc_real_active",
                created_at=now,
                last_validated_at=now,
            ),
        ]
    )
    snapshot_path = app.state.container.settings.runtime_local_connector_dir / "acc_real_active.json"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(
            {
                "session_remaining_pct": 85,
                "session_reset_at": "2026-04-22T15:41:04+08:00",
                "weekly_remaining_pct": 98,
                "weekly_reset_at": "2026-04-29T10:41:04+08:00",
                "updated_at": "2026-04-22T14:54:44+08:00",
            }
        ),
        encoding="utf-8",
    )

    app.state.container.usage_sync_coordinator.refresh("acc_real_active")

    response = client.get("/api/v1/dashboard?account_id=acc_demo_main")

    assert response.status_code == 200
    payload = response.json()
    assert payload["account"]["account_id"] == "acc_real_active"
    assert payload["metrics"][0]["remaining_pct"] == 85


@pytest.mark.parametrize("action", ["settings", "redetect", "login"])
def test_antigravity_management_is_local_only(app, action):
    path = "/api/v1/providers/antigravity/" + action
    remote = TestClient(app, client=("192.0.2.10", 54321))
    assert remote.post(path, json={}).status_code == 403
    assert local_client(app).post(path, json={}, headers={"Origin": "https://outside.example"}).status_code == 403


def test_aggregate_preserves_codex_top_level_and_excludes_internal_data(app, agy_stub, monkeypatch):
    container = app.state.container
    account_id = _create_account_with_context(app)
    codex = container.usage_sync_coordinator.refresh(account_id)
    agy = container.antigravity_sync_coordinator
    monkeypatch.setattr(agy, "_connector", agy_stub)
    agy.update_preferences(enabled=True)
    agy.refresh()
    dashboard = container.get_aggregated_dashboard()
    assert dashboard.model_dump(exclude={"providers"}) == codex.model_dump(exclude={"providers"})
    assert not codex.providers
    payload = TestClient(app, client=("192.0.2.10", 54321)).get("/api/v1/dashboard").json()
    assert set(payload["providers"]) == {"codex", "antigravity"}
    assert payload["providers"]["codex"]["summary"] == payload["summary"]
    assert payload["providers"]["codex"]["groups"][0]["metrics"][0]["remaining_pct"] == 86
    assert payload["providers"]["antigravity"]["groups"][0]["metrics"][0]["remaining_pct"] == 45
    assert payload["providers"]["antigravity"]["account_label"] == "test****@example.test"
    assert agy_stub.check_login_status.return_value.identity_key not in json.dumps(payload)


def test_public_dashboard_whitelists_every_level_even_with_future_fields(app):
    from pydantic import BaseModel, ConfigDict
    from app.routes.api_routes import _public_dashboard

    class ExtendedDashboard(BaseModel):
        model_config = ConfigDict(extra="allow")

    payload = app.state.container.get_aggregated_dashboard().model_dump(mode="json")
    private = {"identity_key": "secret", "raw_cli_output": "private", "path": "/Users/private"}
    payload.update(private)
    payload["account"] = dict(account_id="acc_1", status="active", masked_email="person@example.org", **private)
    payload["summary"].update(private)
    payload["reset_credits"] = dict(available_count=1, **private)
    metric = dict(label="Quota", remaining_pct=55, source_detail="/Users/private/file", **private)
    payload["metrics"] = [metric]
    payload["detail_links"] = [dict(label="Hidden", url="file:///Users/private", **private)]
    payload["providers"]["secret"] = private
    for provider in list(payload["providers"].values())[:2]:
        provider.update(private)
        provider["account_label"] = "person@example.org"
        provider["summary"].update(private)
        provider["reset_credits"] = payload["reset_credits"]
        provider["message"] = "token leaked to /Users/private/secret"
        provider["groups"] = [dict(label="Group", group_id="fixture", metrics=[metric], **private)]
    public = _public_dashboard(ExtendedDashboard.model_validate(payload))
    text = json.dumps(public)
    assert "pers****@example.org" in text
    for forbidden in ("secret", "identity_key", "person@", "/Users", "raw_cli_output", "private"):
        assert forbidden not in text
    assert public["providers"]["antigravity"]["groups"][0]["metrics"][0]["remaining_pct"] == 55

    from app.routes.api_routes import _is_forbidden_public_text
    assert not _is_forbidden_public_text("label", "Claude/GPT")
    assert not _is_forbidden_public_text("label", "Claude/GPT · 5h")
    assert _is_forbidden_public_text("label", "/Users/private")
    assert _is_forbidden_public_text("label", "../secret")
    assert _is_forbidden_public_text("label", "a/b/c")
    assert _is_forbidden_public_text("message", "Claude/GPT")


def test_runtime_status_only_records_visible_viewers_and_swr_is_opt_in(app, monkeypatch):
    client = local_client(app)
    sync = app.state.container.antigravity_sync_coordinator
    calls = []
    monkeypatch.setattr(sync, "maybe_trigger_swr", lambda: calls.append(True))
    for url in ("/api/v1/runtime-status", "/api/v1/runtime-status?viewer=icon"):
        payload = client.get(url).json()
        assert payload["provider_prefs"] == {"antigravity": {"enabled": False, "refresh_mode": "10m"}}
        assert sync.last_viewer_activity_at is None
    assert client.get("/api/v1/dashboard").status_code == 200
    assert sync.last_viewer_activity_at
    sync.last_viewer_activity_at = None
    assert client.get("/dashboard").status_code == 200
    assert sync.last_viewer_activity_at
    sync.last_viewer_activity_at = None
    assert not calls
    assert client.get("/api/v1/runtime-status?viewer=panel&swr=1").status_code == 200
    assert sync.last_viewer_activity_at and calls == [True]


def test_local_antigravity_settings_diagnostics_and_login(app, monkeypatch, agy_stub):
    client = local_client(app)
    coordinator = app.state.container.antigravity_sync_coordinator
    monkeypatch.setattr(coordinator, "_connector", agy_stub)
    prefix = "/api/v1/providers/antigravity"
    for invalid in ({"refresh_mode": "2m"}, {"enabled": "false"}, {"extra": True}):
        assert client.post(prefix + "/settings", json=invalid).status_code == 422
    prefs = {"enabled": True, "refresh_mode": "5m"}
    result = client.post(prefix + "/settings", json=prefs).json()
    assert result["ok"] and result["provider_prefs"]["antigravity"] == prefs
    coordinator.refresh()
    assert client.get("/api/v1/runtime-status").json()["provider_prefs"]["antigravity"] == prefs
    response = client.post(prefix + "/redetect").json()
    assert response["ok"] and response["detected"] and response["synced"]
    assert response["provider"]["cli_version"] == "1.5.22"
    assert agy_stub.check_login_status.call_count == 2
    diagnostics = client.get("/api/v1/diagnostics").json()["items"]
    item = next(item for item in diagnostics if item["code"] == "antigravity_cli_available")
    assert item["severity"] == "ok" and item["cli_version"] == "1.5.22"
    agy_stub.start_login.return_value = True
    assert client.post(prefix + "/login").json()["ok"]
    assert not client.post(prefix + "/login").json()["ok"]


def test_runtime_swr_immediately_returns_cached_groups_while_fetching(app, agy_stub, monkeypatch):
    import threading
    from datetime import timedelta

    sync = app.state.container.antigravity_sync_coordinator
    monkeypatch.setattr(sync, "_connector", agy_stub)
    sync.update_preferences(enabled=True)
    snapshot = sync.refresh()
    later = snapshot.summary.last_success_at + timedelta(seconds=690)
    monkeypatch.setattr(sync, "_now", lambda: later)
    release = threading.Event()

    def blocked():
        assert release.wait(2)
        return snapshot.groups

    agy_stub.fetch_usage.side_effect = blocked
    client = local_client(app)
    try:
        response = client.get("/api/v1/runtime-status?viewer=panel&swr=1").json()
        pending = response["dashboard"]["providers"]["antigravity"]
        assert pending["syncing"] and pending["state"] == "ready"
        assert pending["groups"][0]["metrics"][0]["remaining_pct"] == 45
        assert client.get("/api/v1/runtime-status").json()["dashboard"]["providers"]["antigravity"]["syncing"]
    finally:
        release.set()
    assert sync.refresh().state.value == "ready"
    assert agy_stub.fetch_usage.call_count == 2


def test_refresh_both_providers_in_parallel_and_report_partial_success(app, agy_stub, monkeypatch):
    import threading
    from datetime import timedelta

    container = app.state.container
    sync = container.antigravity_sync_coordinator
    monkeypatch.setattr(sync, "_connector", agy_stub)
    sync.update_preferences(enabled=True)
    snapshot = sync.refresh()
    later = snapshot.summary.last_success_at + timedelta(seconds=30)
    monkeypatch.setattr(sync, "_now", lambda: later)
    barrier = threading.Barrier(2, timeout=2)

    def codex_failed(account_id=None):
        barrier.wait()
        raise RuntimeError("private Codex data")

    def agy_success():
        barrier.wait()
        return snapshot.groups

    monkeypatch.setattr(container.usage_sync_coordinator, "refresh", codex_failed)
    agy_stub.fetch_usage.side_effect = agy_success
    result = local_client(app).post("/api/v1/dashboard/refresh").json()
    assert result["state"] == "empty" and not result["metrics"]
    assert result["refresh_results"]["codex"]["ok"] is False
    assert result["refresh_results"]["antigravity"]["ok"] is True
    assert not result["refresh_results"]["antigravity"]["cached"]
    assert "private Codex data" not in json.dumps(result)


def test_logout_clears_only_codex_and_does_not_disable_antigravity(app, monkeypatch, agy_stub):
    _create_account_with_context(app)
    container = app.state.container
    sync = container.antigravity_sync_coordinator
    monkeypatch.setattr(sync, "_connector", agy_stub)
    sync.update_preferences(enabled=True)
    sync.refresh()
    client = local_client(app)
    before = client.post("/api/v1/dashboard/refresh").json()
    assert before["refresh_results"]["antigravity"]["cached"]
    assert before["state"] == "ready"
    assert client.post("/api/v1/account-session/logout").status_code == 200
    after = client.get("/api/v1/dashboard").json()
    assert after["state"] == "empty" and after["account"] is None
    assert after["providers"]["antigravity"] == before["providers"]["antigravity"]
    assert container.antigravity_snapshot_store.snapshot_path.exists()


def test_dashboard_html_applies_same_public_sanitization_as_json(app, monkeypatch):
    from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot

    container = app.state.container
    raw = container.get_aggregated_dashboard()
    dirty = raw.model_copy(update={
        "message": "error at /Users/private/secret.json for rawperson@example.org",
        "providers": {
            **raw.providers,
            "antigravity": ProviderSnapshot(
                provider_id="antigravity",
                label="Antigravity",
                enabled=True,
                availability="available",
                state=PageState.ERROR,
                account_label="rawperson@example.org",
                message="failed reading /Users/private/key.pem",
                summary=DashboardSummary(source_type="cli", source_detail="/Users/private/bin/agy"),
            ),
        },
    })
    monkeypatch.setattr(container, "get_aggregated_dashboard", lambda **_kwargs: dirty)
    html = TestClient(app, client=("192.0.2.10", 54321)).get("/dashboard").text
    assert "/Users/private" not in html
    assert "rawperson@example.org" not in html
    assert "rawp****@example.org" in html


@pytest.mark.parametrize("fast", ["codex", "antigravity"])
def test_ten_viewers_manual_and_timers_share_jobs_and_publish_independently(app, agy_stub, monkeypatch, fast):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    container = app.state.container
    _create_account_with_context(app)
    codex, agy = container.usage_sync_coordinator, container.antigravity_sync_coordinator
    monkeypatch.setattr(agy, "_connector", agy_stub)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(codex, "_now", lambda: now)
    monkeypatch.setattr(agy, "_now", lambda: now)
    agy.start()
    agy.update_preferences(enabled=True)
    agy.refresh()
    codex.refresh()
    codex.start()
    agy_stub.fetch_usage.reset_mock()
    original = container.usage_service.prepare_dashboard
    calls = []
    releases = {name: threading.Event() for name in ("codex", "antigravity")}
    slow = next(name for name in releases if name != fast)

    def prepare(account_id):
        calls.append(account_id)
        assert releases["codex"].wait(5)
        return original(account_id)

    def fetch():
        assert releases["antigravity"].wait(5)
        return agy_stub.fetch_usage.return_value

    monkeypatch.setattr(container.usage_service, "prepare_dashboard", prepare)
    agy_stub.fetch_usage.side_effect = fetch
    now += timedelta(seconds=720)
    barrier = threading.Barrier(10, timeout=3)

    def read(i):
        client = local_client(app)
        barrier.wait()
        if i % 2:
            return client.post("/api/v1/dashboard/refresh?async_mode=1").json()
        if i == 0:
            codex.web_event("wake")
            return client.get("/api/v1/runtime-status?viewer=panel&swr=1").json()["dashboard"]
        return client.get("/api/v1/dashboard?swr=1").json()

    client = local_client(app)
    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(pool.map(read, range(10)))
        assert len(calls) == agy_stub.fetch_usage.call_count == 1
        ids = {}
        for response in responses:
            assert "identity_key" not in json.dumps(response) and "session_storage_path" not in json.dumps(response)
            for name, provider in response["providers"].items():
                assert provider["syncing"] and provider["attempt_status"] == "running"
                assert provider["state"] == ("stale" if name == "codex" else "ready") and provider["groups"]
                assert ids.setdefault(name, provider["attempt_id"]) == provider["attempt_id"]
                if "refresh_requests" in response:
                    admission = response["refresh_requests"][name]
                    assert set(admission) == {"status", "attempt_id", "retry_after_seconds"}
                    assert admission["status"] in ("started", "joined") and admission["attempt_id"] == ids[name]
        for name in (fast, slow):
            releases[name].set()
            deadline = time.monotonic() + 2
            while True:
                providers = client.get("/api/v1/dashboard").json()["providers"]
                if not providers[name]["syncing"]:
                    break
                assert time.monotonic() < deadline
            assert providers[name]["attempt_id"] == ids[name]
            assert providers[name]["attempt_status"] == "success"
            if name == fast:
                assert providers[slow]["syncing"]
        assert len(calls) == agy_stub.fetch_usage.call_count == 1
    finally:
        for event in releases.values():
            event.set()


def test_dashboard_swr_opt_in_both_sources_and_async_admission_whitelist(app, monkeypatch):
    container = app.state.container
    client = local_client(app)
    calls = []
    for name, source in (("codex", container.usage_sync_coordinator),
                         ("antigravity", container.antigravity_sync_coordinator)):
        monkeypatch.setattr(source, "maybe_trigger_swr", lambda *a, n=name: calls.append(n))
        monkeypatch.setattr(source, "trigger_refresh", lambda *a: {
            "status": "backoff", "retry_after_seconds": 10, "identity_key": "private",
        })
    client.get("/api/v1/dashboard")
    assert calls == []
    client.get("/api/v1/dashboard?swr=1")
    assert calls == ["codex", "antigravity"]
    payload = client.post("/api/v1/dashboard/refresh?async_mode=1").json()
    assert all(item == {"status": "backoff", "attempt_id": None, "retry_after_seconds": 10}
               for item in payload["refresh_requests"].values())
    assert not any(p["syncing"] for p in payload["providers"].values())
    assert "private" not in json.dumps(payload)
