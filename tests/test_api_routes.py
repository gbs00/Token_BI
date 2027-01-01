from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.models.account import AccountRecord, AccountStatus
from app.models.browser_session import BrowserSessionSnapshot, BrowserSessionState
from app.services.source_errors import AccountMismatchError, AnalyticsPageChangedError
from app.services.usage_connectors import ConnectorNetworkError, ConnectorTimeoutError, UsageConnectorResult


def local_client(app):
    return TestClient(app, client=("127.0.0.1", 54321), base_url="http://127.0.0.1")


def _wait_for_workers(agy, codex=None):
    # Wait for actual completion without starting another refresh or invalidating a job.
    with agy._condition:
        agy_done = agy._condition.wait_for(lambda: agy._job is None, timeout=5)
    codex_done = codex is None or codex._fetch_done.wait(5)
    assert agy_done and codex_done, f"Workers still running: {agy_done=}, {codex_done=}"


@pytest.mark.parametrize("host", [
    "127.0.0.1/api/v1/dashboard?", "localhost/api/v1/health#", "localhost/api/v1/dashboard/refresh?",
    "outside.example@localhost", "localhost:bad", "localhost:65536", "localhost:",
    "[::1]extra", "[::1", "::1", "localhost\\evil", "local host", "localhost%2f", "a..b",
])
def test_invalid_host_rejected_on_public_and_management_routes(app, host):
    local = local_client(app)
    remote = TestClient(app, client=("192.0.2.10", 54321))
    for client, path in ((local, "/api/v1/accounts"), (remote, "/api/v1/runtime-status"),
                         (remote, "/api/v1/dashboard"), (remote, "/api/v1/health")):
        assert client.get(path, headers={"Host": host}).status_code == 403
    assert remote.post("/api/v1/account-session/logout", headers={"Host": host}).status_code == 403
    assert remote.post("/api/v1/dashboard/refresh", headers={"Host": host}).status_code == 403


