from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app.models.account import identity_key
from app.models.usage_snapshot import PageState
from app.services.antigravity_connector import AgyUnavailableError, LoginStatus
from app.services.antigravity_snapshot_store import AntigravitySnapshotStore
from app.services.antigravity_sync_coordinator import AntigravitySyncCoordinator
from app.services.provider_prefs import ProviderPrefsStore
from app.services.source_errors import AnalyticsPageChangedError, SessionExpiredError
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


@pytest.fixture
def cold(sync, clock, agy_stub):
    assert sync.refresh().state == PageState.READY
    agy_stub.reset_mock()
    clock.advance(5)
    restored = AntigravitySyncCoordinator(
        agy_stub, sync._store, sync._prefs_store, now=lambda: clock.now, network_available=lambda: clock.online,
    )
    yield restored
    restored.stop()


def test_preload_validates_history_without_touching_disk(sync, clock):
    sync.refresh()
    path = sync._store.snapshot_path
    original = json.loads(path.read_text())
    for field, invalid in [
        ("version", True), ("version", 1.0), ("version", 2),
        ("account_identity_key", ""), ("account_identity_key", "x" * 64), ("account_identity_key", None),
        ("last_success_at", None), ("last_success_at", "2026-08-31T02:00:00"),
        ("last_success_at", "1970-01-01T00:00:00Z"), ("last_success_at", "9999-12-31T00:00:00Z"),
        ("last_success_at", (clock.now + timedelta(seconds=1)).isoformat()),
        ("last_success_at", 1788200000), ("last_success_at", "invalid"),
        ("groups", []), ("groups", [{}]), ("remaining_pct", None), ("remaining_pct", -1),
        ("remaining_pct", 101), ("remaining_pct", True), ("remaining_pct", "70"),
    ]:
        raw = json.loads(json.dumps(original))
        if field == "last_success_at":
            raw["summary"][field] = invalid
        elif field == "remaining_pct":
            raw["groups"][0]["metrics"][0][field] = invalid
        else:
            raw[field] = invalid
        path.write_text(json.dumps(raw))
        before = path.stat()
        assert sync._store.load_unverified(now=clock.now) is None, (field, invalid)
        assert path.stat().st_mtime_ns == before.st_mtime_ns and path.stat().st_ino == before.st_ino
        assert json.loads(path.read_text()) == raw
    original["groups"][0]["metrics"][0]["remaining_pct"] = 0
    original["summary"]["last_success_at"] = "2026-09-01T08:00:00+08:00"
    path.write_text(json.dumps(original))
    pending = sync._store.load_unverified(now=clock.now)
    assert pending.groups[0].metrics[0].remaining_pct == 0
    assert pending.summary.last_success_at == clock.now
    assert pending.summary.next_sync_at is pending.summary.last_attempt_at is None
    path.write_bytes(b"\xff")
    assert sync._store.load_unverified() is None and path.read_bytes() == b"\xff"


def test_cold_preview_promotes_only_after_login_then_always_fetches_usage(wait_release, cold, sync, agy_stub, clock):
    first = sync.get_snapshot()
    preview = cold.get_snapshot(include_unverified_preview=True)
    assert preview.unverified_preview and preview.availability == "detecting"
    assert preview.account_label is preview.cli_version is None and preview.state == PageState.STALE
    assert preview.groups == first.groups and preview.summary.last_success_at == first.summary.last_success_at
    assert preview.summary.last_attempt_at is preview.summary.next_sync_at is None
    assert not preview.syncing and preview.attempt_id is preview.attempt_status is None
    assert cold._identity_key is None and cold._current.groups == []
    assert not cold.get_snapshot().groups and cold.get_snapshot().summary.last_success_at is None
    assert not agy_stub.method_calls

    entered, release = threading.Event(), threading.Event()

    def fetch():
        entered.set()
        wait_release(release)
        return first.groups

    agy_stub.fetch_usage.side_effect = fetch
    cold.start()
    try:
        assert entered.wait(1)
        assert cold._pending_snapshot is None
        for local in (True, False):
            stale = cold.get_snapshot(include_unverified_preview=local)
            assert stale.state == PageState.STALE and stale.availability == "available"
            assert stale.groups == first.groups and stale.account_label == first.account_label
            assert stale.syncing and not stale.unverified_preview
            assert stale.summary.last_attempt_at == clock.now and stale.summary.next_sync_at is None
            assert stale.summary.last_success_at == first.summary.last_success_at
    finally:
        release.set()
    wait_for(lambda: not cold.get_snapshot().syncing)
    assert cold.get_snapshot().state == PageState.READY
    assert cold.get_snapshot().summary.last_success_at == clock.now
    assert [call[0] for call in agy_stub.method_calls] == ["check_version", "check_login_status", "fetch_usage", "check_login_status"]


