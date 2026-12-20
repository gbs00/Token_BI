from __future__ import annotations

import json
import base64
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
import pytest

from app.models.account import AccountStatus, CreateAccountRequest
from app.models.usage_snapshot import PageState
from app.services.latest_dashboard_store import LatestDashboardStore
from app.services.usage_connectors import (
    ConnectorChainError,
    ConnectorFailure,
    ConnectorFailureCategory,
    CodexOAuthConnector,
    ConnectorNetworkError,
    UsageConnectorManager,
    UsageConnectorResult,
    mask_identity,
)
from app.services.usage_service import UsageService
from app.services.usage_sync_coordinator import UsageSyncCoordinator


class ControlledConnectorManager:
    def local_identity(self):
        return None

    def __init__(self) -> None:
        self.calls = 0
        self.failure: ConnectorFailure | None = None
        self.started: threading.Event | None = None
        self.release: threading.Event | None = None
        self.identity = "user****@example.com"
        self.unknown_window = False

    def fetch_usage(self, account):
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            self.release.wait(timeout=2)
        if self.failure is not None:
            raise ConnectorChainError(self.failure, [self.failure])
        now = datetime.now(timezone.utc)
        return UsageConnectorResult(
            connector_name="codex_oauth",
            source_type="oauth",
            source_detail="oauth_usage_api",
            payload={
                "account_masked_email": self.identity,
                "updated_at": now,
                "windows": [
                    {
                        "display_name": "Daily" if self.unknown_window else "5h window",
                        "remaining_pct": 82,
                        "reset_at": now + timedelta(hours=4),
                        "window_minutes": 1440 if self.unknown_window else 300,
                    },
                    {
                        "display_name": "Daily" if self.unknown_window else "Weekly",
                        "remaining_pct": 97,
                        "reset_at": now + timedelta(days=6),
                        "window_minutes": 1440 if self.unknown_window else 10080,
                    },
                ],
            },
        )


class RetryOnceConnectorManager(ControlledConnectorManager):
    def fetch_usage(self, account):
        if self.calls == 0:
            self.calls += 1
            failure = _failure(
                ConnectorFailureCategory.TIMEOUT,
                immediate_retry=True,
            )
            raise ConnectorChainError(failure, [failure])
        return super().fetch_usage(account)


def _build_coordinator(container, manager=None, now=None):
    manager = manager or ControlledConnectorManager()
    service = UsageService(
        account_service=container.account_service,
        session_service=container.session_service,
        connector_manager=manager,
    )
    store = LatestDashboardStore(container.settings.runtime_cache_dir / "latest_dashboard.json")
    return UsageSyncCoordinator(service, store, now=now), manager, store


def _create_active_account(container):
    account = container.account_service.create_account(
        CreateAccountRequest(masked_email="user****@example.com")
    )
    return container.account_service.update_account_status(account.account_id, AccountStatus.ACTIVE.value)


def _failure(category, *, immediate_retry=False, retry_after_seconds=None):
    return ConnectorFailure(
        connector_name="codex_oauth",
        category=category,
        error_type="TestConnectorError",
        message="sensitive internal connector detail",
        retry_after_seconds=retry_after_seconds,
        immediate_retry=immediate_retry,
    )


def test_wake_keeps_due_time_and_does_not_replay_missed_ticks(container):
    _create_active_account(container)
    now = [datetime.now(timezone.utc)]
    coordinator, manager, _ = _build_coordinator(container, now=lambda: now[0])
    coordinator.refresh()
    due = coordinator.get_dashboard().summary.next_sync_at
    coordinator.web_event("wake")
    assert coordinator.get_dashboard().summary.next_sync_at == due
    assert coordinator._seconds_until_next_sync() == 180
    now[0] += timedelta(hours=2)
    assert coordinator._seconds_until_next_sync() == 0
    coordinator.start()
    try:
        deadline = time.monotonic() + 2
        while manager.calls < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        assert manager.calls == 2
        assert coordinator._seconds_until_next_sync() == 180
    finally:
        coordinator.stop()