def test_route_access_after_path_normalization(app):
    remote = TestClient(app, client=("192.0.2.10", 54321), base_url="http://localhost:8787")
    for path in ("/api/v1/%61ccounts", "/api/v1/dashboard/../accounts", "/api/v1/runtime-status/"):
        assert remote.get(path, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    for path in ("/api/v1/dashboard/refresh/", "/api/v1/%64ashboard%2Frefresh"):
        assert remote.post(path, headers={"Origin": "https://outside.example"}).status_code == 403
        assert remote.post(path, headers={"Origin": "http://localhost:8787"}).status_code == 200
    assert remote.get("/api/v1/%64ashboard").status_code == 200
    local = local_client(app)
    assert local.get("/api/v1/accounts", headers={"Host": "[::1]:8787"}).status_code == 200
    for header in ("Host", "Origin"):
        assert local.get("/api/v1/accounts", headers=[
            (header, "localhost" if header == "Host" else "http://localhost"), (header, "outside.example"),
        ]).status_code == 403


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


@pytest.mark.parametrize("case", ["same", "changed", "revoked", "restart", "logout", "pending"])
def test_offline_relogin_only_preserves_a_confirmed_live_oauth_account(app, monkeypatch, case):
    from app.services.usage_connectors import CodexOAuthConnector
    from app.services.usage_sync_coordinator import UsageSyncCoordinator
    from test_usage_connectors import _build_unsigned_jwt

    container = app.state.container
    path = container.settings.codex_auth_paths[0]
    offline = False

    def login(email):
        path.write_text(json.dumps({"tokens": {"access_token": _build_unsigned_jwt({"email": email})}}))

    def get(*_args):
        if offline:
            raise ConnectorNetworkError("offline")
        return {"weekly_remaining_pct": 77}

    login("same.one@example.test")
    manager = container.usage_connector_manager
    monkeypatch.setattr(manager, "_connectors", [CodexOAuthConnector(auth_paths=[path], http_get=get)])
    client = local_client(app)
    assert client.post("/api/v1/account-session/login").json()["ok"]
    before = client.get("/api/v1/dashboard").json()
    assert before["metrics"][0]["remaining_pct"] == 77
    offline = True
    assert client.post("/api/v1/dashboard/refresh").json()["metrics"] == before["metrics"]
    if case in {"changed", "revoked"}:
        login("same.two@example.test")
        if case == "revoked":
            assert not client.get("/api/v1/dashboard").json()["metrics"]
            login("same.one@example.test")
        monkeypatch.setattr(manager, "network_available", lambda: False)
    elif case == "restart":
        restored = UsageSyncCoordinator(container.usage_service, container.latest_dashboard_store)
        monkeypatch.setattr(container, "usage_sync_coordinator", restored)
    elif case == "logout":
        container.usage_sync_coordinator.disconnect()
    elif case == "pending":
        container.account_service.update_account_status(before["account"]["account_id"], "pending")

    result = client.post("/api/v1/account-session/login").json()
    assert not result["ok"] and result["action"] == "resume"
    after = client.get("/api/v1/dashboard").json()
    if case == "same":
        assert after["state"] == "stale" and after["metrics"] == before["metrics"]
        assert after["summary"]["last_success_at"] == before["summary"]["last_success_at"]
    else:
        assert after["metrics"] == after["providers"]["codex"]["groups"] == []
        assert after["summary"]["last_success_at"] is None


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
                status=AccountStatus.PENDING,
                session_storage_path="/tmp/acc_real_active",
                created_at=now,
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


def _assert_codex_history_hidden(app, monkeypatch, previous_etag):
    from scripts import control_panel

    client = TestClient(app, client=("192.0.2.10", 54321))
    response = client.get("/api/v1/dashboard", headers={"If-None-Match": previous_etag})
    assert response.status_code == 200 and response.headers["etag"] != previous_etag
    html = client.get("/dashboard").text
    for marker in ("data-metric-card=", "data-reset-credits", "data-reset-at=", "data-updated-at=", "86%", "72%"):
        assert marker not in html
    local = local_client(app)
    runtime = local.get("/api/v1/runtime-status?viewer=panel").json()
    assert not runtime["usage"]["has_data"]
    assert runtime["usage"]["updated_at"] is runtime["usage"]["source_updated_at"] is None
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_runtime_status", lambda: local.get("/api/v1/runtime-status").json())
    assert control_panel._tray_status_payload()["dashboard"]["metrics"] == []
    for result in (response.json(), runtime["dashboard"], client.post("/api/v1/dashboard/refresh").json(),
                   client.post("/api/v1/dashboard/refresh?async_mode=1").json()):
        codex = result["providers"]["codex"]
        assert result["metrics"] == codex["groups"] == []
        for section in (result, codex):
            assert section["reset_credits"] is None
            assert all(section["summary"][key] is None for key in ("updated_at", "last_success_at", "last_attempt_at"))


@pytest.mark.parametrize("reason", ["pending", "expired", "invalid", "source_changed", "mismatch"])
def test_codex_unconfirmed_history_stays_private_across_restart_and_offline_retry(app, monkeypatch, reason):
    from app.services.usage_sync_coordinator import UsageSyncCoordinator

    account_id = _create_account_with_context(app)
    container = app.state.container
    path = container.settings.runtime_local_connector_dir / f"{account_id}.json"
    data = json.loads(path.read_text())
    data["rate_limit_reset_credits"] = {"available_count": 1, "credits": [
        {"id": "reset-1", "reset_type": "codex_rate_limits", "status": "available", "expires_at": "2031-01-01T00:00:00Z"},
    ]}
    path.write_text(json.dumps(data))
    sync = container.usage_sync_coordinator
    ready = sync.refresh(account_id)
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    assert before.json()["reset_credits"]["expires_at"] and before.json()["metrics"]
    assert "data-reset-credits" in client.get("/dashboard").text
    failure = ConnectorNetworkError("offline")

    def fail(_account):
        raise failure

    monkeypatch.setattr(container.usage_connector_manager, "fetch_usage", fail)
    if reason in {"source_changed", "mismatch"}:
        failure = AccountMismatchError("mismatch") if reason == "mismatch" else AnalyticsPageChangedError("changed")
        assert sync.refresh().state.value == "source_changed"
    else:
        container.account_service.update_account_status(account_id, reason)
    assert sync.get_dashboard().metrics == ready.metrics  # Private recovery cache stays intact.
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])

    failure = ConnectorNetworkError("offline")
    sync.resume()
    assert sync.refresh().state.value == "stale"
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])
    restored = UsageSyncCoordinator(container.usage_service, container.latest_dashboard_store)
    monkeypatch.setattr(container, "usage_sync_coordinator", restored)
    assert restored.get_dashboard().metrics == ready.metrics
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])

    def revalidated(_account):
        return UsageConnectorResult("wkwebview", "web_session", "wkwebview_json", {
            **data, "account_identity_key": "a" * 64,
        })

    monkeypatch.setattr(container.usage_connector_manager, "fetch_usage", revalidated)
    restored.resume()
    assert restored.refresh().state.value == "ready"
    recovered = client.get("/api/v1/dashboard").json()
    assert recovered["summary"]["connector_name"] == "wkwebview"
    assert recovered["metrics"] == [
        {**metric, "source_type": "web_session", "source_detail": "wkwebview_json"}
        for metric in before.json()["metrics"]
    ]


def test_same_account_network_error_keeps_public_codex_quota(app, monkeypatch):
    account_id = _create_account_with_context(app)
    container = app.state.container
    container.usage_sync_coordinator.refresh(account_id)
    client = local_client(app)
    ready = client.get("/api/v1/dashboard").json()

    def offline(_account):
        raise ConnectorNetworkError("offline")

    monkeypatch.setattr(container.usage_connector_manager, "fetch_usage", offline)
    stale = client.post("/api/v1/dashboard/refresh").json()
    assert stale["state"] == "stale" and stale["metrics"] == ready["metrics"]
    assert stale["providers"]["codex"]["groups"] == ready["providers"]["codex"]["groups"]
    assert stale["summary"]["last_success_at"] == ready["summary"]["last_success_at"]
    assert "86%" in client.get("/dashboard").text