@pytest.mark.parametrize("email", ["other@example.test", "test-other@example.test"])
def test_cold_account_switch_purges_previous_quota_before_usage(cold, agy_stub, email):
    key = identity_key(email)
    agy_stub.check_login_status.return_value = LoginStatus("available", email[:4] + "****@example.test", key)
    seen = []

    def fetch():
        seen.append((cold.get_snapshot(include_unverified_preview=True), cold._store.snapshot_path.exists()))
        raise ConnectorNetworkError("offline")

    agy_stub.fetch_usage.side_effect = fetch
    after = cold.refresh()
    assert len(seen) == 1 and not seen[0][1]
    for snapshot in (seen[0][0], after, cold.get_snapshot()):
        assert not snapshot.groups and not snapshot.unverified_preview
        assert snapshot.summary.last_success_at is None
    assert cold._pending_snapshot is None and cold._identity_key == key
    assert not cold._store.snapshot_path.exists()


@pytest.mark.parametrize("reason", ["not_logged_in", "api_key", "not_installed", "unsupported_version"])
def test_definitive_probe_drops_preview(cold, agy_stub, reason):
    signed_out = reason in {"not_logged_in", "api_key"}
    if signed_out:
        agy_stub.check_login_status.return_value = LoginStatus(reason)
    else:
        agy_stub.check_version.side_effect = AgyUnavailableError(reason)
    assert cold.refresh().availability == reason
    assert cold._pending_snapshot is None and cold._identity_key is None
    assert not cold.get_snapshot(include_unverified_preview=True).groups
    assert cold._store.snapshot_path.exists() == (not signed_out)
    agy_stub.fetch_usage.assert_not_called()


@pytest.mark.parametrize("failure", [ConnectorTimeoutError, ConnectorNetworkError, AnalyticsPageChangedError])
def test_inconclusive_cold_probe_keeps_only_private_history_and_retries(cold, clock, agy_stub, failure):
    path = cold._store.snapshot_path
    before = path.read_bytes()
    clock.online = False
    agy_stub.check_login_status.side_effect = failure("private")
    cold.start()
    wait_for(lambda: not cold.get_snapshot().syncing)
    public = cold.get_snapshot()
    assert not public.groups and public.account_label is public.summary.last_success_at is None
    preview = cold.get_snapshot(include_unverified_preview=True)
    assert preview.unverified_preview and preview.availability == "probe_failed"
    assert preview.groups and preview.account_label is None and "private" not in preview.message
    assert cold._identity_key is None and path.read_bytes() == before
    agy_stub.fetch_usage.assert_not_called()
    clock.online = True
    clock.advance(301)
    agy_stub.check_login_status.side_effect = None
    assert cold.refresh().state == PageState.READY
    assert cold._pending_snapshot is None
    agy_stub.fetch_usage.assert_called_once()


def test_offline_but_locally_verified_start_shows_last_record(cold, clock, agy_stub):
    clock.online = False
    cold.start()
    wait_for(lambda: not cold.get_snapshot().syncing)
    snapshot = cold.get_snapshot()
    assert snapshot.state == PageState.STALE and snapshot.groups and not snapshot.unverified_preview
    assert "上次成功数据" in snapshot.message
    agy_stub.fetch_usage.assert_not_called()


def test_disabled_start_does_not_read_cache(sync, agy_stub, monkeypatch):
    sync.update_preferences(enabled=False)
    monkeypatch.setattr(sync._store, "load_unverified", lambda **kw: pytest.fail("read while disabled"))
    cold = AntigravitySyncCoordinator(agy_stub, sync._store, sync._prefs_store)
    assert cold._pending_snapshot is None and not cold.get_snapshot(include_unverified_preview=True).groups