def test_web_events_cannot_resume_disconnected_account(container):
    coordinator, manager, _ = _build_coordinator(container)
    coordinator.disconnect()
    for event in ("session_ready", "wake", "login_closed"):
        coordinator.web_event(event)
    assert coordinator.get_dashboard().summary.next_sync_at is None
    assert manager.calls == 0
    assert container.account_service.access_state()[0] is False


def test_success_is_persisted_as_one_safe_atomic_snapshot(container) -> None:
    _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)

    payload = coordinator.refresh()

    assert payload.state == PageState.READY
    assert store.snapshot_path.exists()
    stored_text = store.snapshot_path.read_text(encoding="utf-8")
    stored = json.loads(stored_text)
    assert stored["account_masked_email"] == "user****@example.com"
    assert "session_storage_path" not in stored_text
    assert "access_token" not in stored_text
    assert "raw_window" not in stored_text
    assert stat.S_IMODE(store.snapshot_path.stat().st_mode) == 0o600
    assert not store.snapshot_path.with_suffix(".json.tmp").exists()


def test_restart_restores_last_success_without_upstream_call(container) -> None:
    account = _create_active_account(container)
    first, manager, store = _build_coordinator(container)
    first.refresh(account.account_id)

    restored, restored_manager, _ = _build_coordinator(container, ControlledConnectorManager())
    payload = restored.get_dashboard(account.account_id)

    assert manager.calls == 1
    assert restored_manager.calls == 0
    assert payload.state == PageState.STALE
    assert [metric.remaining_pct for metric in payload.metrics] == [82, 97]
    assert store.snapshot_path.exists()


def test_same_account_resume_preserves_success_when_offline(container) -> None:
    account = _create_active_account(container)
    coordinator, manager, store = _build_coordinator(container)
    ready = coordinator.refresh(account.account_id)
    stored = store.snapshot_path.read_bytes()
    manager.failure = _failure(ConnectorFailureCategory.NETWORK_ERROR)

    coordinator.resume()
    pending = coordinator.get_dashboard(account.account_id)
    failed = coordinator.refresh(account.account_id)

    assert pending.state == PageState.STALE
    assert pending.metrics == failed.metrics == ready.metrics
    assert failed.state == PageState.STALE
    assert failed.summary.last_success_at == ready.summary.last_success_at
    assert store.snapshot_path.read_bytes() == stored


@pytest.mark.parametrize("local_part", ["a", "ab", "abc"])
def test_short_email_snapshot_survives_restart(container, local_part) -> None:
    account = container.account_service.create_account(
        CreateAccountRequest(masked_email=mask_identity(f"{local_part}@example.test"))
    )
    manager = ControlledConnectorManager()
    manager.identity = account.masked_email
    coordinator, _, store = _build_coordinator(container, manager)
    ready = coordinator.refresh(account.account_id)

    restored, _, _ = _build_coordinator(container, manager)

    assert restored.get_dashboard().metrics == ready.metrics
    assert store.snapshot_path.exists()


def test_snapshot_identity_key_not_display_mask_controls_restore(container) -> None:
    account = _create_active_account(container).model_copy(update={"identity_key": "a" * 64})
    container.account_service._write_accounts([account])
    coordinator, _, store = _build_coordinator(container)
    ready = coordinator.refresh().model_copy(update={"account": account})
    store.save(ready)
    renamed = account.model_copy(update={"masked_email": "u****@example.com"})

    assert store.load(renamed).metrics == ready.metrics
    assert store.load(renamed.model_copy(update={"identity_key": "b" * 64})) is None
    assert not store.snapshot_path.exists()