@pytest.mark.parametrize("reason", ["fallback_mismatch", "secondary_expired", "expired_write_failed"])
def test_codex_identity_failure_cannot_be_masked_by_another_error(app, monkeypatch, reason):
    from app.services.source_errors import SessionExpiredError
    from app.services.usage_connectors import ConnectorChainError, ConnectorFailure, ConnectorFailureCategory

    container = app.state.container
    container.usage_sync_coordinator.refresh(_create_account_with_context(app))
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    assert before.json()["metrics"]

    def fail(_account):
        if reason == "expired_write_failed":
            raise SessionExpiredError("expired")
        primary = ConnectorFailure("codex_cli_rpc", ConnectorFailureCategory.NETWORK_ERROR, "Network", "offline")
        if reason == "secondary_expired":
            alternate = ConnectorFailure("codex_oauth", ConnectorFailureCategory.AUTH_REQUIRED, "SessionExpired", "expired")
        else:
            alternate = ConnectorFailure("wkwebview", ConnectorFailureCategory.ACCOUNT_MISMATCH, "AccountMismatch", "changed")
        raise ConnectorChainError(primary, [primary, alternate])

    def write_failed(*_args, **_kwargs):
        raise OSError("fixture write failure")

    monkeypatch.setattr(container.usage_connector_manager, "fetch_usage", fail)
    monkeypatch.setattr(container.usage_service, "mark_account_expired", write_failed)
    assert client.post("/api/v1/dashboard/refresh").json()["metrics"] == []
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])


@pytest.mark.parametrize("mode", ["offline", "cooldown", "fallback"])
@pytest.mark.parametrize("identity", ["changed", "expired", "unknown", "removed", "same"])
def test_oauth_identity_checked_before_offline_cooldown_and_local_fallback(app, monkeypatch, mode, identity):
    import time
    from app.services.usage_connectors import CodexOAuthConnector, LocalCodexConnector
    from test_usage_connectors import _build_unsigned_jwt

    container = app.state.container
    account_id = _create_account_with_context(app)
    manager = container.usage_connector_manager
    path = container.settings.codex_auth_paths[0]
    calls = []

    def login(**claims):
        path.write_text(json.dumps({"tokens": {"access_token": _build_unsigned_jwt(claims)}}))

    def get(*_args):
        calls.append(1)
        if len(calls) > 1:
            raise ConnectorNetworkError("offline")
        return {"weekly_remaining_pct": 72}

    login(email="same.one@example.test")
    monkeypatch.setattr(manager, "_connectors", [
        CodexOAuthConnector(auth_paths=[path], http_get=get),
        LocalCodexConnector(container.settings.runtime_local_connector_dir),
    ])
    ready = container.usage_sync_coordinator.refresh(account_id)
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    assert ready.account.identity_key and ready.metrics
    if identity == "changed":
        login(email="same.two@example.test")
    elif identity == "expired":
        login(email="same.one@example.test", exp=1)
    elif identity == "unknown":
        login(sub="unknown")
    elif identity == "removed":
        path.unlink()
    monkeypatch.setattr(manager, "network_available", lambda: mode != "offline")
    if mode == "cooldown":
        monkeypatch.setattr(manager, "_rate_limited_account", ready.account.identity_key)
        monkeypatch.setattr(manager, "_rate_limited_until", time.monotonic() + 60)
    result = client.post("/api/v1/dashboard/refresh").json()
    assert container.account_service.preferred_account().identity_key == ready.account.identity_key
    assert len(calls) == (2 if identity == "same" and mode == "fallback" else 1)
    if identity == "same":
        assert result["metrics"] == before.json()["metrics"]
        assert result["summary"]["last_success_at"] == before.json()["summary"]["last_success_at"]
        return
    assert result["metrics"] == result["providers"]["codex"]["groups"] == []
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])


@pytest.mark.parametrize("failure", ["429", "network", "immediate_retry"])
@pytest.mark.parametrize("identity", ["changed", "removed", "expired", "same"])
def test_oauth_visibility_during_coordinator_backoff_and_retry(app, monkeypatch, failure, identity):
    import httpx
    from app.services.usage_connectors import CodexOAuthConnector
    from test_usage_connectors import _build_unsigned_jwt

    container = app.state.container
    sync = container.usage_sync_coordinator
    manager = container.usage_connector_manager
    path = container.settings.codex_auth_paths[0]
    calls = []

    def login(email="same.one@example.test", **extra):
        token = _build_unsigned_jwt({"email": email, **extra})
        path.write_text(json.dumps({"tokens": {"access_token": token}}))

    def change_credentials():
        if identity == "removed":
            path.unlink()
        elif identity == "expired":
            login(exp=1)
        else:
            login("same.two@example.test" if identity == "changed" else "same.one@example.test")

    def respond(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(200, json={"weekly_remaining_pct": 72, "rate_limit_reset_credits": {"available_count": 0}})
        if failure == "429":
            return httpx.Response(429, headers={"Retry-After": "120"})
        if failure == "immediate_retry":
            raise httpx.ReadTimeout("timeout")
        raise httpx.ConnectError("offline")

    def wait_for_retry(_delay):
        change_credentials()
        monkeypatch.setattr(manager, "network_available", lambda: False)
        return True

    login()
    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(manager, "_connectors", [CodexOAuthConnector(
        auth_paths=[path], usage_url="https://fixture.test/usage",
    )])
    monkeypatch.setattr(sync, "_wait_for_retry", wait_for_retry)
    assert sync.refresh().metrics
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    assert before.json()["metrics"]
    failed = client.post("/api/v1/dashboard/refresh").json()
    assert sync.trigger_refresh()["status"] == "backoff"
    if failure != "immediate_retry":
        assert failed["metrics"] == before.json()["metrics"]
        change_credentials()
    else:
        assert bool(failed["metrics"]) == (identity == "same")
    if identity == "same":
        assert client.post("/api/v1/dashboard/refresh").json()["metrics"] == before.json()["metrics"]
    else:
        _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])
    assert calls == ["/usage", "/usage"]


