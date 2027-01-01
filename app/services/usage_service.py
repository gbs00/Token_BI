from __future__ import annotations

from contextlib import nullcontext
from typing import Optional

from app.models.account import AccountRecord, AccountStatus, same_account_identity
from app.models.usage_snapshot import (
    DashboardPayload,
    DashboardSummary,
    DetailLink,
    MetricCard,
    PageState,
)
from app.services.account_service import AccountService
from app.services.source_errors import AnalyticsPageChangedError
from app.services.session_service import SessionService
from app.services.usage_connectors import (
    UsageConnectorManager,
    normalize_usage_payload,
)


DASHBOARD_METRIC_LABELS = {
    "session": "5h 额度",
    "weekly": "周额度",
}


class AccountIdentityChangedError(AnalyticsPageChangedError):
    """已确认账号变化，但新账号的额度尚不能用于展示。"""


class UsageService:
    def __init__(
        self,
        account_service: AccountService,
        session_service: SessionService,
        connector_manager: UsageConnectorManager,
    ) -> None:
        self._account_service = account_service
        self._session_service = session_service
        self._connector_manager = connector_manager

    def prepare_dashboard(self, account_id: Optional[str] = None) -> DashboardPayload:
        account = self._account_service.preferred_account(account_id)
        if account is None:
            account = self._bootstrap_account()

        connector_result = self._connector_manager.fetch_usage(account)

        identity = str(connector_result.payload.get("account_masked_email") or "").strip()
        if not identity and connector_result.connector_name in {"codex_oauth", "codex_cli_rpc", "wkwebview"}:
            identity = "Codex 账号"
        proposed = account.model_copy(update={
            "account_alias": identity if identity and identity != account.masked_email else account.account_alias,
            "masked_email": identity or account.masked_email,
            "identity_key": connector_result.payload.get("account_identity_key") or account.identity_key,
        })
        try:
            payload = self._build_ready_payload(
                account=proposed,
                raw_payload=connector_result.payload,
                connector_name=connector_result.connector_name,
                source_type=connector_result.source_type,
                source_detail=connector_result.source_detail,
            )
            if not payload.metrics:
                raise AnalyticsPageChangedError("官方返回的额度窗口暂不支持展示。")
        except (AnalyticsPageChangedError, ValueError, TypeError) as exc:
            if not same_account_identity(account, proposed):
                raise AccountIdentityChangedError("账号已变化，等待新账号的有效额度。") from exc
            raise
        return payload

    def commit_dashboard(self, payload: DashboardPayload, revision: int, *, guard=nullcontext) -> DashboardPayload:
        account = self._account_service.commit_synced_account(
            payload.account, revision, validated=payload.state == PageState.READY, guard=guard,
        )
        return payload.model_copy(update={"account": account}) if account else self.empty_dashboard()

    def matches_local_oauth(self, key: str) -> bool:
        identity = self._connector_manager.local_identity()
        return identity is not None and not identity.expired and identity.key == key

    def inspect_local_identity(
        self, account_id: Optional[str] = None, *, previously_oauth: bool = False,
    ) -> tuple[Optional[AccountRecord], bool]:
        """Return a pending first binding and whether prior values must be hidden."""
        identity = self._connector_manager.local_identity()
        if identity is None:
            # CLI and web-only accounts normally have no local OAuth credentials.
            return None, previously_oauth
        if not identity.key or not identity.masked_email:
            return None, True
        account = self._account_service.preferred_account(account_id) or self._bootstrap_account()
        # 已有绑定不随外部 App 换号；由 connector 校验并隔离其他账号。
        if account.identity_key:
            return None, identity.expired or account.identity_key != identity.key
        return account.model_copy(update={
            "masked_email": identity.masked_email, "account_alias": identity.masked_email, "identity_key": identity.key,
        }), identity.expired

    def read_consistent_state(
        self, account_id: Optional[str] = None,
    ) -> tuple[bool, int, bool, Optional[AccountRecord]]:
        return self._account_service.read_consistent_state(account_id)

    def empty_dashboard_for_state(
        self,
        *,
        enabled: bool,
        recovery_required: bool,
        account: Optional[AccountRecord],
        message: Optional[str] = None,
    ) -> DashboardPayload:
        if not enabled:
            return DashboardPayload(
                state=PageState.EMPTY,
                message=("账号配置无法读取，已隔离原文件。请在 Mac 端点击登录账号重新连接。"
                         if recovery_required else
                         "已断开账号接入，请在 Mac 控制台点击登录账号恢复。"),
                detail_links=self._detail_links(),
            )
        return DashboardPayload(
            account=account,
            state=PageState.EMPTY,
            message=message or "等待首次同步，Token BI 将自动读取本机 Codex 登录态。",
            detail_links=self._detail_links(),
        )

    def access_state(self) -> tuple[bool, int]:
        return self._account_service.access_state()

    def set_access_enabled(self, enabled: bool) -> None:
        self._account_service.set_access_enabled(enabled)

    def current_account(self, account_id: Optional[str] = None) -> Optional[AccountRecord]:
        return self._account_service.preferred_account(account_id) if self.access_state()[0] else None

    def mark_account_expired(self, account_id: str, *, guard=nullcontext) -> Optional[AccountRecord]:
        return self._account_service.update_account_status(
            account_id,
            AccountStatus.EXPIRED.value, guard=guard,
        )

    def empty_dashboard(self, message: Optional[str] = None) -> DashboardPayload:
        if not self.access_state()[0]:
            return DashboardPayload(
                state=PageState.EMPTY,
                message=("账号配置无法读取，已隔离原文件。请在 Mac 端点击登录账号重新连接。"
                         if self._account_service.recovery_required else
                         "已断开账号接入，请在 Mac 控制台点击登录账号恢复。"),
                detail_links=self._detail_links(),
            )
        return DashboardPayload(
            account=self._account_service.preferred_account(),
            state=PageState.EMPTY,
            message=message or "等待首次同步，Token BI 将自动读取本机 Codex 登录态。",
            detail_links=self._detail_links(),
        )

    def _bootstrap_account(self) -> AccountRecord:
        return AccountRecord(
            account_id="acc_local_codex",
            account_alias="Codex local account",
            masked_email="Codex local account",
            status=AccountStatus.ACTIVE,
            session_storage_path=str(self._session_service.context_dir("acc_local_codex")),
        )

    def _build_ready_payload(
        self,
        account: AccountRecord,
        raw_payload: dict,
        connector_name: str,
        source_type: str,
        source_detail: str,
    ) -> DashboardPayload:
        normalized_payload = raw_payload
        if "windows" not in raw_payload:
            normalized_payload = normalize_usage_payload(
                raw_payload,
                source_type=source_type,
                source_detail=source_detail,
            )

        metrics: list[MetricCard] = []
        used_metric_types: set[str] = set()
        for window in normalized_payload.get("windows", []):
            if not isinstance(window, dict):
                continue
            metric_type = self._dashboard_metric_type(window)
            if metric_type is None or metric_type in used_metric_types:
                continue
            used_metric_types.add(metric_type)
            metrics.append(
                MetricCard(
                    metric_type=metric_type,
                    label=DASHBOARD_METRIC_LABELS[metric_type],
                    remaining_pct=window.get("remaining_pct"),
                    reset_at=window.get("reset_at"),
                    window_seconds=window.get("window_seconds"),
                    window_minutes=window.get("window_minutes"),
                    source_type=str(window.get("source_type") or source_type),
                    source_detail=str(window.get("source_detail") or source_detail),
                )
            )
        return DashboardPayload(
            account=account,
            state=PageState.READY,
            summary=DashboardSummary(
                updated_at=normalized_payload.get("updated_at"),
                source_type=source_type,
                source_detail=source_detail,
                connector_name=connector_name,
                is_estimated=bool(normalized_payload.get("is_estimated", False)),
            ),
            metrics=metrics,
            reset_credits=normalized_payload.get("reset_credits"),
            detail_links=self._detail_links(),
        )

    def _dashboard_metric_type(self, window: dict) -> Optional[str]:
        metric_type = str(window.get("metric_type") or "").strip().lower()
        if metric_type in DASHBOARD_METRIC_LABELS:
            return metric_type

        display_name = str(window.get("display_name") or "").strip().lower()
        window_minutes = window.get("window_minutes")
        window_seconds = window.get("window_seconds")
        minutes = self._window_minutes(window_minutes=window_minutes, window_seconds=window_seconds)

        if minutes == 300 or "5h" in display_name or "5 h" in display_name or "5-hour" in display_name:
            return "session"
        if minutes == 10080 or "weekly" in display_name or "week" in display_name or "7d" in display_name:
            return "weekly"
        return None

    def _window_minutes(self, window_minutes: object, window_seconds: object) -> Optional[int]:
        if window_minutes is not None:
            try:
                return int(window_minutes)
            except (TypeError, ValueError):
                return None
        if window_seconds is not None:
            try:
                return max(1, int(window_seconds) // 60)
            except (TypeError, ValueError):
                return None
        return None

    def _detail_links(self) -> list[DetailLink]:
        return [
            DetailLink(
                label="Open Usage",
                url="https://chatgpt.com/codex/cloud/settings/analytics#usage",
                requires_same_account_login=True,
            )
        ]
