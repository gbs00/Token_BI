from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from app.models.account import identity_key
from app.models.usage_snapshot import PageState
from app.services.antigravity_connector import AgyUnavailableError, LoginStatus
from app.services.antigravity_snapshot_store import AntigravitySnapshotStore
from app.services.antigravity_sync_coordinator import AntigravitySyncCoordinator
from app.services.provider_prefs import ProviderPrefsStore
from app.services.source_errors import SessionExpiredError
from app.services.usage_connectors import ConnectorNetworkError, ConnectorRateLimitedError, ConnectorTimeoutError


class Clock:
    online = True

    def __init__(self):
        self.now = datetime(2026, 9, 1, tzinfo=timezone.utc)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sync(tmp_path, clock, agy_stub):
    coordinator = AntigravitySyncCoordinator(
        agy_stub, AntigravitySnapshotStore(tmp_path / "latest_antigravity.json"),
        ProviderPrefsStore(tmp_path / "prefs.json"),
        now=lambda: clock.now, network_available=lambda: clock.online,
    )
    yield coordinator
    coordinator.stop()


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline, "coordinator did not finish"
        time.sleep(0.005)


def test_warmup_once_idle_and_hidden_viewer_never_poll(sync, agy_stub, clock):
    sync.start()
    sync.start()
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert sync.get_snapshot().state == PageState.READY
    assert sync._seconds_until_next_sync() is None
    sync.record_viewer_activity("icon")
    assert sync.last_viewer_activity_at is None
    sync.record_viewer_activity("panel")
    assert 510 <= sync._seconds_until_next_sync() <= 690
    clock.advance(121)
    assert sync._seconds_until_next_sync() is None
    clock.advance(3600)
    sync.record_viewer_activity("hidden")
    assert sync._seconds_until_next_sync() is None
    agy_stub.fetch_usage.assert_called_once()
    sync.record_viewer_activity("dashboard")
    wait_for(lambda: agy_stub.fetch_usage.call_count == 2 and not sync.get_snapshot().syncing)
    agy_stub.check_version.assert_called_once()
    assert agy_stub.check_login_status.call_count == 2
    assert 510 <= sync._seconds_until_next_sync() <= 690


@pytest.mark.parametrize("mode,seconds", [("5m", 300), ("10m", 600), ("15m", 900), ("manual", None)])
def test_refresh_mode_and_jitter(sync, agy_stub, clock, mode, seconds):
    sync.refresh()
    sync.update_preferences(refresh_mode=mode)
    sync.record_viewer_activity("panel")
    due = sync._seconds_until_next_sync()
    if seconds:
        assert seconds * 0.85 <= due <= seconds * 1.15
        clock.advance(due)
        sync.record_viewer_activity("dashboard")
        assert sync._seconds_until_next_sync() == 0
    else:
        assert due is None and sync.get_snapshot().summary.next_sync_at is None
    agy_stub.fetch_usage.assert_called_once()


@pytest.mark.parametrize("availability", ["disabled", "not_installed", "unsupported_version", "api_key", "not_logged_in"])
def test_unavailable_never_polls(sync, agy_stub, clock, availability):
    if availability == "disabled":
        sync.update_preferences(enabled=False)
    elif availability in {"not_installed", "unsupported_version"}:
        agy_stub.check_version.side_effect = AgyUnavailableError(availability)
    else:
        agy_stub.check_login_status.return_value = LoginStatus(availability)
    sync.start()
    wait_for(lambda: not sync.get_snapshot().syncing)
    clock.advance(86400)
    sync.record_viewer_activity("panel")
    assert sync.refresh().availability == availability
    assert not sync.maybe_trigger_swr()
    assert sync._seconds_until_next_sync() is None
    if availability == "disabled":
        agy_stub.check_version.assert_not_called()
        assert not sync.trigger_login()
    agy_stub.fetch_usage.assert_not_called()