def test_cached_oauth_expires_without_rereading_tokens_or_contacting_upstream(app, monkeypatch):
    import time
    from types import SimpleNamespace
    from app.services import usage_connectors
    from test_usage_connectors import _build_unsigned_jwt

    container = app.state.container
    path = container.settings.codex_auth_paths[0]
    expiry = int(time.time()) + 600
    token = _build_unsigned_jwt({"email": "test@example.test", "exp": expiry})
    path.write_text(json.dumps({"tokens": {"access_token": token}}))
    connector = usage_connectors.CodexOAuthConnector(auth_paths=[path], http_get=lambda *_: {"weekly_remaining_pct": 72})
    monkeypatch.setattr(container.usage_connector_manager, "_connectors", [connector])
    assert container.usage_sync_coordinator.refresh().metrics
    client = local_client(app)
    monkeypatch.setattr(connector, "_read_auth_tokens", lambda: pytest.fail("unchanged credentials were reread"))
    before = client.get("/api/v1/dashboard")
    assert before.json()["metrics"] and "72%" in client.get("/dashboard").text
    monkeypatch.setattr(usage_connectors, "time", SimpleNamespace(time=lambda: expiry + 1))
    response = client.get("/api/v1/dashboard", headers={"If-None-Match": before.headers["etag"]})
    assert response.status_code == 200 and response.json()["metrics"] == []
    assert response.json()["summary"]["last_success_at"] is None
    assert "72%" not in client.get("/dashboard").text


@pytest.mark.parametrize("restored", [False, True])
def test_public_read_rechecks_oauth_when_sync_commits_during_local_check(app, monkeypatch, wait_release, restored):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app.services.usage_connectors import CodexOAuthConnector
    from test_usage_connectors import _build_unsigned_jwt

    container = app.state.container
    sync = container.usage_sync_coordinator
    path = container.settings.codex_auth_paths[0]
    login = json.dumps({"tokens": {"access_token": _build_unsigned_jwt({"email": "test@example.test"})}})
    path.write_text(login)
    fetching, finish_fetch = threading.Event(), threading.Event()
    checked, finish_check = threading.Event(), threading.Event()
    values = iter([72, 39])
    checks = []
    original = container.usage_service.matches_local_oauth

    def get(*_args):
        remaining = next(values)
        if remaining == 39:
            fetching.set()
            wait_release(finish_fetch, timeout=5)
        return {"weekly_remaining_pct": remaining}

    def check(key):
        valid = original(key)
        checks.append(valid)
        if len(checks) == 1:
            checked.set()
            wait_release(finish_check, timeout=5)
        return valid

    monkeypatch.setattr(container.usage_connector_manager, "_connectors", [
        CodexOAuthConnector(auth_paths=[path], http_get=get),
    ])
    assert sync.refresh().metrics[0].remaining_pct == 72
    monkeypatch.setattr(container.usage_service, "matches_local_oauth", check)
    client = local_client(app)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            future = pool.submit(sync.refresh)
            assert fetching.wait(2)
            path.unlink()
            response = pool.submit(client.get, "/api/v1/dashboard")
            assert checked.wait(2) and checks == [False]
            if restored:
                path.write_text(login)
            finish_fetch.set()
            assert future.result(timeout=2).metrics[0].remaining_pct == 39
        finally:
            finish_fetch.set()
            finish_check.set()
        result = response.result(timeout=2).json()
    if restored:
        assert result["metrics"][0]["remaining_pct"] == 39
    else:
        assert result["metrics"] == result["providers"]["codex"]["groups"] == []
        assert result["summary"]["last_success_at"] is None
    assert checks == [False, restored]


@pytest.mark.parametrize("with_history", [True, False])
def test_cli_account_switch_hides_history_during_immediate_retry(app, monkeypatch, with_history):
    from app.services.usage_connectors import CodexCliRpcConnector, LocalCodexConnector

    container = app.state.container
    sync = container.usage_sync_coordinator
    account_id = _create_account_with_context(app)
    if with_history:
        sync.refresh(account_id)
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    emails = iter(["same.one@example.test", "same.two@example.test"])
    retry_reads = []

    def rpc(method, _params):
        if retry_reads:
            raise ConnectorNetworkError("offline")
        if method == "account/read":
            return {"account": {"email": next(emails)}}
        return {"weekly_remaining_pct": 32}

    def retry(_delay):
        retry_reads.append(client.get("/api/v1/dashboard").json()["metrics"])
        return True

    monkeypatch.setattr(container.usage_connector_manager, "_connectors", [
        CodexCliRpcConnector(rpc_client=rpc), LocalCodexConnector(container.settings.runtime_local_connector_dir),
    ])
    monkeypatch.setattr(sync, "_wait_for_retry", retry)
    assert client.post("/api/v1/dashboard/refresh").json()["metrics"] == []
    assert retry_reads == [[]]
    if with_history:
        _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])
    else:
        assert container.account_service.preferred_account().status == AccountStatus.PENDING
        assert not container.latest_dashboard_store.snapshot_path.exists()


