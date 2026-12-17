from __future__ import annotations

import logging
import random
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot
from app.services.antigravity_connector import AgyUnavailableError, AntigravityConnector, LoginStatus
from app.services.antigravity_snapshot_store import AntigravitySnapshotStore
from app.services.provider_prefs import REFRESH_SECONDS, ProviderPrefsStore, RefreshMode
from app.services.refresh_request import refresh_request
from app.services.source_errors import AnalyticsPageChangedError, SessionExpiredError
from app.services.usage_connectors import ConnectorNetworkError, ConnectorRateLimitedError, ConnectorTimeoutError


logger = logging.getLogger(__name__)


class _SnapshotSaveCancelled(Exception):
    pass


class AntigravitySyncCoordinator:
    VIEWER_TTL_SECONDS = 120
    SWR_AGE_SECONDS = 120
    COOLDOWN_SECONDS = 30
    FIRST_RETRY_SECONDS = 15
    BACKOFF_SECONDS = (300, 900, 1800)

    def __init__(
        self,
        connector: AntigravityConnector,
        snapshot_store: AntigravitySnapshotStore,
        prefs_store: ProviderPrefsStore,
        network_available: Callable[[], Optional[bool]] = lambda: True,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._connector = connector
        self._store = snapshot_store
        self._prefs_store = prefs_store
        self._prefs = prefs_store.load()
        self._network_available = network_available
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._condition = threading.Condition()
        self._preferences_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._job: Optional[threading.Event] = None
        self._stopped = False
        self._generation = 0
        self._attempt_generation = 0
        self._attempt_id: Optional[str] = None
        self._attempt_status: Optional[str] = None
        self._login_pending = False
        self._probing = False
        self._probe_pending = False
        self._needs_probe = True
        self._identity_key: Optional[str] = None
        self.last_viewer_activity_at: Optional[datetime] = None
        self._current = self._empty()
        self._reset_failures()

    def _empty(self, availability: Optional[str] = None, **fields) -> ProviderSnapshot:
        return ProviderSnapshot(
            provider_id="antigravity", label="Antigravity", enabled=self._prefs.enabled,
            availability=availability or ("detecting" if self._prefs.enabled else "disabled"),
            refresh_mode=self._prefs.refresh_mode, **fields,
        )

    def _reset_failures(self) -> None:
        self._backoff_level = 0
        self._retry_at: Optional[datetime] = None
        self._paused = False
        self._restricted_identity: Optional[str] = None
        self._restricted_attempt: Optional[datetime] = None

    def start(self) -> None:
        with self._condition:
            if self._thread and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(target=self._run, name="token-bi-agy-sync", daemon=True)
            self._thread.start()
            if self._prefs.enabled:
                self._request_probe()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._generation += 1
            self._probe_pending = False
            self._login_pending = False
            self._condition.notify_all()
        if self._thread:
            self._thread.join(timeout=1.0)

    def get_snapshot(self, trigger_swr: bool = False) -> ProviderSnapshot:
        with self._condition:
            if trigger_swr:
                self.maybe_trigger_swr()
            valid = self._prefs.enabled and not self._stopped and self._attempt_generation == self._generation
            return self._current.model_copy(update={
                "syncing": valid and self._job is not None,
                "attempt_id": self._attempt_id if valid else None,
                "attempt_status": self._attempt_status if valid else None,
            })

    def preferences(self) -> dict:
        with self._condition:
            return {"antigravity": self._prefs.model_dump()}

    def update_preferences(self, enabled: Optional[bool] = None,
                           refresh_mode: Optional[RefreshMode] = None) -> ProviderSnapshot:
        with self._preferences_lock:
            prefs = self._prefs_store.update(enabled, refresh_mode)
            with self._condition:
                old, self._prefs = self._prefs, prefs
                if old.enabled != prefs.enabled:
                    self._generation += 1
                    self._identity_key = None
                    self._current = self._empty()
                    self._probe_pending = False
                    if prefs.enabled:
                        self._request_probe()
                elif old.refresh_mode != prefs.refresh_mode:
                    self._current = self._current.model_copy(update={"refresh_mode": prefs.refresh_mode})
                    if not self._retry_at and not self._paused:
                        self._schedule_regular()
                self._condition.notify_all()
                return self.get_snapshot()

    def record_viewer_activity(self, viewer: str) -> None:
        if viewer in {"panel", "dashboard"}:
            with self._condition:
                self.last_viewer_activity_at = self._now()
                self._condition.notify_all()

    def _set_schedule(self, **times) -> None:
        summary = self._current.summary.model_copy(update=times)
        self._current = self._current.model_copy(update={"summary": summary})

    def _schedule_regular(self) -> None:
        seconds = REFRESH_SECONDS.get(self._prefs.refresh_mode)
        success = self._current.summary.last_success_at
        due = None
        if seconds and success:
            due = success + timedelta(seconds=seconds * random.uniform(0.85, 1.15))
        self._set_schedule(next_sync_at=due)

    def _can_start(self) -> bool:
        return not self._stopped and self._prefs.enabled and not self._login_pending and self._job is None

    def _seconds_until_next_sync(self) -> Optional[float]:
        with self._condition:
            now = self._now()
            due = self._current.summary.next_sync_at
            if (not self._can_start() or self._paused or not due or self._prefs.refresh_mode == "manual"
                    or self.last_viewer_activity_at is None
                    or (now - self.last_viewer_activity_at).total_seconds() > self.VIEWER_TTL_SECONDS):
                return None
            return max(0.0, (due - now).total_seconds())

    def _run(self) -> None:
        with self._condition:
            while not self._stopped:
                delay = self._seconds_until_next_sync()
                if delay == 0:
                    if self._network_available() is not False:
                        self._launch(probe=self._needs_probe)
                        continue
                    delay = self.COOLDOWN_SECONDS
                self._condition.wait(timeout=None if delay is None else min(delay, 5.0))

    def _cooling_down(self, now: datetime) -> bool:
        attempt = self._current.summary.last_attempt_at
        return bool(attempt and (now - attempt).total_seconds() < self.COOLDOWN_SECONDS)

    def maybe_trigger_swr(self) -> bool:
        with self._condition:
            seconds = REFRESH_SECONDS.get(self._prefs.refresh_mode)
            if not seconds or self._paused:
                return False
            success = self._current.summary.last_success_at
            if success and (self._now() - success).total_seconds() < min(self.SWR_AGE_SECONDS, seconds):
                return False
            return self.trigger_refresh()["status"] == "started"

    def trigger_refresh(self) -> dict:
        with self._condition:
            if not self._prefs.enabled:
                return refresh_request("disabled")
            if self._stopped or self._login_pending or (self._job and self._attempt_generation != self._generation):
                return refresh_request("unavailable")
            if self._job:
                return refresh_request("joined", self._attempt_id)
            if self._current.availability not in {"available", "detecting", "probe_failed"}:
                return refresh_request("unavailable")
            now = self._now()
            if self._retry_at and now < self._retry_at:
                return refresh_request("backoff", delay=(self._retry_at - now).total_seconds())
            if self._cooling_down(now):
                elapsed = (now - self._current.summary.last_attempt_at).total_seconds()
                return refresh_request("cooldown", delay=self.COOLDOWN_SECONDS - elapsed)
            if self._network_available() is False:
                return refresh_request("unavailable")
            self._launch(probe=self._needs_probe or self._current.availability == "probe_failed")
            return refresh_request("started", self._attempt_id)

    def refresh(self, force: bool = False) -> ProviderSnapshot:
        # Legacy callers may still pass force. Every manual request uses the same risk limits.
        with self._condition:
            result = self.trigger_refresh()
            job = self._job if result["status"] in {"started", "joined"} else None
        if job:
            job.wait()
        return self.get_snapshot()

    def redetect(self) -> ProviderSnapshot:
        with self._condition:
            if self._stopped or not self._prefs.enabled or self._login_pending:
                return self.get_snapshot()
            if self._job and not self._probing:
                # A regular read cannot stand in for explicit account verification.
                self._generation += 1
                self._probe_pending = True
                self._condition.wait_for(lambda: self._stopped or not self._prefs.enabled
                                         or (not self._probe_pending and not self._job))
                return self.get_snapshot()
            job = self._job or self._launch(probe=True, respect_backoff=True)
        job.wait()
        return self.get_snapshot()

    def trigger_login(self) -> bool:
        with self._condition:
            if self._stopped or not self._prefs.enabled or self._login_pending:
                return False
            self._login_pending = True
            try:
                started = self._connector.start_login(self._login_finished)
            except AgyUnavailableError:
                started = False
            if not started:
                self._login_pending = False
                return False
            self._generation += 1
            self._probe_pending = False
            self._identity_key = None
            self._current = self._empty("logging_in")
            return True

    def _login_finished(self) -> None:
        with self._condition:
            self._login_pending = False
            if self._prefs.enabled and not self._stopped:
                if self._current.availability == "logging_in":
                    self._current = self._empty("detecting")
                self._request_probe()
            self._condition.notify_all()

    def _request_probe(self) -> None:
        # A result from before disable/login may still be draining. Never overlap CLI reads.
        if self._can_start():
            self._probe_pending = False
            self._launch(probe=True, respect_backoff=self._restricted_identity is not None)
        else:
            self._probe_pending = True

    def _launch(self, probe: bool, respect_backoff: bool = False) -> threading.Event:
        # Reserve the slot under the same lock used by SWR, the timer and manual refresh.
        job = threading.Event()
        self._job = job
        self._attempt_generation = self._generation
        self._attempt_id = uuid.uuid4().hex
        self._attempt_status = "running"
        self._probing = probe
        if probe:
            self._needs_probe = True
        attempt = self._now()
        if not respect_backoff:
            self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
        threading.Thread(
            target=self._collect, args=(self._generation, probe, respect_backoff, attempt, job),
            name="token-bi-agy-fetch", daemon=True,
        ).start()
        return job

    @contextmanager
    def _save_guard(self, generation: int, key: str):
        with self._condition:
            if (generation != self._generation or self._identity_key != key
                    or not self._prefs.enabled or self._stopped):
                raise _SnapshotSaveCancelled()
            yield

    def _collect(
        self, generation: int, probe: bool, respect_backoff: bool, attempt: datetime, job: threading.Event,
    ) -> None:
        success = False
        try:
            version = self._current.cli_version
            if probe:
                version = self._connector.check_version()
                if generation != self._generation:
                    return
            # Always confirm active CLI identity before fetching/committing quota so external
            # account switches can never mix Account B's quota into Account A's snapshot or cache.
            login = self._connector.check_login_status()
            bound, changed = self._bind(generation, login, version, attempt, preserve_schedule=respect_backoff)
            if not bound:
                return
            if respect_backoff and not changed:
                with self._condition:
                    now = self._now()
                    if self._paused or (self._retry_at and now < self._retry_at) or self._cooling_down(now):
                        return
                    self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
            if generation != self._generation:
                return
            if self._network_available() is False:
                raise ConnectorNetworkError("offline")
            try:
                groups = self._connector.fetch_usage()
            except SessionExpiredError:
                with self._condition:
                    if generation != self._generation:
                        return
                    # A failed identity check must not let a later read use the old binding.
                    self._needs_probe = True
                login = self._connector.check_login_status()
                bound_after, _ = self._bind(generation, login, self._current.cli_version, attempt)
                if not bound_after:
                    return
                raise
            if not any(metric.remaining_pct is not None for group in groups for metric in group.metrics):
                raise AnalyticsPageChangedError("Antigravity 未返回有效额度数值。")
            with self._condition:
                if generation != self._generation or not self._identity_key:
                    return
                completed = self._now()
                self._reset_failures()
                self._current = self._current.model_copy(update={
                    "groups": groups, "state": PageState.READY, "message": None,
                    "summary": DashboardSummary(
                        source_type="cli", source_detail="agy_usage_json", connector_name="antigravity_cli",
                        updated_at=completed, last_success_at=completed, last_attempt_at=attempt,
                    ),
                })
                self._schedule_regular()
                ready, key = self._current, self._identity_key
                success = True
            # Keep the job reserved while persisting, but never make a reader wait for fsync.
            try:
                self._store.save(ready, key, lambda: self._save_guard(generation, key))
            except _SnapshotSaveCancelled:
                return
            except OSError:
                logger.warning("antigravity_snapshot_persist_failed")
        except Exception as exc:
            with self._condition:
                if generation == self._generation:
                    self._record_failure(exc)
        finally:
            with self._condition:
                if generation == self._generation:
                    self._attempt_status = "success" if success else "failed"
                self._job = None
                self._probing = False
                if self._probe_pending and self._can_start():
                    self._probe_pending = False
                    self._launch(probe=True, respect_backoff=True)
                job.set()
                self._condition.notify_all()

    def _bind(
        self, generation: int, login: LoginStatus, version: Optional[str],
        attempt: datetime, preserve_schedule: bool = False,
    ) -> tuple[bool, bool]:
        if generation != self._generation:
            return False, False
        authenticated = login.availability == "available" and bool(login.identity_key)
        changed = self._identity_key != login.identity_key
        restored = None
        if not authenticated:
            try:
                self._store.clear()
            except OSError:
                logger.warning("antigravity_snapshot_clear_failed")
        elif changed:
            restored = self._store.load(login.identity_key)
        with self._condition:
            if generation != self._generation:
                return False, False
            if not authenticated:
                self._identity_key = None
                msg = (
                    "当前为 Gemini API Key 模式，官方 agy usage 仅支持 Google 账号订阅额度，请前往 Google AI Studio 查看或改用 Google OAuth 登录。"
                    if login.availability == "api_key"
                    else "请在 Antigravity CLI 使用 Google OAuth 登录。"
                )
                self._current = self._empty(
                    login.availability, cli_version=version, state=PageState.REAUTH_REQUIRED,
                    message=msg,
                )
                return False, changed
            if changed:
                self._current = restored or self._empty()
                self._identity_key = login.identity_key
                # Login or toggling the provider cannot wipe a known account's risk limits.
                if self._restricted_identity == login.identity_key:
                    self._set_schedule(last_attempt_at=self._restricted_attempt, next_sync_at=self._retry_at)
                    changed = False
                else:
                    self._reset_failures()
            self._needs_probe = False
            self._current = self._current.model_copy(update={
                "availability": "available", "cli_version": version,
                "account_label": login.masked_email, "refresh_mode": self._prefs.refresh_mode,
            })
            if not preserve_schedule or changed:
                self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
            return True, changed

    def _record_failure(self, exc: Exception) -> None:
        if isinstance(exc, AgyUnavailableError):
            self._identity_key = None
            msg = (
                "Antigravity CLI 版本过低，请升级至 1.5.22 或更高版本。"
                if exc.availability == "unsupported_version"
                else None
            )
            self._current = self._empty(exc.availability, cli_version=exc.version, message=msg)
            return
        if self._identity_key:
            self._restricted_identity = self._identity_key
            self._restricted_attempt = self._current.summary.last_attempt_at
        limited = isinstance(exc, ConnectorRateLimitedError)
        if isinstance(exc, (ConnectorNetworkError, ConnectorTimeoutError)) and not self._retry_at and not self._paused:
            delay = self.FIRST_RETRY_SECONDS
        elif self._backoff_level < len(self.BACKOFF_SECONDS):
            delay = self.BACKOFF_SECONDS[self._backoff_level]
            self._backoff_level += 1
        else:
            delay = None
            self._paused = True
        self._retry_at = self._now() + timedelta(seconds=delay) if delay else None
        state = PageState.RATE_LIMITED if limited else PageState.ERROR
        message = "Antigravity 请求受限。" if limited else "Antigravity 暂时无法同步。"
        if self._paused:
            message += "已暂停自动同步，请手动重试。"
        if self._current.groups:
            state = PageState.STALE
            message += "当前展示上次成功数据。"
        availability = self._current.availability
        if availability in {"logging_in", "detecting"}:
            availability = "probe_failed"
            self._needs_probe = True
        self._current = self._current.model_copy(update={
            "availability": availability, "state": state, "message": message,
        })
        self._set_schedule(next_sync_at=self._retry_at)