def test_legacy_double_masked_snapshot_restores_without_mixing_accounts(container) -> None:
    account = container.account_service.create_account(CreateAccountRequest(masked_email="a****@example.test"))
    manager = ControlledConnectorManager()
    manager.identity = account.masked_email
    coordinator, _, store = _build_coordinator(container, manager)
    ready = coordinator.refresh(account.account_id)
    stored = json.loads(store.snapshot_path.read_text())
    stored["account_masked_email"] = "a*******@example.test"
    store.snapshot_path.write_text(json.dumps(stored), encoding="utf-8")

    assert store.load(ready.account).metrics == ready.metrics
    assert store.load(ready.account.model_copy(update={"masked_email": "b****@example.test"})) is None


def test_identity_mismatch_discards_persisted_snapshot(container) -> None:
    account = _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)
    coordinator.refresh(account.account_id)
    changed = container.account_service.update_account_identity(
        account.account_id,
        "othe****@example.com",
    )

    restored = store.load(changed)

    assert restored is None
    assert not store.snapshot_path.exists()


@pytest.mark.parametrize("broken", [b"[]", b"{", b"null", b"\xff"])
def test_malformed_snapshot_does_not_break_startup_restore(container, broken) -> None:
    account = _create_active_account(container)
    _, _, store = _build_coordinator(container)
    store.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    store.snapshot_path.write_bytes(broken)

    restored = store.load(account)

    assert restored is None
    store.clear(account.account_id)
    assert not store.snapshot_path.exists()


def test_snapshot_failed_replace_preserves_last_good_file(container, monkeypatch):
    from app.services import local_json_store
    _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)
    ready = coordinator.refresh()
    original = store.snapshot_path.read_bytes()
    def fail(*_):
        raise OSError("fixture write failure")
    monkeypatch.setattr(local_json_store.os, "replace", fail)
    with pytest.raises(OSError):
        store.save(ready)
    assert store.snapshot_path.read_bytes() == original
    assert list(store.snapshot_path.parent.glob("*.tmp")) == []


def test_dashboard_reads_never_trigger_an_upstream_sync(container) -> None:
    account = _create_active_account(container)
    coordinator, manager, _ = _build_coordinator(container)
    coordinator.refresh(account.account_id)

    payloads = [coordinator.get_dashboard(account.account_id) for _ in range(100)]

    assert manager.calls == 1
    assert all(payload.state == PageState.READY for payload in payloads)


def test_background_coordinator_performs_immediate_async_sync(container) -> None:
    _create_active_account(container)
    manager = ControlledConnectorManager()
    manager.started = threading.Event()
    coordinator, _, _ = _build_coordinator(container, manager)

    coordinator.start()
    try:
        assert manager.started.wait(timeout=1)
        assert manager.calls == 1
    finally:
        coordinator.stop()


def test_transient_failure_preserves_last_success_and_account_state(container) -> None:
    account = _create_active_account(container)
    coordinator, manager, _ = _build_coordinator(container)
    ready = coordinator.refresh(account.account_id)
    manager.failure = _failure(ConnectorFailureCategory.NETWORK_ERROR)

    stale = coordinator.refresh(account.account_id)

    assert stale.state == PageState.STALE
    assert stale.metrics == ready.metrics
    assert "live browser" not in (stale.message or "").lower()
    assert container.account_service.get_account(account.account_id).status == AccountStatus.ACTIVE