def test_swr_is_nonblocking_mergeable_and_checks_network(sync, clock, agy_stub):
    ready = sync.refresh()
    entered, release = threading.Event(), threading.Event()

    def fetch():
        entered.set()
        assert release.wait(2)
        return ready.groups

    agy_stub.fetch_usage.side_effect = fetch
    clock.advance(119)
    assert not sync.maybe_trigger_swr()
    clock.advance(1)
    clock.online = False
    assert not sync.maybe_trigger_swr()
    clock.online = True
    start = time.monotonic()
    cached = sync.get_snapshot(trigger_swr=True)
    assert time.monotonic() - start < 0.2
    assert cached.syncing and cached.groups == ready.groups
    assert entered.wait(1)
    assert not sync.maybe_trigger_swr()
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(sync.refresh) for _ in range(4)]
        release.set()
        assert all(job.result(2).state == PageState.READY for job in jobs)
    assert not sync.get_snapshot().syncing
    assert agy_stub.fetch_usage.call_count == 2
    assert agy_stub.check_login_status.call_count == 2


def test_manual_cooldown_and_force(sync, agy_stub, clock):
    sync.refresh()
    clock.advance(29)
    sync.refresh()
    agy_stub.fetch_usage.assert_called_once()
    clock.advance(1)
    sync.refresh()
    sync.refresh(force=True)
    assert sync.trigger_refresh()["status"] == "cooldown"
    assert agy_stub.fetch_usage.call_count == 2
    assert agy_stub.check_login_status.call_count == 2


def test_first_failure_swr_without_success_obeys_cooldown(sync, agy_stub, clock):
    agy_stub.fetch_usage.side_effect = ConnectorNetworkError("test-private-data")
    failed = sync.refresh()
    assert failed.state == PageState.ERROR and "test-private-data" not in failed.message
    assert failed.summary.last_success_at is None
    agy_stub.fetch_usage.side_effect = None
    clock.advance(29)
    assert not sync.maybe_trigger_swr()
    clock.advance(1)
    assert sync.maybe_trigger_swr()
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert sync.get_snapshot().state == PageState.READY


@pytest.mark.parametrize("error", [ConnectorNetworkError, ConnectorTimeoutError])
def test_one_silent_retry_after_fifteen_seconds_then_hard_backoff(sync, clock, agy_stub, error):
    sync.start()
    wait_for(lambda: not sync.get_snapshot().syncing)
    previous = sync.get_snapshot()
    agy_stub.fetch_usage.side_effect = error("private details")
    clock.advance(60)
    sync.record_viewer_activity("dashboard")
    failed = sync.refresh()
    assert failed.state == PageState.STALE and failed.groups == previous.groups
    assert failed.summary.last_success_at == previous.summary.last_success_at
    assert sync._seconds_until_next_sync() == 15
    clock.advance(15)
    sync.record_viewer_activity("dashboard")
    wait_for(lambda: agy_stub.fetch_usage.call_count == 3 and not sync.get_snapshot().syncing)
    assert sync._seconds_until_next_sync() == 300
    assert not sync.maybe_trigger_swr()
    assert agy_stub.check_login_status.call_count == 3


def test_429_backoff_is_not_bypassed_by_swr_then_manual_recovery(sync, clock, agy_stub):
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
    for count, seconds in enumerate((300, 900, 1800), 1):
        failed = sync.refresh()
        assert failed.state == PageState.RATE_LIMITED
        assert failed.summary.next_sync_at == clock.now + timedelta(seconds=seconds)
        clock.advance(seconds - 1)
        assert not sync.maybe_trigger_swr()
        sync.refresh()
        assert agy_stub.fetch_usage.call_count == count
        clock.advance(1)
    paused = sync.refresh()
    assert paused.summary.next_sync_at is None and "暂停" in paused.message
    clock.advance(86400)
    sync.record_viewer_activity("panel")
    assert not sync.maybe_trigger_swr() and sync._seconds_until_next_sync() is None
    agy_stub.fetch_usage.side_effect = None
    assert sync.refresh().state == PageState.READY
    assert 510 <= sync._seconds_until_next_sync() <= 690
    assert agy_stub.check_login_status.call_count == 5