@pytest.mark.parametrize("action", ["disable", "relogin", "config", "stop"])
def test_invalidated_pending_history_cannot_reappear_after_late_failure(wait_release, cold, agy_stub, action):
    entered, release = threading.Event(), threading.Event()

    def login():
        entered.set()
        wait_release(release)
        raise ConnectorTimeoutError("timeout")

    agy_stub.check_login_status.side_effect = login
    cold.start()
    try:
        assert entered.wait(1)
        assert cold.get_snapshot(include_unverified_preview=True).groups
        if action == "disable":
            cold.update_preferences(enabled=False)
            cold.update_preferences(enabled=True)
        elif action == "relogin":
            agy_stub.start_login.return_value = True
            assert cold.trigger_login()
            agy_stub.start_login.call_args.args[0]()
        elif action == "config":
            cold.update_preferences(refresh_mode="manual")
        else:
            cold.stop()
        assert cold._pending_snapshot is None
        assert not cold.get_snapshot(include_unverified_preview=True).groups
    finally:
        release.set()
    wait_for(lambda: cold._job is None)
    assert not cold.get_snapshot(include_unverified_preview=True).groups
    assert cold._store.snapshot_path.exists()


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
    assert agy_stub.check_login_status.call_count == 4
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


def test_swr_is_nonblocking_mergeable_and_checks_network(wait_release, sync, clock, agy_stub):
    ready = sync.refresh()
    entered, release = threading.Event(), threading.Event()

    def fetch():
        entered.set()
        wait_release(release)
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
    assert agy_stub.check_login_status.call_count == 4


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
    assert agy_stub.check_login_status.call_count == 4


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
    assert agy_stub.check_login_status.call_count == 6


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
    assert agy_stub.check_login_status.call_count == 10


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
    agy_stub.check_login_status.side_effect = [agy_stub.check_login_status.return_value, LoginStatus("not_logged_in")]
    clock.advance(30)
    snapshot = sync.refresh()
    assert snapshot.state == PageState.REAUTH_REQUIRED and not snapshot.groups
    assert agy_stub.fetch_usage.call_count == 2
    assert agy_stub.check_login_status.call_count == 4
    assert sync._identity_key is sync._pending_snapshot is None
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
    assert agy_stub.check_login_status.call_count == 3
    agy_stub.fetch_usage.assert_called_once()


def test_disabling_invalidates_inflight_fetch_and_reenable_warms_once(wait_release, sync, agy_stub, tmp_path):
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        wait_release(release)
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
    assert agy_stub.check_login_status.call_count == 3 and agy_stub.fetch_usage.call_count == 2


def test_redetect_during_regular_fetch_discards_previous_result(wait_release, sync, agy_stub, clock):
    first = sync.refresh()
    entered, release = threading.Event(), threading.Event()
    clock.advance(690)

    def slow():
        entered.set()
        wait_release(release)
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
    assert agy_stub.check_login_status.call_count == 4
    assert agy_stub.fetch_usage.call_count == 2