@pytest.mark.parametrize("new_email", ["other@example.com", "user.two@example.com", "user.one@example.com"])
def test_local_oauth_identity_is_checked_before_network_failure(wait_release, container, tmp_path, new_email):
    path = tmp_path / "auth.json"
    def login(email):
        encoded = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
        path.write_text(json.dumps({"tokens": {"access_token": f"header.{encoded}.signature"}}))
    login("user.one@example.com")
    started, release = threading.Event(), threading.Event()
    failing = False
    def fetch(*_args):
        if failing:
            started.set()
            wait_release(release, timeout=3)
            raise ConnectorNetworkError("offline")
        return {"weekly_remaining_pct": 82}
    manager = UsageConnectorManager([CodexOAuthConnector(auth_paths=[path], http_get=fetch)])
    coordinator, _, store = _build_coordinator(container, manager)
    ready = coordinator.refresh()
    assert ready.state == PageState.READY and store.snapshot_path.exists()
    login(new_email)
    failing = True
    worker = threading.Thread(target=coordinator.refresh)
    worker.start()
    try:
        if new_email != "user.one@example.com":
            worker.join(2)
            assert not started.is_set()  # 不读取另一账号的上游额度。
        else:
            assert started.wait(2)
        pending = coordinator.get_dashboard()
        assert pending.metrics == ready.metrics
        assert pending.account.identity_key == ready.account.identity_key
        assert store.snapshot_path.exists()
    finally:
        release.set()
        worker.join(3)
        assert not worker.is_alive() and coordinator._fetch_done.wait(1)
    result = coordinator.get_dashboard()
    restored, _, _ = _build_coordinator(container, manager)
    if new_email != "user.one@example.com":
        assert result.state == PageState.SOURCE_CHANGED
        assert result.account.identity_key == ready.account.identity_key
        assert restored.get_dashboard().metrics == ready.metrics
    else:
        assert result.state == PageState.STALE
        assert result.metrics == ready.metrics


def test_expired_changed_identity_clears_old_quota_without_upstream_request(container, tmp_path):
    _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)
    assert coordinator.refresh().metrics
    encoded = base64.urlsafe_b64encode(b'{"email":"new@example.com","exp":1}').decode().rstrip("=")
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"tokens": {"access_token": f"header.{encoded}.signature"}}))
    manager = UsageConnectorManager([CodexOAuthConnector(auth_paths=[path], http_get=lambda *_args: pytest.fail("expired token must not be sent"))])
    restored, _, _ = _build_coordinator(container, manager)
    result = restored.refresh()
    assert result.metrics == []
    assert result.account.masked_email == "new****@example.com"
    assert not store.snapshot_path.exists()


def test_only_definitive_auth_failure_marks_account_expired(container) -> None:
    account = _create_active_account(container)
    manager = ControlledConnectorManager()
    manager.failure = _failure(ConnectorFailureCategory.AUTH_REQUIRED)
    coordinator, _, _ = _build_coordinator(container, manager)

    payload = coordinator.refresh(account.account_id)

    assert payload.state == PageState.REAUTH_REQUIRED
    assert container.account_service.get_account(account.account_id).status == AccountStatus.EXPIRED


def test_network_backoff_uses_15_seconds_then_60_seconds(container) -> None:
    account = _create_active_account(container)
    current = datetime(2026, 8, 9, 12, 0, tzinfo=timezone.utc)
    manager = ControlledConnectorManager()
    manager.failure = _failure(ConnectorFailureCategory.NETWORK_ERROR)
    coordinator, _, _ = _build_coordinator(container, manager, now=lambda: current)

    first = coordinator.refresh(account.account_id)
    assert first.summary.next_sync_at == current + timedelta(seconds=15)
    assert coordinator.trigger_refresh()["status"] == "backoff"
    assert coordinator.refresh(account.account_id) == first
    current += timedelta(seconds=15)
    second = coordinator.refresh(account.account_id)
    assert manager.calls == 2
    assert second.summary.next_sync_at == current + timedelta(seconds=60)


def test_rate_limit_honors_retry_after_with_20_second_minimum(container) -> None:
    account = _create_active_account(container)
    current = datetime(2026, 8, 9, 12, 0, tzinfo=timezone.utc)
    manager = ControlledConnectorManager()
    manager.failure = _failure(
        ConnectorFailureCategory.RATE_LIMITED,
        retry_after_seconds=45,
    )
    coordinator, _, _ = _build_coordinator(container, manager, now=lambda: current)

    payload = coordinator.refresh(account.account_id)

    assert payload.state == PageState.RATE_LIMITED
    assert payload.summary.next_sync_at == current + timedelta(seconds=45)