def test_cache_is_atomic_private_and_recovered_only_for_verified_account(sync, clock, tmp_path, agy_stub):
    first = sync.refresh()
    path = tmp_path / "latest_antigravity.json"
    key = agy_stub.check_login_status.return_value.identity_key
    raw = json.loads(path.read_text())
    assert raw.keys() == {"version", "account_masked_email", "account_identity_key", "cli_version", "summary", "groups"}
    assert raw["version"] == 1 and raw["account_identity_key"] == key
    assert raw["account_masked_email"] == "test****@example.test"
    assert path.stat().st_mode & 0o777 == 0o600
    store = AntigravitySnapshotStore(path)
    restored = AntigravitySyncCoordinator(
        agy_stub, store, ProviderPrefsStore(tmp_path / "prefs.json"), now=lambda: clock.now,
    )
    assert not restored.get_snapshot().groups
    agy_stub.fetch_usage.side_effect = ConnectorNetworkError("fixture")
    failed = restored.refresh()
    assert failed.state == PageState.STALE and failed.groups == first.groups
    assert json.loads(path.read_text()) == raw
    agy_stub.check_login_status.return_value = LoginStatus(
        "available", first.account_label, identity_key("test-other@example.test"),
    )
    changed = restored.redetect()
    assert not path.exists() and not changed.groups and changed.summary.last_success_at is None
    path.write_bytes(b"not json")
    assert store.load(key) is None


def test_auth_error_rechecks_login_and_clears_old_identity(sync, agy_stub, tmp_path, clock):
    sync.refresh()
    agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    clock.advance(30)
    snapshot = sync.refresh()
    assert snapshot.state == PageState.REAUTH_REQUIRED and not snapshot.groups
    assert agy_stub.check_login_status.call_count == 2
    assert not (tmp_path / "latest_antigravity.json").exists()


def test_login_completion_rechecks_and_fetches_once(sync, agy_stub):
    logged_in = agy_stub.check_login_status.return_value
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    sync.redetect()
    agy_stub.start_login.return_value = True
    assert sync.trigger_login() and not sync.trigger_login()
    agy_stub.check_login_status.return_value = logged_in
    agy_stub.start_login.call_args.args[0]()
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert sync.get_snapshot().state == PageState.READY
    assert agy_stub.check_login_status.call_count == 2
    agy_stub.fetch_usage.assert_called_once()


def test_disabling_invalidates_inflight_fetch_and_reenable_warms_once(sync, agy_stub, tmp_path):
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        assert release.wait(2)
        return agy_stub.fetch_usage.return_value

    agy_stub.fetch_usage.side_effect = slow
    sync.start()
    assert entered.wait(1)
    assert sync.update_preferences(enabled=False).availability == "disabled"
    release.set()
    wait_for(lambda: sync._job is None)
    assert not (tmp_path / "latest_antigravity.json").exists()
    assert not sync.get_snapshot().groups
    agy_stub.fetch_usage.side_effect = None
    sync.update_preferences(enabled=True)
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert sync.get_snapshot().state == PageState.READY
    assert agy_stub.check_login_status.call_count == agy_stub.fetch_usage.call_count == 2


def test_redetect_during_regular_fetch_discards_previous_result(sync, agy_stub, clock):
    first = sync.refresh()
    entered, release = threading.Event(), threading.Event()
    clock.advance(690)

    def slow():
        entered.set()
        assert release.wait(2)
        return first.groups

    agy_stub.fetch_usage.side_effect = slow
    assert sync.maybe_trigger_swr() and entered.wait(1)
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    with ThreadPoolExecutor(max_workers=1) as pool:
        redetect = pool.submit(sync.redetect)
        wait_for(lambda: sync._probe_pending)
        release.set()
        after = redetect.result(2)
    assert after.availability == "not_logged_in" and not after.groups
    assert agy_stub.check_login_status.call_count == 3
    assert agy_stub.fetch_usage.call_count == 2