def test_snapshot_reads_and_swr_do_not_wait_for_disk(wait_release, sync, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_save(*args):
        entered.set()
        wait_release(release)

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
    wait_release, sync, agy_stub, clock, tmp_path, monkeypatch, caplog, action,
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
            wait_release(release)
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


def test_failed_regular_login_check_hides_previously_verified_data(sync, agy_stub, clock):
    initial = sync.refresh()
    agy_stub.check_login_status.side_effect = ConnectorTimeoutError("timeout")
    clock.advance(30)
    stale = sync.refresh()
    assert not stale.groups and stale.availability == "probe_failed"
    assert sync.get_snapshot(include_unverified_preview=True).groups == initial.groups
    agy_stub.check_login_status.side_effect = None
    agy_stub.check_login_status.return_value = LoginStatus("not_logged_in")
    agy_stub.fetch_usage.side_effect = None
    clock.advance(30)
    snapshot = sync.refresh()
    assert snapshot.availability == "not_logged_in" and not snapshot.groups
    assert agy_stub.fetch_usage.call_count == 1
    assert agy_stub.check_login_status.call_count == 4


def test_failed_auth_recheck_is_private_until_identity_confirmed(sync, agy_stub, clock):
    initial = sync.refresh()
    agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    agy_stub.check_login_status.side_effect = [
        agy_stub.check_login_status.return_value, ConnectorTimeoutError("timeout"), LoginStatus("not_logged_in"),
    ]
    clock.advance(30)
    failed = sync.refresh()
    assert agy_stub.fetch_usage.call_count == 2 and agy_stub.check_login_status.call_count == 4
    assert failed.availability == "probe_failed" and failed.account_label is None and not failed.groups
    preview = sync.get_snapshot(include_unverified_preview=True)
    assert preview.unverified_preview and preview.account_label is None and preview.groups == initial.groups
    assert sync._store.snapshot_path.exists()
    clock.advance(30)
    assert sync.refresh().availability == "not_logged_in"
    assert agy_stub.check_login_status.call_count == 5 and agy_stub.fetch_usage.call_count == 2
    assert not sync._store.snapshot_path.exists() and sync._pending_snapshot is None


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
    assert agy_stub.check_login_status.call_count == 3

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
        assert agy_stub.fetch_usage.call_count == count
        assert agy_stub.check_login_status.call_count == 2 * count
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
    assert agy_stub.check_login_status.call_count == 3
    agy_stub.fetch_usage.assert_called_once()
    assert sync.trigger_refresh()["status"] == "backoff"


@pytest.mark.parametrize("phase", ["before", "after", "expired"])
@pytest.mark.parametrize("failure", [
    ConnectorTimeoutError("timeout"), AnalyticsPageChangedError("unknown"),
    SessionExpiredError("expired"), LoginStatus("unknown"), LoginStatus("available"),
])
def test_inconclusive_identity_withdraws_warm_binding(sync, clock, agy_stub, phase, failure):
    ready = sync.refresh()
    path = sync._store.snapshot_path
    saved = path.read_bytes()
    account = agy_stub.check_login_status.return_value
    if phase == "expired":
        agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    agy_stub.check_login_status.side_effect = [failure] if phase == "before" else [account, failure]
    clock.advance(30)
    public = sync.refresh()
    assert public.availability == "probe_failed" and public.state == PageState.ERROR
    assert public.account_label is public.summary.last_success_at is public.summary.updated_at is None
    assert not public.groups and not public.unverified_preview and sync._identity_key is None
    assert sync._restricted_identity == account.identity_key
    preview = sync.get_snapshot(include_unverified_preview=True)
    assert preview.unverified_preview and preview.groups == ready.groups and preview.account_label is None
    assert preview.summary.last_success_at == ready.summary.last_success_at
    assert path.read_bytes() == saved
    assert agy_stub.fetch_usage.call_count == (1 if phase == "before" else 2)


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("prior_429", [False, True])
def test_usage_switch_discards_attempt_and_allows_immediate_refresh(
    sync, clock, agy_stub, monkeypatch, expired, prior_429,
):
    ready = sync.refresh()
    clock.advance(30)
    if prior_429:
        agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
        assert sync.refresh().summary.next_sync_at == clock.now + timedelta(seconds=300)
        clock.advance(300)
    agy_stub.reset_mock()
    other = LoginStatus("available", ready.account_label, identity_key("test-other@example.test"))
    discarded_groups = ready.model_copy(deep=True).groups
    discarded_groups[0].metrics[0].remaining_pct = 12
    fresh_groups = ready.model_copy(deep=True).groups
    fresh_groups[0].metrics[0].remaining_pct = 76
    save = Mock(wraps=sync._store.save)
    monkeypatch.setattr(sync._store, "save", save)

    def switch_during_fetch():
        agy_stub.check_login_status.return_value = other
        if expired:
            raise SessionExpiredError("expired")
        return discarded_groups

    agy_stub.fetch_usage.side_effect = switch_during_fetch
    request = sync.trigger_refresh()
    assert request["status"] == "started" and request["attempt_id"]
    wait_for(lambda: sync._job is None)
    switched = sync.get_snapshot()
    assert agy_stub.check_login_status.call_count == 2
    agy_stub.fetch_usage.assert_called_once()
    save.assert_not_called()
    assert not sync._store.snapshot_path.exists() and sync._pending_snapshot is None
    assert sync._identity_key == other.identity_key and switched.availability == "available"
    assert switched.account_label == other.masked_email and switched.message is None
    assert not switched.groups and switched.summary.last_success_at is None
    assert switched.summary.last_attempt_at is None
    assert switched.summary.next_sync_at == clock.now
    assert switched.attempt_id is switched.attempt_status is None and not switched.syncing
    assert sync._retry_at is sync._restricted_identity is None and sync._backoff_level == 0

    agy_stub.fetch_usage.side_effect = None
    agy_stub.fetch_usage.return_value = fresh_groups
    retry = sync.trigger_refresh()
    assert retry["status"] == "started" and retry["attempt_id"] != request["attempt_id"]
    wait_for(lambda: sync._job is None)
    fresh = sync.get_snapshot()
    assert fresh.attempt_id == retry["attempt_id"] and fresh.attempt_status == "success"
    assert fresh.state == PageState.READY and fresh.groups == fresh_groups
    save.assert_called_once()
    assert save.call_args.args[1] == other.identity_key
    assert sync._store.load(other.identity_key, now=clock.now).groups == fresh_groups


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("result", ["not_logged_in", "api_key"])
def test_usage_recheck_discards_result_on_sign_out(sync, clock, agy_stub, expired, result):
    sync.refresh()
    account = agy_stub.check_login_status.return_value
    agy_stub.check_login_status.side_effect = [account, LoginStatus(result)]
    if expired:
        agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    clock.advance(30)
    snapshot = sync.refresh()
    assert agy_stub.check_login_status.call_count == 4 and agy_stub.fetch_usage.call_count == 2
    assert not sync._store.snapshot_path.exists() and sync._pending_snapshot is None
    assert not snapshot.groups and snapshot.summary.last_success_at is None
    assert sync._retry_at is sync._restricted_identity is None and sync._backoff_level == 0
    assert snapshot.availability == result and snapshot.state == PageState.REAUTH_REQUIRED
    assert sync._identity_key is snapshot.account_label is None


def test_session_expired_counts_only_after_same_account_confirmed(sync, clock, agy_stub):
    ready = sync.refresh()
    clock.advance(30)
    agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    failed = sync.refresh()
    assert failed.state == PageState.STALE and failed.groups == ready.groups
    assert failed.summary.next_sync_at == clock.now + timedelta(seconds=300)
    assert agy_stub.check_login_status.call_count == 4


@pytest.mark.parametrize("phase", ["before", "after", "expired"])
@pytest.mark.parametrize("first_error,later_error,delays", [
    (ConnectorTimeoutError, ConnectorTimeoutError, (15, 300, 900, 1800, None)),
    (ConnectorTimeoutError, ConnectorRateLimitedError, (15, 300, 900, 1800, None)),
    (ConnectorRateLimitedError, ConnectorRateLimitedError, (300, 900, 1800, None)),
])
def test_identity_retry_progression_and_protected_redetect(
    sync, clock, agy_stub, phase, first_error, later_error, delays,
):
    sync.refresh()
    account = agy_stub.check_login_status.return_value
    if phase == "expired":
        agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    clock.advance(30)
    for index, delay in enumerate(delays):
        failure = (later_error if index else first_error)("failed")
        agy_stub.check_login_status.side_effect = [failure] if phase == "before" else [account, failure]
        failed = sync.refresh()
        due = clock.now + timedelta(seconds=delay) if delay else None
        assert failed.availability == "probe_failed" and failed.summary.next_sync_at == due
        assert sync._paused == (delay is None)
        count = agy_stub.fetch_usage.call_count
        level = sync._backoff_level
        clock.advance(1)
        agy_stub.check_login_status.side_effect = [account, ConnectorTimeoutError("slow"), account]
        for expected in ("available", "probe_failed", "available"):
            checked = sync.redetect()
            assert checked.availability == expected
            assert checked.summary.last_attempt_at == failed.summary.last_attempt_at
            assert checked.summary.next_sync_at == due and sync._backoff_level == level
            assert sync._paused == (delay is None) and agy_stub.fetch_usage.call_count == count
        if delay:
            clock.advance(max(delay, 30) - 1)


def test_clock_rollback_blocks_pending_preview_and_promotion(cold, clock, agy_stub):
    clock.advance(-6)
    assert not cold.get_snapshot(include_unverified_preview=True).groups
    agy_stub.fetch_usage.side_effect = ConnectorNetworkError("offline")
    failed = cold.refresh()
    assert not failed.groups and failed.summary.last_success_at is None
    assert cold._pending_snapshot is None and cold._store.snapshot_path.exists()


@pytest.mark.parametrize("failure,expected", [
    (None, PageState.EMPTY),
    (ConnectorNetworkError, PageState.ERROR),
    (ConnectorRateLimitedError, PageState.RATE_LIMITED),
])
def test_clock_rollback_hides_warm_quota_until_clock_recovers(sync, clock, agy_stub, failure, expected):
    ready = sync.refresh()
    key = sync._identity_key
    saved = sync._store.snapshot_path.read_bytes()
    clock.advance(-3600)
    if failure:
        agy_stub.fetch_usage.side_effect = failure("failed")
        failed = sync.refresh()
        assert failed.state == expected and failed.attempt_status == "failed"
        assert sync.trigger_refresh()["status"] == "backoff"
    for local in (False, True):
        hidden = sync.get_snapshot(include_unverified_preview=local)
        assert not hidden.groups and not hidden.unverified_preview
        assert hidden.summary.updated_at is hidden.summary.last_success_at is None
        assert hidden.state == expected and "上次" not in (hidden.message or "")
        assert hidden.availability == "available" and hidden.account_label == ready.account_label
        if failure:
            assert hidden.summary.next_sync_at == sync._retry_at
    assert sync._identity_key == key and sync._store.snapshot_path.read_bytes() == saved
    clock.advance(3600)
    restored = sync.get_snapshot()
    assert restored.groups == ready.groups and restored.summary.last_success_at == clock.now
    assert restored.state == (PageState.STALE if failure else PageState.READY)
    if failure:
        assert "上次成功数据" in restored.message


def test_new_success_during_clock_rollback_replaces_future_history(sync, clock, agy_stub):
    ready = sync.refresh()
    clock.advance(-3600)
    assert not sync.get_snapshot().groups
    fresh = ready.model_copy(deep=True).groups
    fresh[0].metrics[0].remaining_pct = 23
    agy_stub.fetch_usage.return_value = fresh
    result = sync.refresh()
    assert result.state == PageState.READY and result.summary.last_success_at == clock.now
    assert result.groups == fresh and result.groups != ready.groups
    assert sync._store.load(sync._identity_key, now=clock.now).groups == fresh
    clock.advance(3600)
    assert sync.get_snapshot(include_unverified_preview=True).groups == fresh


def test_negative_elapsed_time_does_not_block_refresh(sync, clock, agy_stub):
    sync.refresh()
    clock.advance(-1)
    assert sync.maybe_trigger_swr()
    wait_for(lambda: sync._job is None)
    assert agy_stub.fetch_usage.call_count == 2 and sync.get_snapshot().summary.last_success_at == clock.now


@pytest.mark.parametrize("value,valid", [
    (None, True), ("2026-09-01T00:00:00Z", True), ("2026-09-01T08:00:00.123+08:00", True),
    (True, False), (1788200000, False), ("1788200000", False), ("2026-09-01T08:00:00", False),
    ("2026-02-30T08:00:00Z", False), ("2026-09-01T08:00:00+00:60", False),
    ("2026-09-01T08:00:00-24:00", False), ("2026-09-01T08:00:00+01:99", False),
])
def test_cache_reset_time_requires_iso_timezone(sync, clock, value, valid):
    sync.refresh()
    path = sync._store.snapshot_path
    raw = json.loads(path.read_text())
    raw["groups"][0]["metrics"][0]["reset_at"] = value
    path.write_text(json.dumps(raw))
    assert (sync._store.load_unverified(now=clock.now) is not None) == valid
    assert (sync._store.load(sync._identity_key, now=clock.now) is not None) == valid
    assert json.loads(path.read_text()) == raw


@pytest.mark.parametrize("action", ["stop", "disable", "login"])
@pytest.mark.parametrize("stage", ["bound", "signed_out", "mismatch"])
def test_invalidated_worker_cannot_schedule_or_clear(
    wait_release, sync, clock, agy_stub, monkeypatch, action, stage,
):
    sync.refresh()
    clock.advance(30)
    entered, release = threading.Event(), threading.Event()
    path = sync._store.snapshot_path
    if stage == "bound":
        original_bind = sync._bind

        def delayed_bind(*args, **kwargs):
            result = original_bind(*args, **kwargs)
            entered.set()
            wait_release(release)
            return result

        monkeypatch.setattr(sync, "_bind", delayed_bind)
    else:
        original_clear = sync._store.clear

        def delayed_clear(*args, **kwargs):
            entered.set()
            wait_release(release)
            original_clear(*args, **kwargs)

        monkeypatch.setattr(sync._store, "clear", delayed_clear)
        agy_stub.check_login_status.return_value = (
            LoginStatus("not_logged_in") if stage == "signed_out"
            else LoginStatus("available", "othe****@example.test", identity_key("other@example.test"))
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(sync.redetect)
        try:
            assert entered.wait(1)
            if action == "stop":
                sync.stop()
            elif action == "disable":
                sync.update_preferences(enabled=False)
            else:
                agy_stub.start_login.return_value = True
                assert sync.trigger_login()
            path.write_bytes(b"newer cache")
        finally:
            release.set()
        result = job.result(2)
    assert result.summary.last_attempt_at is None and not result.groups
    assert path.read_bytes() == b"newer cache"
    agy_stub.fetch_usage.assert_called_once()


@pytest.mark.parametrize("expired", [False, True])
def test_recheck_timeout_auto_retries_after_fifteen_seconds(sync, clock, agy_stub, expired):
    sync.start()
    wait_for(lambda: sync._job is None)
    account = agy_stub.check_login_status.return_value
    if expired:
        agy_stub.fetch_usage.side_effect = SessionExpiredError("expired")
    agy_stub.check_login_status.side_effect = [account, ConnectorTimeoutError("timeout")] * 2
    clock.advance(30)
    failed = sync.refresh()
    assert failed.summary.next_sync_at == clock.now + timedelta(seconds=15)
    clock.advance(15)
    sync.record_viewer_activity("panel")
    wait_for(lambda: agy_stub.fetch_usage.call_count == 3 and sync._job is None)
    assert sync._seconds_until_next_sync() == 300
    assert sync._identity_key is None and sync._restricted_identity == account.identity_key


def test_failed_redetect_during_usage_429_preserves_original_deadline(sync, clock, agy_stub):
    sync.refresh()
    clock.advance(30)
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
    failed = sync.refresh()
    clock.advance(250)
    agy_stub.check_login_status.side_effect = ConnectorTimeoutError("timeout")
    private = sync.redetect()
    assert private.availability == "probe_failed" and not private.groups
    assert private.summary.next_sync_at == failed.summary.next_sync_at
    agy_stub.check_login_status.side_effect = None
    recovered = sync.redetect()
    assert recovered.summary.last_attempt_at == failed.summary.last_attempt_at
    assert recovered.summary.next_sync_at == failed.summary.next_sync_at
    assert agy_stub.fetch_usage.call_count == 2
    clock.advance(50)
    assert sync.refresh().summary.next_sync_at == clock.now + timedelta(seconds=900)


@pytest.mark.parametrize("error_cls", [
    ConnectorRateLimitedError,
    ConnectorTimeoutError,
    ConnectorNetworkError,
    AnalyticsPageChangedError,
])
def test_usage_error_after_account_switch_rebinds_without_exposing_old_account_or_stalling(
    sync, clock, agy_stub, error_cls,
):
    ready = sync.refresh()
    clock.advance(30)
    other = LoginStatus("available", "othe****@example.test", identity_key("other@example.test"))
    fresh_groups = ready.model_copy(deep=True).groups
    fresh_groups[0].metrics[0].remaining_pct = 81

    def switch_and_fail():
        agy_stub.check_login_status.return_value = other
        raise error_cls("upstream error")

    agy_stub.fetch_usage.side_effect = switch_and_fail
    switched = sync.refresh()
    assert switched.availability == "available"
    assert switched.account_label == other.masked_email
    assert not switched.groups and switched.summary.last_success_at is None
    assert switched.summary.last_attempt_at is None
    assert switched.summary.next_sync_at == clock.now
    assert sync._retry_at is None and sync._backoff_level == 0

    # Background auto-sync must automatically recover Account B without manual refresh.
    agy_stub.fetch_usage.side_effect = None
    agy_stub.fetch_usage.return_value = fresh_groups
    sync.start()
    sync.record_viewer_activity("dashboard")
    wait_for(lambda: sync.get_snapshot().state == PageState.READY and sync._job is None)
    assert sync.get_snapshot().groups == fresh_groups


def test_cooldown_protected_redetect_timeout_keeps_auto_sync_scheduled(sync, clock, agy_stub):
    sync.start()
    wait_for(lambda: sync.get_snapshot().state == PageState.READY and sync._job is None)
    clock.advance(2)
    agy_stub.check_login_status.side_effect = ConnectorTimeoutError("timeout")
    failed = sync.redetect()
    assert failed.availability == "probe_failed" and not failed.groups
    assert failed.summary.next_sync_at == clock.now + timedelta(seconds=28)

    # Second redetect succeeding inside cooldown must restore a valid schedule rather than None.
    agy_stub.check_login_status.side_effect = None
    clock.advance(3)
    recovered_in_cooldown = sync.redetect()
    assert recovered_in_cooldown.availability == "available"
    assert recovered_in_cooldown.summary.next_sync_at is not None
    assert agy_stub.fetch_usage.call_count == 1

    # Once regular schedule is reached with active viewer, background scheduler automatically refreshes.
    clock.advance(700)
    sync.record_viewer_activity("panel")
    wait_for(lambda: agy_stub.fetch_usage.call_count == 2 and sync._job is None)
    assert sync.get_snapshot().state == PageState.READY


def test_backoff_deadline_clamped_after_clock_rollback(sync, clock, agy_stub):
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
    failed = sync.refresh()
    assert failed.summary.next_sync_at == clock.now + timedelta(seconds=300)
    clock.advance(-18000)
    req = sync.trigger_refresh()
    assert req["status"] == "backoff"
    assert 0 < req["retry_after_seconds"] <= 300
    assert sync.get_snapshot().summary.next_sync_at == clock.now + timedelta(seconds=300)
    clock.advance(300)
    agy_stub.fetch_usage.side_effect = None
    assert sync.refresh().state == PageState.READY


def test_switching_to_another_account_and_back_preserves_original_429_backoff(sync, clock, agy_stub):
    account_a = agy_stub.check_login_status.return_value
    account_b = LoginStatus("available", "bbbb****@example.test", identity_key("b@example.test"))
    agy_stub.fetch_usage.side_effect = ConnectorRateLimitedError("429")
    limited = sync.refresh()
    assert limited.state == PageState.RATE_LIMITED
    assert agy_stub.fetch_usage.call_count == 1

    # Switch to B and succeed: B must not inherit A's restriction.
    agy_stub.fetch_usage.side_effect = None
    agy_stub.check_login_status.return_value = account_b
    ready_b = sync.redetect()
    assert ready_b.state == PageState.READY and ready_b.account_label == account_b.masked_email
    assert agy_stub.fetch_usage.call_count == 2

    # Switch back to A within A's 300s backoff window: neither redetect nor normal refresh may bypass A's backoff.
    agy_stub.check_login_status.return_value = account_a
    clock.advance(35)
    back_via_refresh = sync.refresh()
    assert back_via_refresh.account_label == account_a.masked_email
    assert agy_stub.fetch_usage.call_count == 2
    assert sync.trigger_refresh()["status"] == "backoff"
    assert back_via_refresh.summary.next_sync_at == limited.summary.next_sync_at

    back_a = sync.redetect()
    assert back_a.account_label == account_a.masked_email
    assert agy_stub.fetch_usage.call_count == 2
    assert sync.trigger_refresh()["status"] == "backoff"