def test_timeout_is_retried_once_after_immediate_backoff(container) -> None:
    account = _create_active_account(container)
    manager = RetryOnceConnectorManager()
    coordinator, _, _ = _build_coordinator(container, manager)
    coordinator._wait_for_retry = lambda _delay: True

    payload = coordinator.refresh(account.account_id)

    assert payload.state == PageState.READY
    assert manager.calls == 2


def test_concurrent_refreshes_share_one_upstream_sync(container) -> None:
    account = _create_active_account(container)
    manager = ControlledConnectorManager()
    manager.started = threading.Event()
    manager.release = threading.Event()
    coordinator, _, _ = _build_coordinator(container, manager)
    results = []

    first = threading.Thread(target=lambda: results.append(coordinator.refresh(account.account_id)))
    first.start()
    assert manager.started.wait(timeout=1)
    followers = [
        threading.Thread(target=lambda: results.append(coordinator.refresh(account.account_id)))
        for _ in range(9)
    ]
    for thread in followers:
        thread.start()
    manager.release.set()
    first.join(timeout=2)
    for thread in followers:
        thread.join(timeout=2)

    assert manager.calls == 1
    assert len(results) == 10
    assert all(payload.state == PageState.READY for payload in results)


def test_logout_clear_removes_snapshot_and_visible_metrics(container) -> None:
    account = _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)
    coordinator.refresh(account.account_id)

    container.account_service.delete_account(account.account_id)
    coordinator.clear(account.account_id)

    assert not store.snapshot_path.exists()
    assert coordinator.get_dashboard().metrics == []


def test_failed_account_switch_never_relabels_old_quota(container) -> None:
    account = _create_active_account(container)
    coordinator, manager, store = _build_coordinator(container)
    coordinator.refresh()
    manager.identity = "othe****@example.com"
    manager.unknown_window = True

    failed = coordinator.refresh()

    assert failed.state == PageState.SOURCE_CHANGED
    assert failed.metrics == []
    assert "已保留" not in failed.message
    assert failed.summary.last_success_at is None
    assert not store.snapshot_path.exists()
    assert container.account_service.get_account(account.account_id).masked_email == account.masked_email


def test_memory_snapshot_is_not_reused_after_identity_change(container) -> None:
    account = _create_active_account(container)
    coordinator, _, _ = _build_coordinator(container)
    coordinator.refresh()
    container.account_service.update_account_identity(account.account_id, "othe****@example.com")

    assert coordinator.get_dashboard().metrics == []


def test_logout_stays_disconnected_after_refresh_and_restart(container) -> None:
    _create_active_account(container)
    coordinator, manager, _ = _build_coordinator(container)
    coordinator.refresh()
    coordinator.disconnect()

    assert coordinator.refresh().metrics == []
    assert manager.calls == 1
    restored, restored_manager, _ = _build_coordinator(container)
    assert restored.refresh().metrics == []
    assert restored_manager.calls == 0
    assert restored.get_dashboard().summary.next_sync_at is None
    restored.resume()
    assert restored.refresh().state == PageState.READY
    assert restored_manager.calls == 1


def test_logout_discards_inflight_result_even_after_resuming(container) -> None:
    account = _create_active_account(container)
    manager = ControlledConnectorManager()
    manager.started, manager.release = threading.Event(), threading.Event()
    coordinator, _, store = _build_coordinator(container, manager)
    result = []
    worker = threading.Thread(target=lambda: result.append(coordinator.refresh()))
    worker.start()
    assert manager.started.wait(1)
    coordinator.disconnect()
    container.account_service.delete_account(account.account_id)
    coordinator.resume()
    manager.release.set()
    worker.join(2)

    assert not worker.is_alive()
    assert result[0].metrics == []
    assert container.account_service.list_accounts() == []
    assert not store.snapshot_path.exists()