class _VerifiedCodexWebSession:
    def fetch_usage(self, _account):
        return {"category": "success", "identity": {"key": "a" * 64, "masked": "test****@example.test"},
                "usage": {"weekly_remaining_pct": 39}}


@pytest.mark.parametrize("finish", ["verified", "timeout"])
def test_identity_is_revoked_before_blocked_fallback_and_survives_timeout(app, monkeypatch, wait_release, finish):
    import threading
    from app.services.source_errors import SessionExpiredError
    from app.services.usage_connectors import WebSessionConnector

    container = app.state.container
    sync = container.usage_sync_coordinator
    sync.refresh(_create_account_with_context(app))
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    assert before.json()["metrics"]
    entered, release = threading.Event(), threading.Event()

    class Expired:
        name = "codex_oauth"

        def fetch_usage(self, _account):
            raise SessionExpiredError("expired")

    class Web(_VerifiedCodexWebSession):
        def fetch_usage(self, _account):
            entered.set()
            wait_release(release, timeout=5)
            return super().fetch_usage(_account)

    manager = container.usage_connector_manager
    monkeypatch.setattr(manager, "_connectors", [Expired(), WebSessionConnector(Web())])
    monkeypatch.setattr(sync, "MANUAL_COOLDOWN_SECONDS", 0)
    assert sync.trigger_refresh()["status"] == "started"
    job = sync._job
    try:
        assert entered.wait(2)
        during = client.get("/api/v1/dashboard").json()
        assert during["providers"]["codex"]["syncing"] and not during["metrics"]
        assert not client.post("/api/v1/dashboard/refresh?async_mode=1").json()["metrics"]
        assert "86%" not in client.get("/dashboard").text
        if finish == "timeout":
            sync._expire(job)
            _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])
    finally:
        release.set()
        assert job.drained.wait(2)
    public = client.get("/api/v1/dashboard").json()
    if finish == "timeout":
        assert not public["metrics"] and public["summary"]["last_success_at"] is None
    else:
        assert public["metrics"][0]["remaining_pct"] == 39


@pytest.mark.parametrize("superseded,limited", [(False, False), (True, False), (True, True)])
def test_late_failure_only_affects_the_matching_attempt(app, monkeypatch, wait_release, superseded, limited):
    import threading
    from app.services.source_errors import SessionExpiredError
    from app.services.usage_connectors import ConnectorRateLimitedError, WebSessionConnector

    container = app.state.container
    sync = container.usage_sync_coordinator
    sync.refresh(_create_account_with_context(app))
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    entered, release = threading.Event(), threading.Event()

    class LateFailure:
        name = "codex_cli_rpc"

        def fetch_usage(self, _account):
            entered.set()
            wait_release(release, timeout=5)
            if limited:
                raise ConnectorRateLimitedError("old cooldown", 120)
            raise SessionExpiredError("expired")

    manager = container.usage_connector_manager
    monkeypatch.setattr(manager, "_connectors", [LateFailure()])
    monkeypatch.setattr(sync, "MANUAL_COOLDOWN_SECONDS", 0)
    assert sync.trigger_refresh()["status"] == "started"
    job = sync._job
    try:
        assert entered.wait(2)
        sync._expire(job)
        assert client.get("/api/v1/dashboard").json()["metrics"] == before.json()["metrics"]
        if superseded:
            sync.resume()
            monkeypatch.setattr(manager, "_connectors", [WebSessionConnector(_VerifiedCodexWebSession())])
            assert sync.refresh().metrics[0].remaining_pct == 39
            assert manager.last_connector_errors == []
    finally:
        release.set()
        assert job.drained.wait(2)
    if superseded:
        assert client.get("/api/v1/dashboard").json()["metrics"][0]["remaining_pct"] == 39
        assert manager.last_connector_errors == []
        assert manager._rate_limited_account is None and manager._rate_limited_until == 0
    else:
        _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])