def test_snapshot_reads_and_swr_do_not_wait_for_disk(sync, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_save(*args):
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(sync._store, "save", slow_save)
    sync.start()
    assert entered.wait(1)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            cached = pool.submit(sync.get_snapshot, trigger_swr=True).result(0.5)
        assert cached.syncing and cached.groups and cached.state == PageState.READY
    finally:
        release.set()
    wait_for(lambda: not sync.get_snapshot().syncing)


@pytest.mark.parametrize("action", ["disable", "relogin"])
def test_fsync_allows_cache_reads_and_discards_invalidated_snapshot(
    sync, agy_stub, clock, tmp_path, monkeypatch, caplog, action,
):
    from app.services import local_json_store

    sync.refresh()
    path = tmp_path / "latest_antigravity.json"
    assert path.exists()
    clock.advance(30)
    entered, release = threading.Event(), threading.Event()
    original = local_json_store.os.fsync

    def slow_fsync(fd):
        # 只暂停快照写盘，禁用时的偏好设置仍可正常保存。
        if not entered.is_set():
            entered.set()
            assert release.wait(3)
        return original(fd)

    monkeypatch.setattr(local_json_store.os, "fsync", slow_fsync)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert sync.trigger_refresh()["status"] == "started"
            assert entered.wait(1)
            cached = pool.submit(sync.get_snapshot, trigger_swr=True).result(0.5)
            assert cached.syncing and cached.groups and cached.state == PageState.READY
            if action == "disable":
                assert sync.update_preferences(enabled=False).availability == "disabled"
            else:
                agy_stub.start_login.return_value = True
                assert sync.trigger_login()
            pool.submit(sync._store.clear).result(0.5)
            assert not path.exists() and list(tmp_path.glob("*.tmp"))
        finally:
            release.set()
    wait_for(lambda: sync._job is None)
    assert not path.exists() and not list(tmp_path.glob("*.tmp"))
    assert sync._attempt_status == cached.attempt_status
    assert sync.get_snapshot().attempt_status is None
    assert "antigravity_snapshot_persist_failed" not in caplog.text


def test_failed_auth_probe_must_retry_identity_before_using_another_accounts_quota(sync, agy_stub, clock):
    initial = sync.refresh()
    agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    agy_stub.check_login_status.side_effect = ConnectorTimeoutError("timeout")
    clock.advance(30)
    stale = sync.refresh()
    assert stale.groups == initial.groups and stale.state == PageState.STALE
    agy_stub.check_login_status.side_effect = None
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    agy_stub.fetch_usage.side_effect = None
    clock.advance(30)
    snapshot = sync.refresh()
    assert snapshot.availability == "not_logged_in" and not snapshot.groups
    assert agy_stub.fetch_usage.call_count == 1
    assert agy_stub.check_login_status.call_count == 3


def test_external_account_switch_rebinds_and_isolates_cache_before_usage_commit(sync, agy_stub, clock, tmp_path):
    from app.models.usage_snapshot import MetricCard, QuotaGroup

    first = sync.refresh()
    assert first.account_label == "test****@example.test"
    key_a = agy_stub.check_login_status.return_value.identity_key
    path = tmp_path / "latest_antigravity.json"
    assert json.loads(path.read_text())["account_identity_key"] == key_a

    key_b = identity_key("other-user@example.test")
    agy_stub.check_login_status.return_value = LoginStatus("available", "othe****@example.test", key_b)
    account_b_groups = [
        QuotaGroup(
            group_id="gemini",
            label="Gemini",
            metrics=[MetricCard(metric_type="session", key="antigravity:gemini:session", group_id="gemini", label="Gemini · 5h", remaining_pct=12)],
        )
    ]
    agy_stub.fetch_usage.return_value = account_b_groups
    clock.advance(30)
    second = sync.refresh()
    assert second.state == PageState.READY
    assert second.account_label == "othe****@example.test"
    assert second.groups == account_b_groups
    saved = json.loads(path.read_text())
    assert saved["account_identity_key"] == key_b
    assert saved["account_masked_email"] == "othe****@example.test"


def test_manual_mode_blocks_swr_and_swr_is_independent_of_periodic_due(sync, agy_stub, clock):
    sync.refresh()
    sync.update_preferences(refresh_mode="15m")
    clock.advance(119)
    assert not sync.maybe_trigger_swr()
    clock.advance(1)
    assert sync.maybe_trigger_swr()
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert agy_stub.fetch_usage.call_count == 2

    sync.update_preferences(refresh_mode="manual")
    clock.advance(86400)
    assert not sync.maybe_trigger_swr()
    assert agy_stub.fetch_usage.call_count == 2


def test_post_login_probe_timeout_recovers_out_of_logging_in_state(sync, agy_stub, clock):
    logged_in = agy_stub.check_login_status.return_value
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    sync.redetect()
    agy_stub.start_login.return_value = True
    assert sync.trigger_login()
    assert sync.get_snapshot().availability == "logging_in"

    agy_stub.check_version.side_effect = ConnectorTimeoutError("slow")
    agy_stub.start_login.call_args.args[0]()
    wait_for(lambda: not sync.get_snapshot().syncing)
    failed = sync.get_snapshot()
    assert failed.availability == "probe_failed"
    assert failed.state == PageState.ERROR

    agy_stub.check_version.side_effect = None
    agy_stub.check_login_status.return_value = logged_in
    clock.advance(30)
    recovered = sync.refresh()
    assert recovered.availability == "available"
    assert recovered.state == PageState.READY


def test_redetect_under_429_backoff_verifies_identity_without_bypassing_quota_backoff(sync, agy_stub, clock):
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
    failed = sync.refresh()
    assert failed.state == PageState.RATE_LIMITED
    assert agy_stub.fetch_usage.call_count == 1

    # Same account during 429 backoff: redetect verifies CLI/login but must NOT hit agy usage again.
    still_limited = sync.redetect()
    assert still_limited.state == PageState.RATE_LIMITED
    assert agy_stub.fetch_usage.call_count == 1
    assert agy_stub.check_login_status.call_count == 2

    # Switching to a different account resets backoff and fetches cleanly.
    agy_stub.fetch_usage.side_effect = None
    agy_stub.check_login_status.return_value = LoginStatus(
        "available", "newu****@example.test", identity_key("newuser@example.test"),
    )
    switched = sync.redetect()
    assert switched.state == PageState.READY
    assert switched.account_label == "newu****@example.test"
    assert agy_stub.fetch_usage.call_count == 2


def test_all_null_remaining_pct_payload_is_rejected_and_preserves_previous_cache(sync, agy_stub, clock):
    from app.models.usage_snapshot import MetricCard, QuotaGroup

    good = sync.refresh()
    assert good.state == PageState.READY
    agy_stub.fetch_usage.return_value = [
        QuotaGroup(
            group_id="gemini",
            label="Gemini",
            metrics=[MetricCard(metric_type="session", key="antigravity:gemini:session", group_id="gemini", label="Gemini · 5h", remaining_pct=None)],
        )
    ]
    clock.advance(30)
    rejected = sync.refresh()
    assert rejected.state == PageState.STALE
    assert rejected.groups == good.groups


@pytest.mark.parametrize("code", ["429", "403"])
def test_async_risk_limits_pause_and_explicit_recovery(sync, clock, agy_stub, code):
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError(code)
    for count, seconds in enumerate((300, 900, 1800, None), 1):
        result = sync.trigger_refresh()
        assert result["status"] == "started"
        wait_for(lambda: not sync.get_snapshot().syncing)
        snapshot = sync.get_snapshot()
        assert snapshot.attempt_id == result["attempt_id"] and snapshot.attempt_status == "failed"
        if seconds:
            assert sync.trigger_refresh() == {"status": "backoff", "attempt_id": None, "retry_after_seconds": seconds}
            clock.advance(seconds - 1)
        else:
            clock.advance(29)
        assert not sync.maybe_trigger_swr()
        sync.refresh(force=True)
        assert agy_stub.check_login_status.call_count == agy_stub.fetch_usage.call_count == count
        clock.advance(1)
    assert not sync.maybe_trigger_swr()
    agy_stub.fetch_usage.side_effect = None
    assert sync.trigger_refresh()["status"] == "started"
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert sync.get_snapshot().attempt_status == "success"
    assert agy_stub.fetch_usage.call_count == 5


def test_reenable_cannot_bypass_verified_accounts_backoff(sync, agy_stub):
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("403")
    sync.refresh()
    sync.update_preferences(enabled=False)
    sync.update_preferences(enabled=True)
    wait_for(lambda: not sync.get_snapshot().syncing)
    assert agy_stub.check_login_status.call_count == 2
    agy_stub.fetch_usage.assert_called_once()
    assert sync.trigger_refresh()["status"] == "backoff"