def test_full_sync_deadline_releases_callers_and_discards_late_result(container, monkeypatch) -> None:
    _create_active_account(container)
    manager = ControlledConnectorManager()
    manager.started, manager.release = threading.Event(), threading.Event()
    coordinator, _, store = _build_coordinator(container, manager)
    monkeypatch.setattr(coordinator, "SYNC_TIMEOUT_SECONDS", 0.08)
    started = time.monotonic()
    try:
        failed = coordinator.refresh()
        assert time.monotonic() - started < 0.5
        assert failed.state == PageState.ERROR
        assert not store.snapshot_path.exists()
        assert coordinator.refresh().state != PageState.READY
        assert manager.calls == 1  # 未结束的采集不能不断产生新的线程。
    finally:
        manager.release.set()
    for _ in range(100):
        if coordinator._fetch_done.wait(0.01):
            break
    assert coordinator.get_dashboard().metrics == []
    assert coordinator.trigger_refresh()["status"] == "backoff"
    due = failed.summary.next_sync_at
    monkeypatch.setattr(coordinator, "_now", lambda: due)
    assert coordinator.refresh().state == PageState.READY


def test_unexpected_sync_error_is_not_reported_as_ready(container) -> None:
    _create_active_account(container)
    coordinator, manager, _ = _build_coordinator(container)
    ready = coordinator.refresh()
    def fail(_account):
        raise ValueError("sensitive detail")
    manager.fetch_usage = fail

    failed = coordinator.refresh()

    assert failed.state == PageState.STALE
    assert failed.metrics == ready.metrics
    assert failed.summary.last_success_at == ready.summary.last_success_at
    assert "sensitive" not in failed.message


def test_account_write_failure_is_visible_as_failed_sync(container, monkeypatch):
    _create_active_account(container)
    coordinator, _, _ = _build_coordinator(container)
    coordinator.refresh()
    def fail(*_args, **_kwargs):
        raise OSError("synthetic write failure")
    monkeypatch.setattr(container.account_service, "commit_synced_account", fail)
    assert coordinator.refresh().state == PageState.STALE
    assert coordinator.get_dashboard().state == PageState.STALE


def test_account_fingerprint_invalidates_memory_and_disk_cache(container):
    from app.models.account import identity_key
    account = _create_active_account(container)
    coordinator, _, store = _build_coordinator(container)
    coordinator.refresh()
    changed = account.model_copy(update={"identity_key": identity_key("user.two@example.com")})
    container.account_service._write_accounts([changed])
    assert coordinator.get_dashboard().metrics == []
    assert not store.snapshot_path.exists()


def test_codex_clear_and_disconnect_do_not_cancel_inflight_antigravity(wait_release, container, agy_stub, monkeypatch):
    sync = container.antigravity_sync_coordinator
    monkeypatch.setattr(sync, "_connector", agy_stub)
    started, release = threading.Event(), threading.Event()

    def blocked():
        started.set()
        wait_release(release, timeout=2)
        return agy_stub.fetch_usage.return_value

    agy_stub.fetch_usage.side_effect = blocked
    sync.update_preferences(enabled=True)
    job = sync._job
    try:
        assert started.wait(1)
        container.usage_sync_coordinator.clear()
        container.usage_sync_coordinator.disconnect()
        assert sync.get_snapshot().syncing
    finally:
        release.set()
        assert job is not None and job.wait(2)
    assert sync.get_snapshot().state == PageState.READY
    cached = container.antigravity_snapshot_store.snapshot_path.read_bytes()
    container.usage_sync_coordinator.clear()
    assert container.antigravity_snapshot_store.snapshot_path.read_bytes() == cached
    assert container.get_aggregated_dashboard().providers["antigravity"].state == PageState.READY
    agy_stub.fetch_usage.assert_called_once()