@pytest.mark.parametrize("status", [
    "expired", "invalid", "pending", "active", "restored", "missing", "corrupt", "save_failed",
])
def test_ineligible_local_snapshot_yields_to_verified_web_session(app, monkeypatch, status):
    from app.services.usage_connectors import LocalCodexConnector, WebSessionConnector
    from app.services.usage_sync_coordinator import UsageSyncCoordinator

    container = app.state.container
    account_id = _create_account_with_context(app)
    if status in {"restored", "missing", "corrupt", "save_failed"}:
        store = container.latest_dashboard_store
        if status == "save_failed":
            def fail_save(*_args, **_kwargs):
                raise OSError("fixture disk failure")

            monkeypatch.setattr(store, "save", fail_save)
        assert container.usage_sync_coordinator.refresh(account_id).metrics
        assert container.account_service.preferred_account().last_validated_at is not None
        if status == "missing":
            store.snapshot_path.unlink()
        elif status == "corrupt":
            store.snapshot_path.write_text("{")
        elif status == "save_failed":
            assert not store.snapshot_path.exists()
        restored = UsageSyncCoordinator(container.usage_service, store)
        assert bool(restored.get_dashboard().metrics) == (status == "restored")
        monkeypatch.setattr(container, "usage_sync_coordinator", restored)
    else:
        container.account_service.update_account_status(account_id, status, update_validation_time=status == "pending")

    monkeypatch.setattr(container.usage_connector_manager, "_connectors", [
        LocalCodexConnector(container.settings.runtime_local_connector_dir),
        WebSessionConnector(_VerifiedCodexWebSession()),
    ])
    result = local_client(app).post("/api/v1/dashboard/refresh").json()
    assert result["summary"]["connector_name"] == "wkwebview"
    assert result["metrics"][0]["remaining_pct"] == 39
    assert container.account_service.preferred_account().identity_key == "a" * 64


def test_restored_empty_metrics_never_expose_or_revalidate_old_resets(app, monkeypatch):
    from app.services.usage_sync_coordinator import UsageSyncCoordinator

    container = app.state.container
    container.usage_sync_coordinator.refresh(_create_account_with_context(app))
    client = local_client(app)
    before = client.get("/api/v1/dashboard")
    path = container.latest_dashboard_store.snapshot_path
    raw = json.loads(path.read_text())
    raw.update(metrics=[], reset_credits={"available_count": 1, "expires_at": ["2031-01-01T00:00:00Z"]})
    path.write_text(json.dumps(raw))
    restored = UsageSyncCoordinator(container.usage_service, container.latest_dashboard_store)
    monkeypatch.setattr(container, "usage_sync_coordinator", restored)
    assert restored.get_dashboard().reset_credits.available_count == 1
    _assert_codex_history_hidden(app, monkeypatch, before.headers["etag"])


def test_public_dashboard_filters_conflicting_codex_provider_without_affecting_antigravity(app, monkeypatch, agy_stub):
    from app.models.usage_snapshot import PageState
    from app.routes.api_routes import _public_dashboard

    container = app.state.container
    container.usage_sync_coordinator.refresh(_create_account_with_context(app))
    agy = container.antigravity_sync_coordinator
    monkeypatch.setattr(agy, "_connector", agy_stub)
    agy.update_preferences(enabled=True)
    agy.refresh()
    payload = container.get_aggregated_dashboard()
    assert payload.metrics and payload.providers["codex"].groups
    payload.providers["codex"].state = PageState.SOURCE_CHANGED
    public = _public_dashboard(payload)
    assert public["metrics"] == public["providers"]["codex"]["groups"] == []
    assert public["summary"]["last_success_at"] is None
    assert public["providers"]["antigravity"]["groups"][0]["metrics"][0]["remaining_pct"] == 45
    assert payload.metrics and payload.providers["codex"].groups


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
    assert agy_stub.check_login_status.call_count == 3
    diagnostics = client.get("/api/v1/diagnostics").json()["items"]
    item = next(item for item in diagnostics if item["code"] == "antigravity_cli_available")
    assert item["severity"] == "ok" and item["cli_version"] == "1.5.22"
    agy_stub.start_login.return_value = True
    assert client.post(prefix + "/login").json()["ok"]
    assert not client.post(prefix + "/login").json()["ok"]


def test_management_provider_whitelist_matches_dashboard(app, monkeypatch, agy_stub):
    from app.models.usage_snapshot import ProviderSnapshot

    class ExtendedProvider(ProviderSnapshot):
        internal_field: str = "private"

    coordinator = app.state.container.antigravity_sync_coordinator
    snapshot = ExtendedProvider(provider_id="antigravity", label="Antigravity",
                                groups=agy_stub.fetch_usage.return_value)
    monkeypatch.setattr(coordinator, "update_preferences", lambda *_: snapshot)
    monkeypatch.setattr(coordinator, "redetect", lambda: snapshot)
    expected = snapshot.model_dump(mode="json", exclude={"internal_field"})
    for action in ("settings", "redetect"):
        response = local_client(app).post("/api/v1/providers/antigravity/" + action, json={})
        assert response.status_code == 200
        assert response.json()["provider"] == expected
    dashboard = local_client(app).get("/api/v1/dashboard").json()
    for provider in dashboard["providers"].values():
        assert provider["unverified_preview"] is False


def _assert_private_history(response, login, success):
    assert response.status_code == 200
    for value in (login.masked_email, "testing@example.test", login.identity_key, "identity_key",
                  "antigravity:gemini", "Gemini Models", "45%", success.isoformat()[:19]):
        assert value not in response.text
    if response.headers["content-type"].startswith("text/html"):
        assert 'data-provider-card="antigravity"' in response.text
        return
    data = response.json()
    provider = data.get("dashboard", data)["providers"]["antigravity"]
    assert provider["account_label"] is None
    assert provider["groups"] == [] and provider["reset_credits"] is None
    assert provider["unverified_preview"] is False
    assert provider["summary"]["updated_at"] is None
    assert provider["summary"]["last_success_at"] is None


