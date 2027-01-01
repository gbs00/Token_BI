from __future__ import annotations

import logging
import random
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot
from app.services.antigravity_connector import AgyUnavailableError, AntigravityConnector, LoginStatus
from app.services.antigravity_snapshot_store import AntigravitySnapshotStore, CachedQuota
from app.services.provider_prefs import REFRESH_SECONDS, ProviderPrefsStore, RefreshMode
from app.services.refresh_request import refresh_request
from app.services.source_errors import AnalyticsPageChangedError, SessionExpiredError
from app.services.usage_connectors import ConnectorNetworkError, ConnectorRateLimitedError, ConnectorTimeoutError


logger = logging.getLogger(__name__)


class _SnapshotMutationCancelled(Exception):
    pass


@dataclass
class _AccountRestriction:
    backoff_level: int = 0
    retry_at: Optional[datetime] = None
    retry_delay: Optional[float] = None
    paused: bool = False
    last_attempt_at: Optional[datetime] = None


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
        self._pending_snapshot: Optional[CachedQuota] = (
            self._store.load_unverified(now=self._now()) if self._prefs.enabled else None
        )
        self._restrictions: dict[str, _AccountRestriction] = {}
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
        self._retry_delay: Optional[float] = None
        self._paused = False
        self._restricted_identity: Optional[str] = None
        self._restricted_attempt: Optional[datetime] = None

    def _sync_restriction(self) -> None:
        if not self._restricted_identity:
            return
        self._restrictions[self._restricted_identity] = _AccountRestriction(
            backoff_level=self._backoff_level,
            retry_at=self._retry_at,
            retry_delay=self._retry_delay,
            paused=self._paused,
            last_attempt_at=self._restricted_attempt,
        )
        if len(self._restrictions) > 64:
            oldest = next(iter(self._restrictions))
            if oldest != self._restricted_identity:
                self._restrictions.pop(oldest, None)

    def _retry_remaining(self, now: datetime) -> Optional[float]:
        if not self._retry_at:
            return None
        remaining = (self._retry_at - now).total_seconds()
        if self._retry_delay is not None and remaining > self._retry_delay:
            # Wall clock moved backward; re-anchor retry_at so backoff never stretches.
            self._retry_at = now + timedelta(seconds=self._retry_delay)
            self._sync_restriction()
            if self._current.summary.next_sync_at is not None:
                self._set_schedule(next_sync_at=self._retry_at)
            remaining = self._retry_delay
        return max(0.0, remaining)

    def _restore_restriction(self, identity_key: str, now: datetime) -> bool:
        saved = self._restrictions.get(identity_key)
        if not saved:
            return False
        retry_at = saved.retry_at
        if retry_at is not None and saved.retry_delay is not None:
            remaining = (retry_at - now).total_seconds()
            if remaining > saved.retry_delay:
                retry_at = now + timedelta(seconds=saved.retry_delay)
                saved.retry_at = retry_at
        self._backoff_level = saved.backoff_level
        self._retry_at = retry_at
        self._retry_delay = saved.retry_delay
        self._paused = saved.paused
        self._restricted_identity = identity_key
        self._restricted_attempt = saved.last_attempt_at
        return True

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
            self._pending_snapshot = None
            self._identity_key = None
            self._current = self._empty()
            self._generation += 1
            self._probe_pending = False
            self._login_pending = False
            self._condition.notify_all()
        if self._thread:
            self._thread.join(timeout=1.0)

    def get_snapshot(
        self, trigger_swr: bool = False, *, include_unverified_preview: bool = False,
    ) -> ProviderSnapshot:
        with self._condition:
            if trigger_swr:
                self.maybe_trigger_swr()
            valid = self._prefs.enabled and not self._stopped and self._attempt_generation == self._generation
            snapshot = self._current.model_copy(update={
                "syncing": valid and self._job is not None,
                "attempt_id": self._attempt_id if valid else None,
                "attempt_status": self._attempt_status if valid else None,
            })
            if snapshot.groups:
                # Clock rollback only affects visibility. Keep the verified history and retry schedule.
                if not self._valid_history(snapshot.summary):
                    return snapshot.model_copy(update={
                        "groups": [],
                        "state": PageState.EMPTY if snapshot.state in {PageState.READY, PageState.STALE}
                        else snapshot.state,
                        "summary": snapshot.summary.model_copy(update={
                            "updated_at": None, "last_success_at": None,
                        }),
                    })
                if snapshot.state in {PageState.ERROR, PageState.RATE_LIMITED}:
                    return snapshot.model_copy(update={
                        "state": PageState.STALE,
                        "message": (snapshot.message or "") + "当前展示上次成功数据。",
                    })
            pending = self._pending_snapshot
            if (include_unverified_preview and pending and self._prefs.enabled and not self._stopped
                    and self._valid_history(pending.summary)
                    and self._identity_key is None and snapshot.availability in {"detecting", "probe_failed"}):
                # Only overlay historical quota. All activity and retry times belong to this run.
                success = pending.summary.last_success_at
                return snapshot.model_copy(update={
                    "unverified_preview": True, "account_label": None, "state": PageState.STALE,
                    "groups": pending.groups,
                    "summary": snapshot.summary.model_copy(update={
                        "updated_at": success, "last_success_at": success, "source_type": "cli",
                    }),
                })
            return snapshot

    def preferences(self) -> dict:
        with self._condition:
            return {"antigravity": self._prefs.model_dump()}

    def update_preferences(self, enabled: Optional[bool] = None,
                           refresh_mode: Optional[RefreshMode] = None) -> ProviderSnapshot:
        with self._preferences_lock:
            prefs = self._prefs_store.update(enabled, refresh_mode)
            with self._condition:
                old, self._prefs = self._prefs, prefs
                if old != prefs:
                    self._pending_snapshot = None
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
            self._retry_remaining(now)
            due = self._current.summary.next_sync_at
            if (not self._can_start() or self._paused or not due or self._prefs.refresh_mode == "manual"
                    or self.last_viewer_activity_at is None
                    or (now - self.last_viewer_activity_at).total_seconds() > self.VIEWER_TTL_SECONDS):
                return None
            return max(0.0, (due - now).total_seconds())

    def web_event(self, event: str) -> None:
        if event == "wake":
            with self._condition:
                self._condition.notify_all()

    def _run(self) -> None:
        with self._condition:
            while not self._stopped:
                delay = self._seconds_until_next_sync()
                if delay == 0:
                    if self._network_available() is not False:
                        self._launch(probe=self._needs_probe)
                        continue
                    delay = self.COOLDOWN_SECONDS
                self._condition.wait(timeout=None if delay is None else min(delay, 30.0))

    def _valid_history(self, summary: DashboardSummary) -> bool:
        success = summary.last_success_at
        return success is not None and success <= self._now()

    def _cooling_down(self, now: datetime) -> bool:
        attempt = self._current.summary.last_attempt_at
        return bool(attempt and 0 <= (now - attempt).total_seconds() < self.COOLDOWN_SECONDS)

    def maybe_trigger_swr(self) -> bool:
        with self._condition:
            seconds = REFRESH_SECONDS.get(self._prefs.refresh_mode)
            if not seconds or self._paused:
                return False
            success = self._current.summary.last_success_at
            if success and 0 <= (self._now() - success).total_seconds() < min(self.SWR_AGE_SECONDS, seconds):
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
            retry_remaining = self._retry_remaining(now)
            if retry_remaining and retry_remaining > 0:
                return refresh_request("backoff", delay=retry_remaining)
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
            self._pending_snapshot = None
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
            self._launch(probe=True, respect_backoff=bool(self._restricted_identity is not None or self._restrictions))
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
            if self._current.availability == "probe_failed":
                self._current = self._current.model_copy(update={"availability": "detecting", "message": None})
        attempt = self._now()
        if not respect_backoff:
            self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
        threading.Thread(
            target=self._collect, args=(self._generation, probe, respect_backoff, attempt, job),
            name="token-bi-agy-fetch", daemon=True,
        ).start()
        return job

    @contextmanager
    def _snapshot_guard(self, generation: int, key: Optional[str] = None):
        with self._condition:
            if (generation != self._generation or self._identity_key != key
                    or not self._prefs.enabled or self._stopped):
                raise _SnapshotMutationCancelled()
            yield

    def _withdraw_identity(self, version: Optional[str]) -> None:
        if self._identity_key and self._current.groups:
            self._pending_snapshot = CachedQuota(
                self._identity_key, self._current.summary, self._current.groups,
            )
        attempt = self._current.summary.last_attempt_at
        self._needs_probe = True
        self._identity_key = None
        self._current = self._empty(cli_version=version)
        self._set_schedule(last_attempt_at=attempt, next_sync_at=self._retry_at)

    def _protected(self, now: datetime) -> bool:
        retry_remaining = self._retry_remaining(now)
        return self._paused or bool(retry_remaining and retry_remaining > 0) or self._cooling_down(now)

    def _ensure_scheduled_after_cooldown(self, now: datetime) -> None:
        if self._paused or self._prefs.refresh_mode == "manual" or self._current.summary.next_sync_at is not None:
            return
        attempt_at = self._current.summary.last_attempt_at
        cooldown_end = (
            attempt_at + timedelta(seconds=self.COOLDOWN_SECONDS)
            if attempt_at is not None and 0 <= (now - attempt_at).total_seconds() < self.COOLDOWN_SECONDS
            else now
        )
        if self._current.groups and self._valid_history(self._current.summary):
            self._schedule_regular()
            due = self._current.summary.next_sync_at
            if due is not None and due < cooldown_end:
                self._set_schedule(next_sync_at=cooldown_end)
        else:
            self._set_schedule(next_sync_at=cooldown_end)

    def _collect(
        self, generation: int, probe: bool, respect_backoff: bool, attempt: datetime, job: threading.Event,
    ) -> None:
        success = False
        discarded = False
        checking_identity = True
        prior_identity = None
        version = self._current.cli_version
        try:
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
            with self._condition:
                if generation != self._generation:
                    return
                now = self._now()
                retry_remaining = self._retry_remaining(now)
                if retry_remaining and retry_remaining > 0:
                    return
                if respect_backoff and not changed:
                    if self._protected(now):
                        self._ensure_scheduled_after_cooldown(now)
                        return
                    self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
                elif (not respect_backoff and not changed and self._retry_at is None
                        and self._cooling_down(now) and self._current.summary.last_attempt_at != attempt):
                    self._ensure_scheduled_after_cooldown(now)
                    return
                prior_identity = self._identity_key
            checking_identity = False
            if self._network_available() is False:
                raise ConnectorNetworkError("offline")
            fetch_error: Optional[Exception] = None
            groups = []
            try:
                groups = self._connector.fetch_usage()
            except AgyUnavailableError:
                raise
            except Exception as exc:
                fetch_error = exc

            # The CLI account can change while usage is running. Both data and
            # fetch errors belong only to the identity that started the read.
            with self._condition:
                if generation != self._generation:
                    return
                if isinstance(fetch_error, SessionExpiredError):
                    self._withdraw_identity(version)
            checking_identity = True
            login = self._connector.check_login_status()
            switched = login.identity_key != prior_identity
            bound, _ = self._bind(generation, login, version, None if switched else attempt)
            discarded = bound and switched
            if not bound or discarded:
                if discarded:
                    with self._condition:
                        if (generation == self._generation and not self._paused
                                and self._current.summary.next_sync_at is None):
                            self._set_schedule(next_sync_at=self._retry_at or self._now())
                return
            checking_identity = False
            if fetch_error is not None:
                raise fetch_error
            if not any(metric.remaining_pct is not None for group in groups for metric in group.metrics):
                raise AnalyticsPageChangedError("Antigravity 未返回有效额度数值。")
            with self._condition:
                if generation != self._generation or not self._identity_key:
                    return
                completed = self._now()
                self._restrictions.pop(self._identity_key, None)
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
                self._store.save(ready, key, lambda: self._snapshot_guard(generation, key))
            except OSError:
                logger.warning("antigravity_snapshot_persist_failed")
        except _SnapshotMutationCancelled:
            return
        except Exception as exc:
            with self._condition:
                if generation == self._generation:
                    # A status-only probe started during backoff cannot spend a retry,
                    # even if the CLI finishes after the deadline.
                    protected = respect_backoff and prior_identity is None and self._protected(attempt)
                    if checking_identity:
                        prior_identity = self._identity_key or prior_identity
                        self._withdraw_identity(version)
                        if not protected:
                            self._set_schedule(last_attempt_at=attempt)
                    self._record_failure(exc, prior_identity, protected)
        finally:
            with self._condition:
                if generation == self._generation:
                    if discarded:
                        # A missing ID ends tracking without reporting success for a discarded read.
                        self._attempt_id = self._attempt_status = None
                    else:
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
        attempt: Optional[datetime], preserve_schedule: bool = False,
    ) -> tuple[bool, bool]:
        with self._condition:
            if generation != self._generation:
                return False, False
            if login.availability in {"not_installed", "unsupported_version"}:
                raise AgyUnavailableError(login.availability, version)
            signed_out = login.availability in {"not_logged_in", "api_key"}
            if not signed_out and (login.availability != "available" or not login.identity_key):
                raise AnalyticsPageChangedError("无法确认 Antigravity 登录状态。")
            changed = self._identity_key != login.identity_key
            pending = self._pending_snapshot
            matches = pending is not None and pending.identity_key == login.identity_key
            if signed_out:
                self._pending_snapshot = None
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
            elif changed and not matches:
                # Drop the previous binding before any disk read, even for identical masks.
                self._pending_snapshot = None
                self._identity_key = None
                self._current = self._empty()

        if signed_out:
            try:
                self._store.clear(lambda: self._snapshot_guard(generation))
            except OSError:
                logger.warning("antigravity_snapshot_clear_failed")
            return False, changed
        restored = None
        if changed and not matches:
            restored = self._store.load(
                login.identity_key, now=self._now(), guard=lambda: self._snapshot_guard(generation),
            )
        with self._condition:
            if generation != self._generation:
                return False, False
            self._pending_snapshot = None
            restored_restriction = False
            now = self._now()
            if changed:
                if matches and pending and self._valid_history(pending.summary):
                    summary = pending.summary.model_copy(update={"last_attempt_at": None, "next_sync_at": None})
                    self._current = self._empty(state=PageState.STALE, summary=summary, groups=pending.groups)
                elif restored and self._valid_history(restored.summary):
                    self._current = restored
                else:
                    self._current = self._empty()
                self._identity_key = login.identity_key
                # Login, toggling, or switching to another account and back cannot wipe a known account's risk limits.
                if self._restore_restriction(login.identity_key, now):
                    self._set_schedule(last_attempt_at=self._restricted_attempt, next_sync_at=self._retry_at)
                    changed = False
                    restored_restriction = True
                else:
                    self._reset_failures()
            self._needs_probe = False
            self._current = self._current.model_copy(update={
                "availability": "available", "cli_version": version,
                "account_label": login.masked_email, "refresh_mode": self._prefs.refresh_mode,
            })
            keep_restored = restored_restriction and (
                bool(self._retry_remaining(now))
                or (preserve_schedule and self._protected(now))
                or (not preserve_schedule and self._retry_at is None and self._cooling_down(now))
            )
            if attempt is not None and not keep_restored and (not preserve_schedule or changed):
                self._set_schedule(last_attempt_at=attempt, next_sync_at=None)
            return True, changed

    def _record_failure(self, exc: Exception, prior_identity: Optional[str], protected: bool) -> None:
        if isinstance(exc, AgyUnavailableError):
            self._pending_snapshot = None
            self._identity_key = None
            msg = (
                "Antigravity CLI 版本过低，请升级至 1.5.22 或更高版本。"
                if exc.availability == "unsupported_version"
                else None
            )
            self._current = self._empty(exc.availability, cli_version=exc.version, message=msg)
            return
        if prior_identity:
            self._restricted_identity = prior_identity
        if self._restricted_identity and (not protected or self._restricted_attempt is None):
            self._restricted_attempt = self._current.summary.last_attempt_at
        limited = isinstance(exc, ConnectorRateLimitedError)
        now = self._now()
        if not protected:
            if isinstance(exc, (ConnectorNetworkError, ConnectorTimeoutError)) and not self._retry_at and not self._paused:
                delay = self.FIRST_RETRY_SECONDS
            elif self._backoff_level < len(self.BACKOFF_SECONDS):
                delay = self.BACKOFF_SECONDS[self._backoff_level]
                self._backoff_level += 1
            else:
                delay = None
                self._paused = True
            self._retry_delay = float(delay) if delay else None
            self._retry_at = now + timedelta(seconds=delay) if delay else None
        self._sync_restriction()
        state = PageState.RATE_LIMITED if limited else PageState.ERROR
        message = "Antigravity 请求受限。" if limited else "Antigravity 暂时无法同步。"
        if self._paused:
            message += "已暂停自动同步，请手动重试。"
        availability = self._current.availability
        if availability in {"logging_in", "detecting"}:
            availability = "probe_failed"
            self._needs_probe = True
        self._current = self._current.model_copy(update={
            "availability": availability, "state": state, "message": message,
        })
        self._set_schedule(next_sync_at=self._retry_at)
        if protected:
            self._ensure_scheduled_after_cooldown(now)