def _settled(sync):
    deadline = time.monotonic() + 2
    while sync.syncing:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    return sync.read_snapshot()


@pytest.mark.parametrize("source,age", [("oauth", 30), ("web_session", 120), ("dom_fallback", 120)])
def test_open_swr_source_threshold_and_manual_cooldown(container, source, age):
    _create_active_account(container)
    now = datetime.now(timezone.utc)
    sync, manager, _ = _build_coordinator(container, now=lambda: now)
    sync.refresh()
    sync._current.summary.source_type = source
    now += timedelta(seconds=age - 1)
    assert not sync.maybe_trigger_swr()
    now += timedelta(seconds=1)
    assert sync.maybe_trigger_swr()
    payload, state = _settled(sync)
    assert state["attempt_status"] == "success" and payload.state == PageState.READY
    assert sync.trigger_refresh() == {"status": "cooldown", "attempt_id": None, "retry_after_seconds": 5}
    now += timedelta(seconds=5)
    request = sync.trigger_refresh()
    assert request["status"] == "started"
    assert _settled(sync)[1]["attempt_id"] == request["attempt_id"]
    assert manager.calls == 3


def test_activity_recomputes_only_future_regular_deadlines(container):
    _create_active_account(container)
    now = datetime.now(timezone.utc)
    sync, manager, _ = _build_coordinator(container, now=lambda: now)
    sync.refresh()
    sync.record_viewer_activity("icon")
    assert sync._seconds_until_next_sync() == 180
    now += timedelta(seconds=10)
    sync.record_viewer_activity("dashboard")
    assert sync._seconds_until_next_sync() == 50
    now += timedelta(seconds=90)
    sync.refresh()
    assert sync._seconds_until_next_sync() == 60
    now += timedelta(seconds=31)
    assert sync._seconds_until_next_sync() == 149
    sync.record_viewer_activity("panel")
    assert sync._seconds_until_next_sync() == 29
    now += timedelta(seconds=125)
    assert sync._seconds_until_next_sync() == 0
    manager.failure = _failure(ConnectorFailureCategory.RATE_LIMITED, retry_after_seconds=240)
    sync.refresh()
    sync.record_viewer_activity("panel")
    sync.web_event("session_ready")
    now += timedelta(seconds=122)
    assert sync._seconds_until_next_sync() == 118
    sync.record_viewer_activity("dashboard")
    assert sync.trigger_refresh()["retry_after_seconds"] == 118
    assert not sync.maybe_trigger_swr()
    assert manager.calls == 3


@pytest.mark.parametrize("category,delay", [(ConnectorFailureCategory.RATE_LIMITED, 20),
                                             (ConnectorFailureCategory.NETWORK_ERROR, 15)])
def test_failure_backoff_precedes_cooldown_and_swr_waits_twenty_seconds(container, category, delay):
    _create_active_account(container)
    now = datetime.now(timezone.utc)
    sync, manager, _ = _build_coordinator(container, now=lambda: now)
    manager.failure = _failure(category, retry_after_seconds=1)
    request = sync.trigger_refresh()
    state = _settled(sync)[1]
    assert state["attempt_id"] == request["attempt_id"] and state["attempt_status"] == "failed"
    assert sync.trigger_refresh() == {"status": "backoff", "attempt_id": None, "retry_after_seconds": delay}
    now += timedelta(seconds=19)
    assert not sync.maybe_trigger_swr()
    assert manager.calls == 1
    now += timedelta(seconds=1)
    assert sync.maybe_trigger_swr()
    _settled(sync)
    assert manager.calls == 2