def _assert_anonymous_preview(response, login, success, availability):
    assert response.status_code == 200
    preview = response.json()["dashboard"]["providers"]["antigravity"]
    assert preview["unverified_preview"] and preview["state"] == "stale"
    assert preview["availability"] == availability
    assert preview["groups"][0]["metrics"][0]["remaining_pct"] == 45
    assert preview["account_label"] is None and login.masked_email not in response.text
    assert login.identity_key not in response.text and "identity_key" not in response.text
    for key in ("updated_at", "last_success_at"):
        assert datetime.fromisoformat(preview["summary"][key].replace("Z", "+00:00")) == success


@pytest.mark.parametrize("after_usage", [False, True])
@pytest.mark.parametrize("failure", [ConnectorTimeoutError, AnalyticsPageChangedError])
def test_warm_login_failure_limits_history_to_local_panel(app, agy_stub, monkeypatch, failure, after_usage):
    sync = app.state.container.antigravity_sync_coordinator
    login = agy_stub.check_login_status.return_value
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    monkeypatch.setattr(sync, "_now", lambda: now)
    monkeypatch.setattr(sync, "_connector", agy_stub)
    sync.update_preferences(enabled=True)
    ready = sync.refresh()
    assert ready.account_label == login.masked_email and ready.groups
    success = ready.summary.last_success_at
    now += timedelta(minutes=2)
    error = failure("unknown")
    agy_stub.check_login_status.side_effect = [login, error] if after_usage else error
    remote = TestClient(app, client=("192.0.2.10", 1234))
    local = local_client(app)
    refresh = remote.post("/api/v1/dashboard/refresh")
    _assert_private_history(refresh, login, success)
    assert refresh.json()["providers"]["antigravity"]["availability"] == "probe_failed"
    assert agy_stub.fetch_usage.call_count == (2 if after_usage else 1)
    for response in (
        remote.get("/api/v1/dashboard"), remote.get("/dashboard"),
        remote.post("/api/v1/dashboard/refresh?async_mode=1"),
        local.get("/api/v1/runtime-status"),
    ):
        _assert_private_history(response, login, success)
    _assert_anonymous_preview(local.get("/api/v1/runtime-status?viewer=panel"), login, success, "probe_failed")


@pytest.mark.parametrize("failed", [False, True])
def test_cold_history_requires_loopback_panel_until_login(app, agy_stub, monkeypatch, failed, wait_release):
    import threading

    from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot
    from app.services.antigravity_sync_coordinator import AntigravitySyncCoordinator

    container = app.state.container
    container.provider_prefs.update(enabled=True)
    store = container.antigravity_snapshot_store
    login = agy_stub.check_login_status.return_value
    success = datetime.now(timezone.utc) - timedelta(minutes=2)
    store.save(ProviderSnapshot(
        provider_id="antigravity", label="Antigravity", state=PageState.READY,
        account_label=login.masked_email, groups=agy_stub.fetch_usage.return_value,
        summary=DashboardSummary(updated_at=success, last_success_at=success),
    ), login.identity_key)
    cold = AntigravitySyncCoordinator(agy_stub, store, container.provider_prefs)
    monkeypatch.setattr(container, "antigravity_sync_coordinator", cold)
    release_login, fetching, release_usage = threading.Event(), threading.Event(), threading.Event()

    def check_login():
        wait_release(release_login, timeout=5)
        if failed:
            raise ConnectorTimeoutError("timeout")
        return login

    def fetch():
        fetching.set()
        wait_release(release_usage, timeout=5)
        return agy_stub.fetch_usage.return_value

    agy_stub.check_login_status.side_effect = check_login
    agy_stub.fetch_usage.side_effect = fetch
    local = local_client(app)
    remote = TestClient(app, client=("192.0.2.10", 1234), base_url="http://127.0.0.1")
    runtime = "/api/v1/runtime-status"
    spoof = "?viewer=panel&include_unverified_preview=true"
    cold.start()
    try:
        if failed:
            release_login.set()
            assert cold.refresh().availability == "probe_failed"
        panel = local.get(runtime + "?viewer=panel&swr=1")
        _assert_anonymous_preview(panel, login, success, "probe_failed" if failed else "detecting")
        assert remote.get(runtime + spoof).status_code == 403
        assert local.get(runtime + spoof, headers={"Host": "example.org"}).status_code == 403
        assert local.get(runtime + spoof, headers={"Origin": "https://example.org"}).status_code == 403
        for suffix in ("", "?viewer=icon", "?viewer=dashboard"):
            _assert_private_history(local.get(runtime + suffix), login, success)
        for client in (local, remote):
            _assert_private_history(client.get("/api/v1/dashboard" + spoof), login, success)
            _assert_private_history(client.get("/dashboard" + spoof), login, success)
            refresh = "/api/v1/dashboard/refresh" + spoof
            _assert_private_history(client.post(refresh + "&async_mode=1"), login, success)
            if failed:  # A synchronous refresh joins the blocked probe while still detecting.
                _assert_private_history(client.post(refresh), login, success)
        assert store.snapshot_path.exists()
        if not failed:
            release_login.set()
            assert fetching.wait(2)
            agy = remote.get("/api/v1/dashboard").json()["providers"]["antigravity"]
            assert agy["groups"] and agy["state"] == "stale" and agy["syncing"]
            assert agy["account_label"] == login.masked_email and not agy["unverified_preview"]
            html = remote.get("/dashboard").text
            assert "上次数据 · 更新中…" in html and "45%" in html and login.masked_email in html
    finally:
        release_login.set()
        release_usage.set()
        try:
            _wait_for_workers(cold, container.usage_sync_coordinator)
        finally:
            cold.stop()


