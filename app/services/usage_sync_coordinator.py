from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.models.usage_snapshot import DashboardPayload, DashboardSummary, PageState
from app.models.account import AccountRecord, AccountStatus, same_account_identity
from app.services.refresh_request import refresh_request
from app.services.latest_dashboard_store import LatestDashboardStore
from app.services.source_errors import (
    AccountMismatchError,
    LiveSessionRequiredError,
    AnalyticsPageChangedError,
    SessionExpiredError,
)
from app.services.usage_connectors import (
    ConnectorChainError,
    ConnectorFailure,
    ConnectorFailureCategory,
    ConnectorIdentityCheck,
    ConnectorNetworkError,
    ConnectorNotApplicableError,
    ConnectorRateLimitedError,
    ConnectorTimeoutError,
)
from app.services.usage_service import AccountIdentityChangedError, UsageService


logger = logging.getLogger(__name__)

_SOURCE_CHANGED = {ConnectorFailureCategory.SOURCE_CHANGED, ConnectorFailureCategory.ACCOUNT_MISMATCH}
_REAUTH_REQUIRED = {
    ConnectorFailureCategory.AUTH_REQUIRED,
    ConnectorFailureCategory.WEB_SESSION_INACTIVE,
    ConnectorFailureCategory.NOT_APPLICABLE,
}


class SyncCancelledError(Exception):
    pass


@dataclass
class _Attempt:
    generation: int
    revision: int
    account: Optional[AccountRecord]
    started_at: datetime
    deadline: float
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "running"
    done: threading.Event = field(default_factory=threading.Event)
    drained: threading.Event = field(default_factory=threading.Event)
    timer: Optional[threading.Timer] = None

    @property
    def account_id(self) -> Optional[str]:
        return self.account.account_id if self.account else None