@pytest.mark.parametrize("stage", ["account", "snapshot"])
def test_fsync_does_not_block_reads_and_old_write_cannot_replace_new_snapshot(wait_release, container, monkeypatch, stage):
    from app.services import local_json_store
    from concurrent.futures import ThreadPoolExecutor

    _create_active_account(container)
    sync, manager, store = _build_coordinator(container)
    entered, release, drained = threading.Event(), threading.Event(), threading.Event()
    original = local_json_store.os.fsync
    calls = []
    original_execute = sync._execute

    def execute(job):
        original_execute(job)
        if job.generation == 0:
            drained.set()

    def slow(fd):
        calls.append(fd)
        if len(calls) == (1 if stage == "account" else 2):
            entered.set()
            wait_release(release, timeout=3)
        return original(fd)

    monkeypatch.setattr(sync, "_execute", execute)
    monkeypatch.setattr(local_json_store.os, "fsync", slow)
    try:
        request = sync.trigger_refresh()
        assert entered.wait(1)
        with ThreadPoolExecutor(max_workers=1) as pool:
            cached, flags = pool.submit(sync.read_snapshot).result(0.5)
        assert flags["syncing"] and flags["attempt_id"] == request["attempt_id"]
        assert bool(cached.metrics) == (stage == "snapshot")
        sync.disconnect()
        container.account_service.clear_accounts()
        sync.resume()
        manager.identity = "new****@example.com"
        assert sync.trigger_refresh()["status"] == "started"
        new, flags = _settled(sync)
        assert flags["attempt_status"] == "success"
        saved = store.snapshot_path.read_bytes()
    finally:
        release.set()
        assert drained.wait(1)
    assert sync.get_dashboard().account == new.account
    assert store.snapshot_path.read_bytes() == saved
    assert store.load(new.account).metrics == new.metrics


def test_stop_and_new_generation_never_join_draining_fetch(container):
    _create_active_account(container)
    sync, manager, store = _build_coordinator(container)
    manager.started, manager.release = threading.Event(), threading.Event()
    first = sync.trigger_refresh()
    assert manager.started.wait(1)
    old_done = sync._fetch_done
    sync.stop()
    assert sync.trigger_refresh()["status"] == "unavailable"
    assert not sync.syncing
    manager.release.set()
    assert old_done.wait(1)
    assert not store.snapshot_path.exists()
    sync.start()
    try:
        deadline = time.monotonic() + 2
        while manager.calls < 2:
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert _settled(sync)[1]["attempt_id"] != first["attempt_id"]
    finally:
        sync.stop()


def test_deadline_covers_local_identity_before_any_upstream_call(wait_release, container, monkeypatch):
    _create_active_account(container)
    sync, manager, store = _build_coordinator(container)
    sync.SYNC_TIMEOUT_SECONDS = 0.1
    release = threading.Event()

    def slow_identity():
        wait_release(release, timeout=2)

    monkeypatch.setattr(manager, "local_identity", slow_identity)
    try:
        assert sync.trigger_refresh()["status"] == "started"
        payload, flags = _settled(sync)
        assert payload.state == PageState.ERROR and flags["attempt_status"] == "failed"
    finally:
        release.set()
        assert sync._fetch_done.wait(1)
    assert not store.snapshot_path.exists() and manager.calls == 0


def test_distinct_accounts_and_access_revisions_cannot_join_or_publish(container):
    first = _create_active_account(container)
    second = _create_active_account(container)
    sync, manager, store = _build_coordinator(container)
    manager.started, manager.release = threading.Event(), threading.Event()
    request = sync.trigger_refresh(first.account_id)
    assert manager.started.wait(1)
    try:
        assert sync.trigger_refresh(first.account_id)["attempt_id"] == request["attempt_id"]
        assert sync.trigger_refresh(second.account_id)["status"] == "unavailable"
        assert not sync.read_snapshot(second.account_id)[1]["syncing"]
        container.account_service.set_access_enabled(False)
        container.account_service.set_access_enabled(True)
        assert sync.trigger_refresh(first.account_id)["status"] != "joined"
    finally:
        manager.release.set()
    assert sync._fetch_done.wait(1)
    assert not store.snapshot_path.exists()
    assert not sync.get_dashboard(first.account_id).metrics