@pytest.mark.parametrize("availability", ["detecting", "probe_failed"])
def test_unmarked_history_is_scrubbed_even_for_panel(app, agy_stub, monkeypatch, availability):
    container = app.state.container
    payload = container.get_aggregated_dashboard()
    agy = payload.providers["antigravity"]
    login = agy_stub.check_login_status.return_value
    success = datetime.now(timezone.utc) - timedelta(minutes=2)
    agy.enabled, agy.availability = True, availability
    agy.account_label = login.masked_email
    agy.groups = agy_stub.fetch_usage.return_value
    agy.summary.updated_at = agy.summary.last_success_at = success
    monkeypatch.setattr(container, "get_aggregated_dashboard", lambda **kwargs: payload)
    client = local_client(app)
    for path in ("/api/v1/dashboard", "/dashboard", "/api/v1/runtime-status?viewer=panel"):
        _assert_private_history(client.get(path), login, success)
    assert agy.groups and agy.summary.updated_at == success


def test_public_serialization_rejects_even_a_mislabeled_panel_preview(app, agy_stub, monkeypatch):
    from app.models.usage_snapshot import PageState

    container = app.state.container
    payload = container.get_aggregated_dashboard()
    agy = payload.providers["antigravity"]
    agy.enabled, agy.availability, agy.state = True, "available", PageState.STALE
    agy.unverified_preview = True
    login = agy_stub.check_login_status.return_value
    agy.account_label = login.masked_email
    agy.groups = agy_stub.fetch_usage.return_value
    success = datetime.now(timezone.utc) - timedelta(minutes=2)
    agy.summary.updated_at = agy.summary.last_success_at = success
    monkeypatch.setattr(container, "get_aggregated_dashboard", lambda **kwargs: payload)
    client = local_client(app)
    for response in (
        client.get("/dashboard"), client.get("/api/v1/dashboard?viewer=panel"),
        client.get("/api/v1/runtime-status"), client.get("/api/v1/runtime-status?viewer=panel"),
        client.post("/api/v1/dashboard/refresh"), client.post("/api/v1/dashboard/refresh?async_mode=1"),
    ):
        assert response.status_code == 200
        assert login.masked_email not in response.text and "antigravity:gemini" not in response.text
        assert "45%" not in response.text and success.isoformat()[:19] not in response.text
        if response.headers["content-type"].startswith("application/json"):
            data = response.json()
            assert "antigravity" not in data.get("dashboard", data)["providers"]


def test_runtime_swr_immediately_returns_cached_groups_while_fetching(app, agy_stub, monkeypatch, wait_release):
    import threading

    sync = app.state.container.antigravity_sync_coordinator
    monkeypatch.setattr(sync, "_connector", agy_stub)
    sync.update_preferences(enabled=True)
    snapshot = sync.refresh()
    later = snapshot.summary.last_success_at + timedelta(seconds=690)
    monkeypatch.setattr(sync, "_now", lambda: later)
    release = threading.Event()

    def blocked():
        wait_release(release, timeout=5)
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
        _wait_for_workers(sync)
    assert sync.get_snapshot().state.value == "ready"
    assert agy_stub.fetch_usage.call_count == 2


def test_refresh_both_providers_in_parallel_and_report_partial_success(app, agy_stub, monkeypatch):
    import threading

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
def test_ten_viewers_manual_and_timers_share_jobs_and_publish_independently(app, agy_stub, monkeypatch, fast, wait_release):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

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
        wait_release(releases["codex"], timeout=5)
        return original(account_id)

    def fetch():
        wait_release(releases["antigravity"], timeout=5)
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
        _wait_for_workers(agy, codex)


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


def test_dashboard_etag_returns_304_until_state_changes_and_runtime_is_no_store(app):
    client = local_client(app)
    first = client.get("/api/v1/dashboard")
    assert first.status_code == 200
    etag = first.headers.get("etag")
    assert etag and etag.startswith('"')
    assert first.headers.get("cache-control") == "private, no-cache"

    for header in (etag, f"W/{etag}", f'"other", {etag}', "*"):
        cached = client.get("/api/v1/dashboard", headers={"If-None-Match": header})
        assert cached.status_code == 304
        assert cached.content == b""
        assert cached.headers.get("etag") == etag

    runtime = client.get("/api/v1/runtime-status?viewer=panel")
    assert runtime.status_code == 200
    assert runtime.headers.get("cache-control") == "no-store"

    # Mutating access state must invalidate the ETag and yield a fresh 200 payload.
    app.state.container.usage_sync_coordinator.disconnect()
    changed = client.get("/api/v1/dashboard", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers.get("etag") != etag