class UsageSyncCoordinator:
    VIEWER_TTL_SECONDS = 120
    ACTIVE_INTERVAL_SECONDS = 60
    SWR_SECONDS = 30
    HEAVY_SWR_SECONDS = 120
    SWR_COOLDOWN_SECONDS = 20
    MANUAL_COOLDOWN_SECONDS = 5
    SUCCESS_INTERVAL_SECONDS = 180.0
    NETWORK_FIRST_RETRY_SECONDS = 15.0
    FAILURE_RETRY_SECONDS = 60.0
    IMMEDIATE_RETRY_SECONDS = 2.0
    RATE_LIMIT_MIN_RETRY_SECONDS = 20.0
    SYNC_TIMEOUT_SECONDS = 45.0
    RESET_DETAILS_MAX_AGE_SECONDS = 900.0

    def __init__(
        self,
        usage_service: UsageService,
        snapshot_store: LatestDashboardStore,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._usage_service = usage_service
        self._snapshot_store = snapshot_store
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._state_lock = threading.RLock()
        self._access_lock = threading.Lock()
        self._changing_access = False
        self._stop_event = threading.Event()
        self._schedule_changed = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._job: Optional[_Attempt] = None
        self._attempt: Optional[_Attempt] = None
        self._retry_at: Optional[datetime] = None
        self.last_viewer_activity_at: Optional[datetime] = None
        self._scheduled_interval = self.SUCCESS_INTERVAL_SECONDS
        self._generation = 0
        self._fetch_done = threading.Event()
        self._fetch_done.set()
        self._consecutive_failures = 0

        # A restored snapshot still needs confirmation of the current upstream session.
        self._confirmed_account: Optional[AccountRecord] = None
        account = self._usage_service.current_account()
        restored = self._snapshot_store.load(account)
        if restored is not None:
            now_value = self._now()
            self._current = restored.model_copy(
                update={
                    "state": PageState.STALE,
                    "message": "正在确认当前 Codex 账号。",
                    "summary": restored.summary.model_copy(update={"next_sync_at": now_value}),
                }
            )
        else:
            self._current = self._with_schedule(
                self._usage_service.empty_dashboard(),
                last_attempt_at=None,
                last_success_at=None,
                next_sync_at=self._now() if self._usage_service.access_state()[0] else None,
            )

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="token-bi-usage-sync",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._state_lock:
            self._stop_event.set()
            self._invalidate()
        self._schedule_changed.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    @property
    def syncing(self) -> bool:
        with self._state_lock:
            return self._job is not None

    def _interval(self, now: datetime) -> float:
        if (self.last_viewer_activity_at is not None
                and (now - self.last_viewer_activity_at).total_seconds() < self.VIEWER_TTL_SECONDS):
            return self.ACTIVE_INTERVAL_SECONDS
        return self.SUCCESS_INTERVAL_SECONDS

    def _recalculate(self, now: datetime) -> None:
        summary = self._current.summary
        interval = self._interval(now)
        if self._scheduled_interval == interval:
            return
        self._scheduled_interval = interval
        if (self._retry_at is None and self._current.state == PageState.READY
                and summary.last_success_at and summary.next_sync_at and summary.next_sync_at > now):
            self._set_due(summary.last_success_at + timedelta(seconds=interval))

    def _set_due(self, due: datetime) -> None:
        summary = self._current.summary.model_copy(update={"next_sync_at": due})
        self._current = self._current.model_copy(update={"summary": summary})
        self._schedule_changed.set()

    def record_viewer_activity(self, viewer: str) -> None:
        if viewer in {"dashboard", "panel"}:
            with self._state_lock:
                now = self._now()
                self.last_viewer_activity_at = now
                self._recalculate(now)

    def _dashboard_from_state(
        self,
        *,
        enabled: bool,
        recovery_required: bool,
        account: Optional[AccountRecord],
    ) -> DashboardPayload:
        if not enabled:
            return self._usage_service.empty_dashboard_for_state(
                enabled=False, recovery_required=recovery_required, account=None,
            )
        now = self._now()
        self._recalculate(now)
        current = self._current
        if account is None:
            if current.account is None:
                return current
            return self._usage_service.empty_dashboard_for_state(
                enabled=True, recovery_required=recovery_required, account=None,
            )
        if not same_account_identity(current.account, account):
            if current.account and current.account.account_id != account.account_id:
                # A viewer selecting another account cannot evict the active job/cache.
                return self._usage_service.empty_dashboard_for_state(
                    enabled=True, recovery_required=recovery_required, account=account,
                )
            self._confirmed_account = None
            restored = self._snapshot_store.load(account)
            current = restored or self._usage_service.empty_dashboard_for_state(
                enabled=True, recovery_required=recovery_required, account=account,
            )
            current = current.model_copy(update={"account": account})
            if restored:
                current = current.model_copy(update={"state": PageState.STALE})
            self._current = current
            self._set_due(self._retry_at or now)
            current = self._current
        if account.status != AccountStatus.ACTIVE:
            self._confirmed_account = None
        if (current.state == PageState.READY and current.summary.last_success_at
                and (now - current.summary.last_success_at).total_seconds()
                > self.SUCCESS_INTERVAL_SECONDS + self.SYNC_TIMEOUT_SECONDS):
            current = current.model_copy(update={
                "state": PageState.STALE,
                "message": "最新额度尚未同步，当前展示上次成功数据。",
            })
        return current.model_copy(update={"account": account})

    def _public_confirmation(self) -> Optional[AccountRecord]:
        # Cooldown can skip the entire worker. Check the local binding without
        # making an upstream request or holding the state lock during file I/O.
        for _ in range(2):
            with self._state_lock:
                confirmed = self._confirmed_account
                if not confirmed or not confirmed.identity_key or self._current.summary.connector_name != "codex_oauth":
                    return confirmed
            valid = self._usage_service.matches_local_oauth(confirmed.identity_key)
            with self._state_lock:
                if self._confirmed_account is not confirmed:
                    continue  # A concurrent commit installed a different confirmation.
                if not valid:
                    self._confirmed_account = None
                return self._confirmed_account
        return None

    def read_snapshot(self, account_id: Optional[str] = None) -> tuple[DashboardPayload, dict]:
        confirmed = self._public_confirmation()
        # The cached values and their running/terminal flags belong to a single consistent instant.
        with self._state_lock:
            enabled, revision, recovery_required, account = self._usage_service.read_consistent_state(account_id)
            payload = self._dashboard_from_state(
                enabled=enabled, recovery_required=recovery_required, account=account,
            )
            # Keep private recovery data in _current. Never copy it into either public
            # metrics or provider groups until this process has confirmed the identity.
            if (confirmed is None or confirmed is not self._confirmed_account
                    or not same_account_identity(confirmed, payload.account)):
                payload = payload.model_copy(update={
                    "metrics": [], "reset_credits": None,
                    "summary": payload.summary.model_copy(update={
                        "updated_at": None, "last_success_at": None, "last_attempt_at": None,
                    }),
                    "message": ("正在确认当前 Codex 账号。" if payload.state in {PageState.READY, PageState.STALE}
                                else payload.message),
                })
            attempt = self._attempt
            matches = bool(enabled and attempt and attempt.revision == revision
                           and same_account_identity(attempt.account, payload.account))
            return payload, {
                "enabled": enabled,
                "syncing": matches and self._job is not None,
                "attempt_id": attempt.id if matches else None,
                "attempt_status": attempt.status if matches else None,
            }

    def get_dashboard(self, account_id: Optional[str] = None) -> DashboardPayload:
        with self._state_lock:
            enabled, _revision, recovery_required, account = self._usage_service.read_consistent_state(account_id)
            return self._dashboard_from_state(
                enabled=enabled, recovery_required=recovery_required, account=account,
            )

    def trigger_refresh(self, account_id: Optional[str] = None) -> dict:
        with self._state_lock:
            return self._request("manual", account_id)

    def maybe_trigger_swr(self, account_id: Optional[str] = None) -> bool:
        with self._state_lock:
            return self._request("swr", account_id)["status"] == "started"

    def _request(self, mode: str, account_id: Optional[str] = None) -> dict:
        enabled, revision = self._usage_service.access_state()
        if not enabled:
            return refresh_request("disabled")
        if self._stop_event.is_set() or self._changing_access:
            return refresh_request("unavailable")
        account = self._usage_service.current_account(account_id)
        if self._job:
            if self._job.revision == revision and same_account_identity(account, self._job.account):
                return refresh_request("joined", self._job.id)
            return refresh_request("unavailable")

        now = self._now()
        self._recalculate(now)
        summary = self._current.summary
        if self._retry_at and self._retry_at > now:
            return refresh_request("backoff", delay=(self._retry_at - now).total_seconds())
        if mode == "timer" and (not summary.next_sync_at or now < summary.next_sync_at):
            return refresh_request("cooldown")
        if mode == "swr" and same_account_identity(account, self._current.account):
            heavy = {"web_session", "dom_fallback"}
            age = (self.HEAVY_SWR_SECONDS if summary.source_type in heavy or summary.source_detail in heavy
                   else self.SWR_SECONDS)
            if summary.last_success_at and (now - summary.last_success_at).total_seconds() < age:
                return refresh_request("cooldown")
        if mode in {"manual", "swr"} and self._attempt and self._attempt.revision == revision:
            cooldown = self.SWR_COOLDOWN_SECONDS if mode == "swr" else self.MANUAL_COOLDOWN_SECONDS
            remaining = cooldown - (now - self._attempt.started_at).total_seconds()
            if remaining > 0 and same_account_identity(account, self._attempt.account):
                return refresh_request("cooldown", delay=remaining)

        if not self._fetch_done.is_set():
            # A timed-out connector may still be unwinding. Do not pile up workers.
            return refresh_request("unavailable")
        job = _Attempt(self._generation, revision, account, now, time.monotonic() + self.SYNC_TIMEOUT_SECONDS)
        self._job = self._attempt = job
        self._fetch_done = job.drained
        job.timer = threading.Timer(self.SYNC_TIMEOUT_SECONDS, self._expire, args=(job,))
        job.timer.daemon = True
        try:
            job.timer.start()
            threading.Thread(target=self._execute, args=(job,), name="token-bi-usage-job", daemon=True).start()
        except RuntimeError:
            job.timer.cancel()
            job.drained.set()
            self._job = None
            job.status = "failed"
            self._schedule_after_unhandled_error()
            return refresh_request("unavailable")
        return refresh_request("started", job.id)

    def refresh(self, account_id: Optional[str] = None) -> DashboardPayload:
        with self._state_lock:
            request = self._request("sync", account_id)
            job = self._job if request["status"] in {"started", "joined"} else None
        if job and not job.done.wait(self.SYNC_TIMEOUT_SECONDS + 0.5):
            current = self.get_dashboard(account_id)
            return current.model_copy(update={
                "state": PageState.STALE if current.metrics else PageState.ERROR,
                "message": "同步等待超时，Token BI 将自动重试。",
            })
        return self.get_dashboard(account_id)

    def _invalidate(self) -> None:
        self._generation += 1
        self._confirmed_account = None
        if self._job:
            self._job.timer.cancel()
            self._job.done.set()
        self._attempt = self._job = None
        self._fetch_done = threading.Event()
        self._fetch_done.set()
        self._retry_at = None
        self._consecutive_failures = 0
        self._schedule_changed.set()

    def clear(self, account_id: Optional[str] = None) -> None:
        with self._state_lock:
            self._invalidate()
            self._snapshot_store.clear(account_id)
            self._current = self._with_schedule(
                self._usage_service.empty_dashboard(),
                last_attempt_at=None,
                last_success_at=None,
                next_sync_at=self._now() if self._usage_service.access_state()[0] else None,
            )

    def disconnect(self) -> None:
        self._change_access(False)

    def resume(self) -> None:
        self._change_access(True)

    def _change_access(self, enabled: bool) -> None:
        with self._access_lock:
            # A manual reconnect can retry an already active account. Keep only
            # a live OAuth confirmation that survives the access transition.
            previous = self._public_confirmation() if enabled else None
            with self._state_lock:
                if (previous is not self._confirmed_account or self._current.summary.connector_name != "codex_oauth"
                        or not self._usage_service.access_state()[0]):
                    previous = None
                self._changing_access = True
                self._invalidate()
                generation = self._generation
            try:
                self._usage_service.set_access_enabled(enabled)
                with self._state_lock:
                    if not enabled:
                        self._snapshot_store.clear()
                        self._current = self._usage_service.empty_dashboard()
                        return
                    current = self.get_dashboard()
                    if (previous and previous.identity_key and generation == self._generation
                            and current.account and current.account.status == AccountStatus.ACTIVE
                            and same_account_identity(previous, current.account)):
                        self._confirmed_account = current.account
                    if current.metrics:
                        current = current.model_copy(update={
                            "state": PageState.STALE,
                            "message": "正在重新连接账号，当前展示上次成功数据。",
                        })
                    self._current = current
                    self._set_due(self._now())
            finally:
                with self._state_lock:
                    self._changing_access = False
                    self._schedule_changed.set()

    def web_event(self, event: str) -> None:
        with self._state_lock:
            if event == "session_ready" and self._usage_service.access_state()[0] and not self._retry_at:
                self._set_due(self._now())
            if event in {"session_ready", "wake"}:
                self._schedule_changed.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._schedule_changed.clear()
            try:
                with self._state_lock:
                    delay = self._seconds_until_next_sync()
                    if delay <= 0:
                        self._request("timer")
                        delay = 5.0
            except Exception:
                logger.error("usage_sync_unhandled_error")
                delay = self.FAILURE_RETRY_SECONDS
            self._schedule_changed.wait(timeout=min(delay, 30.0))

    def _seconds_until_next_sync(self) -> float:
        with self._state_lock:
            if self._job or not self._usage_service.access_state()[0]:
                return self.FAILURE_RETRY_SECONDS
            now = self._now()
            self._recalculate(now)
            due = self._retry_at or self._current.summary.next_sync_at
            return max(0.0, (due - now).total_seconds()) if due else self.FAILURE_RETRY_SECONDS

    def _expire(self, job: _Attempt) -> None:
        with self._state_lock:
            if self._job is not job:
                return
            try:
                if (self._usage_service.access_state() == (True, job.revision)
                        and same_account_identity(job.account, self._usage_service.current_account(job.account_id))):
                    failure = self._normalize_failure(ConnectorTimeoutError("额度采集超过总时间上限。"))
                    self._record_failure(failure, job.started_at, job.account_id)
            finally:
                self._finish(job, False)

    def _finish(self, job: _Attempt, success: bool) -> None:
        job.timer.cancel()
        if self._job is job:
            job.status = "success" if success else "failed"
            self._job = None
            self._schedule_changed.set()
        job.done.set()

    def _matches_attempt(self, job: _Attempt) -> bool:
        return (self._attempt is job and job.generation == self._generation
                and self._usage_service.access_state() == (True, job.revision)
                and same_account_identity(job.account, self._usage_service.current_account(job.account_id)))

    def _revoke_identity(self, job: _Attempt) -> None:
        # A timeout prevents writes, but a late mismatch for the same attempt
        # must still hide stale values until the next verified result.
        with self._state_lock:
            if self._matches_attempt(job):
                self._confirmed_account = None

    @contextmanager
    def _guard(self, job: _Attempt):
        with self._state_lock:
            if self._job is not job or not self._matches_attempt(job):
                raise SyncCancelledError()
            if time.monotonic() >= job.deadline:
                self._expire(job)
                raise SyncCancelledError()
            yield

    def _execute(self, job: _Attempt) -> None:
        success = False
        try:
            success = self._perform_refresh(job)
        except SyncCancelledError:
            pass
        except Exception:
            logger.error("usage_sync_commit_failed")
            with self._state_lock:
                if self._job is job and self._usage_service.access_state() == (True, job.revision):
                    self._schedule_after_unhandled_error()
        finally:
            with self._state_lock:
                job.drained.set()
                self._finish(job, success)

    def _perform_refresh(self, job: _Attempt) -> bool:
        @contextmanager
        def account_guard():
            with self._guard(job):
                yield
                # Bootstrap may replace the temporary id with a new local account.
                job.account = self._usage_service.current_account(job.account_id)

        with self._guard(job):
            previously_oauth = self._current.summary.connector_name == "codex_oauth"
        changed, unconfirmed = self._usage_service.inspect_local_identity(
            job.account_id, previously_oauth=previously_oauth,
        )
        if unconfirmed or changed is not None:
            # A different source can still validate the binding. Hide the old values
            # before any network request, including an offline/timeout fallback.
            self._revoke_identity(job)
        if changed is not None:
            with self._guard(job):
                self._current = self._usage_service.empty_dashboard()
                self._snapshot_store.clear()
                pending = self._current.model_copy(update={"account": changed})
            pending = self._usage_service.commit_dashboard(pending, job.revision, guard=account_guard)
            with self._guard(job):
                self._current = pending

        with self._guard(job):
            # An empty dashboard may mean a missing or corrupt cache. Account
            # validation survives a failed snapshot write and a process restart.
            first_sync = (not unconfirmed and changed is None
                          and self._current.state == PageState.EMPTY and job.account is not None
                          and job.account.status == AccountStatus.PENDING and job.account.last_validated_at is None)
            check = ConnectorIdentityCheck(
                allow_local_snapshot=first_sync or (
                    self._confirmed_account is not None and same_account_identity(self._confirmed_account, job.account)
                ),
                on_invalid=lambda: self._revoke_identity(job),
                guard=lambda: self._guard(job),
            )
        attempt_at = job.started_at
        for attempt in range(2):
            try:
                with self._guard(job):
                    account_id = job.account_id
                if attempt:
                    changed, unconfirmed = self._usage_service.inspect_local_identity(
                        account_id, previously_oauth=previously_oauth,
                    )
                    if changed is not None or unconfirmed:
                        check.invalidate()
                with check.observe():
                    payload = self._usage_service.prepare_dashboard(account_id)
                break
            except SyncCancelledError:
                raise
            except Exception as exc:
                failure = self._normalize_failure(exc)
                # The primary error determines retry timing. A fallback may still
                # report a different account. Revoke before retrying or writing status.
                unverified = (isinstance(exc, ConnectorChainError)
                              and any(item.invalidates_identity for item in exc.failures))
                if unverified or failure.invalidates_identity or failure.category in _REAUTH_REQUIRED:
                    check.invalidate()
                if (attempt == 0 and failure.immediate_retry
                        and failure.category != ConnectorFailureCategory.RATE_LIMITED
                        and job.deadline - time.monotonic() > self.IMMEDIATE_RETRY_SECONDS
                        and self._wait_for_retry(self.IMMEDIATE_RETRY_SECONDS)):
                    attempt_at = self._now()
                    continue
                if failure.category == ConnectorFailureCategory.AUTH_REQUIRED and job.account:
                    self._usage_service.mark_account_expired(job.account_id, guard=account_guard)
                with self._guard(job):
                    if isinstance(exc, AccountIdentityChangedError):
                        self._snapshot_store.clear()
                        self._current = self._usage_service.empty_dashboard()
                    self._record_failure(failure, attempt_at, job.account_id)
                return False

        with self._guard(job):
            revision = job.revision
        payload = self._usage_service.commit_dashboard(payload, revision, guard=account_guard)
        with self._guard(job):
            if payload.state != PageState.READY:
                self._schedule_after_unhandled_error()
                return False
            completed_at = self._now()
            payload = self._retain_reset_details(payload, completed_at)
            self._scheduled_interval = self._interval(completed_at)
            ready = self._with_schedule(
                payload.model_copy(update={"state": PageState.READY, "message": None}),
                last_attempt_at=attempt_at,
                last_success_at=completed_at,
                next_sync_at=completed_at + timedelta(seconds=self._scheduled_interval),
            )
            self._current = ready
            self._confirmed_account = ready.account
            self._consecutive_failures = 0
            self._retry_at = None
        try:
            self._snapshot_store.save(ready, guard=lambda: self._guard(job))
        except OSError:
            logger.error("usage_snapshot_persist_failed")
        return True

    def _retain_reset_details(self, payload: DashboardPayload, now: datetime) -> DashboardPayload:
        resets = payload.reset_credits
        if resets is None:
            return payload
        if resets.available_count == 0 or any(value is not None for value in resets.expires_at or []):
            return payload.model_copy(update={"reset_credits": resets.model_copy(update={
                "details_stale": False, "details_updated_at": now,
            })})
        previous = self._current.reset_credits
        if (previous is None or payload.account is None or not payload.account.identity_key
                or not same_account_identity(self._current.account, payload.account)
                or previous.available_count != resets.available_count):
            return payload
        known = [value for value in previous.expires_at or [] if value is not None]
        observed_at = previous.details_updated_at or self._current.summary.last_success_at
        if (not known or observed_at is None or observed_at.tzinfo is None
                or not 0 <= (now - observed_at).total_seconds() <= self.RESET_DETAILS_MAX_AGE_SECONDS
                or any(value.tzinfo is None or value <= now for value in known)):
            return payload
        # 次数相同也不代表明细未变；仅短期保留并明确标旧，不延长明细原始采集时间。
        return payload.model_copy(update={"reset_credits": resets.model_copy(update={
            "expires_at": previous.expires_at, "details_stale": True, "details_updated_at": observed_at,
        })})

    def _record_failure(
        self,
        failure: ConnectorFailure,
        attempt_at: datetime,
        account_id: Optional[str],
    ) -> DashboardPayload:
        self._consecutive_failures += 1
        retry_seconds = self._retry_delay(failure, self._consecutive_failures)
        current = self._current

        next_sync_at = self._now() + timedelta(seconds=retry_seconds)
        account = self._usage_service.current_account(account_id)
        if not same_account_identity(current.account, account):
            current = self._usage_service.empty_dashboard()
            self._snapshot_store.clear()
        self._retry_at = next_sync_at
        page_state = self._page_state_for_failure(failure.category, has_stale=bool(current.metrics))
        message = self._public_message(failure.category)
        if current.metrics:
            failed = current.model_copy(
                update={
                    "account": account or current.account,
                    "state": page_state,
                    "message": message,
                }
            )
        else:
            failed = DashboardPayload(
                account=account,
                state=page_state,
                message=message,
                summary=DashboardSummary(
                    source_type="unknown",
                    source_detail=failure.category.value,
                    is_estimated=True,
                ),
                detail_links=current.detail_links,
            )
        failed = self._with_schedule(
            failed,
            last_attempt_at=attempt_at,
            last_success_at=current.summary.last_success_at,
            next_sync_at=next_sync_at,
        )
        self._current = failed
        self._schedule_changed.set()
        logger.warning(
            "usage_sync_failed category=%s connector=%s retry_seconds=%s",
            failure.category.value,
            failure.connector_name,
            int(retry_seconds),
        )
        return failed

    def _normalize_failure(self, exc: Exception) -> ConnectorFailure:
        if isinstance(exc, ConnectorChainError):
            return exc.primary_failure
        category = ConnectorFailureCategory.INTERNAL_ERROR
        if isinstance(exc, SessionExpiredError):
            category = ConnectorFailureCategory.AUTH_REQUIRED
        elif isinstance(exc, ConnectorRateLimitedError):
            category = ConnectorFailureCategory.RATE_LIMITED
        elif isinstance(exc, AccountMismatchError):
            category = ConnectorFailureCategory.ACCOUNT_MISMATCH
        elif isinstance(exc, AnalyticsPageChangedError):
            category = ConnectorFailureCategory.SOURCE_CHANGED
        elif isinstance(exc, ConnectorTimeoutError):
            category = ConnectorFailureCategory.TIMEOUT
        elif isinstance(exc, ConnectorNetworkError):
            category = ConnectorFailureCategory.NETWORK_ERROR
        elif isinstance(exc, LiveSessionRequiredError):
            category = ConnectorFailureCategory.WEB_SESSION_INACTIVE
        elif isinstance(exc, ConnectorNotApplicableError):
            category = ConnectorFailureCategory.NOT_APPLICABLE
        return ConnectorFailure(
            connector_name="usage_service",
            category=category,
            error_type=exc.__class__.__name__,
            message=str(exc),
            retry_after_seconds=getattr(exc, "retry_after_seconds", None),
            immediate_retry=bool(getattr(exc, "immediate_retry", False)),
        )

    def _retry_delay(self, failure: ConnectorFailure, consecutive_failures: int) -> float:
        if failure.category == ConnectorFailureCategory.RATE_LIMITED:
            return max(
                self.RATE_LIMIT_MIN_RETRY_SECONDS,
                failure.retry_after_seconds or 0.0,
            )
        if failure.category in {
            ConnectorFailureCategory.NETWORK_ERROR,
            ConnectorFailureCategory.TIMEOUT,
        } and consecutive_failures == 1:
            return self.NETWORK_FIRST_RETRY_SECONDS
        return self.FAILURE_RETRY_SECONDS

    def _wait_for_retry(self, delay_seconds: float) -> bool:
        return not self._stop_event.wait(timeout=delay_seconds)

    def _schedule_after_unhandled_error(self) -> None:
        with self._state_lock:
            self._retry_at = self._now() + timedelta(seconds=self.FAILURE_RETRY_SECONDS)
            self._current = self._with_schedule(
                self._current,
                last_attempt_at=self._now(),
                last_success_at=self._current.summary.last_success_at,
                next_sync_at=self._retry_at,
            )
            self._current = self._current.model_copy(update={
                "state": PageState.STALE if self._current.metrics else PageState.ERROR,
                "message": "同步暂时失败，Token BI 将自动重试。",
            })

    def _with_schedule(
        self,
        payload: DashboardPayload,
        last_attempt_at: Optional[datetime],
        last_success_at: Optional[datetime],
        next_sync_at: Optional[datetime],
    ) -> DashboardPayload:
        summary = payload.summary.model_copy(
            update={
                "last_attempt_at": last_attempt_at,
                "last_success_at": last_success_at,
                "next_sync_at": next_sync_at,
            }
        )
        return payload.model_copy(update={"summary": summary})

    def _page_state_for_failure(
        self,
        category: ConnectorFailureCategory,
        has_stale: bool,
    ) -> PageState:
        if category in _REAUTH_REQUIRED:
            return PageState.REAUTH_REQUIRED
        if category == ConnectorFailureCategory.RATE_LIMITED:
            return PageState.RATE_LIMITED
        if category in _SOURCE_CHANGED:
            return PageState.SOURCE_CHANGED
        return PageState.STALE if has_stale else PageState.ERROR

    def _public_message(self, category: ConnectorFailureCategory) -> str:
        if category == ConnectorFailureCategory.ACCOUNT_MISMATCH:
            return "数据源账号与当前绑定不一致或无法确认，请使用同一账号；未混用额度。"
        if category == ConnectorFailureCategory.AUTH_REQUIRED:
            return "未检测到可用的 Codex 登录态，请在 Codex App、CLI 或网页端完成登录。"
        if category == ConnectorFailureCategory.RATE_LIMITED:
            return "Codex 额度接口暂时限流，Token BI 将自动重试。"
        if category == ConnectorFailureCategory.SOURCE_CHANGED:
            return "账号或官方额度数据格式发生变化，等待当前账号的有效额度。"
        if category in {
            ConnectorFailureCategory.WEB_SESSION_INACTIVE,
            ConnectorFailureCategory.NOT_APPLICABLE,
        }:
            return "暂无可用的 Codex 登录态，请在 Mac 端登录后重试。"
        return "Codex 数据源暂时不可用，Token BI 将自动重试。"
