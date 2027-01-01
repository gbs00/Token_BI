from __future__ import annotations

from typing import Optional

from app.config import Settings
from app.models.usage_snapshot import DashboardPayload, ProviderSnapshot, QuotaGroup
from app.services.account_service import AccountService
from app.services.antigravity_connector import AntigravityConnector
from app.services.antigravity_snapshot_store import AntigravitySnapshotStore
from app.services.antigravity_sync_coordinator import AntigravitySyncCoordinator
from app.services.provider_prefs import ProviderPrefsStore
from app.services.web_session_service import WebSessionService
from app.services.latest_dashboard_store import LatestDashboardStore
from app.services.session_service import SessionService
from app.services.usage_connectors import (
    CodexCliRpcConnector,
    CodexOAuthConnector,
    LocalCodexConnector,
    UsageConnectorManager,
    WebSessionConnector,
)
from app.services.usage_service import UsageService
from app.services.usage_sync_coordinator import UsageSyncCoordinator


class ServiceContainer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.account_service = AccountService(settings)
        self.session_service = SessionService(settings)
        self.web_session_service = WebSessionService(settings)
        self.web_session_service.access_enabled = lambda: self.account_service.access_state()[0]
        usage_connectors = [
            CodexOAuthConnector(
                auth_paths=settings.codex_auth_paths,
                usage_url=settings.codex_oauth_usage_url,
                timeout_seconds=settings.codex_cli_timeout_seconds,
            ),
            CodexCliRpcConnector(
                codex_bin=settings.codex_cli_bin,
                timeout_seconds=settings.codex_cli_timeout_seconds,
            ),
        ]
        if settings.local_snapshot_connector_enabled:
            usage_connectors.append(LocalCodexConnector(settings.runtime_local_connector_dir))
        usage_connectors.append(WebSessionConnector(self.web_session_service))
        self.usage_connector_manager = UsageConnectorManager(connectors=usage_connectors)
        self.usage_connector_manager.network_available = self.web_session_service.network_available
        self.usage_service = UsageService(
            account_service=self.account_service,
            session_service=self.session_service,
            connector_manager=self.usage_connector_manager,
        )
        self.latest_dashboard_store = LatestDashboardStore(
            settings.runtime_cache_dir / "latest_dashboard.json"
        )
        self.usage_sync_coordinator = UsageSyncCoordinator(
            usage_service=self.usage_service,
            snapshot_store=self.latest_dashboard_store,
        )
        self.web_session_service.on_event = self.usage_sync_coordinator.web_event
        self.provider_prefs = ProviderPrefsStore(settings.provider_prefs_file, settings.agy_enabled)
        self.antigravity_connector = AntigravityConnector(settings.agy_cli_bin, settings.agy_cli_timeout_seconds)
        self.antigravity_snapshot_store = AntigravitySnapshotStore(
            settings.runtime_cache_dir / "latest_antigravity.json"
        )
        self.antigravity_sync_coordinator = AntigravitySyncCoordinator(
            self.antigravity_connector, self.antigravity_snapshot_store, self.provider_prefs,
            network_available=self.web_session_service.network_available,
        )
        self.web_session_service.on_event = self._on_web_event

    def _on_web_event(self, event: str) -> None:
        self.usage_sync_coordinator.web_event(event)
        self.antigravity_sync_coordinator.web_event(event)

    def get_aggregated_dashboard(
        self, account_id: Optional[str] = None, viewer: Optional[str] = None, trigger_swr: bool = False,
        *, include_unverified_preview: bool = False,
    ) -> DashboardPayload:
        agy = self.antigravity_sync_coordinator
        if viewer in {"panel", "dashboard"}:
            agy.record_viewer_activity(viewer)
            self.usage_sync_coordinator.record_viewer_activity(viewer)
        if trigger_swr:
            self.usage_sync_coordinator.maybe_trigger_swr(account_id)
        payload, activity = self.usage_sync_coordinator.read_snapshot(account_id)
        enabled = activity["enabled"]
        codex = ProviderSnapshot(
            provider_id="codex", label="Codex", **activity,
            availability="available" if enabled else "disabled",
            state=payload.state, message=payload.message, summary=payload.summary,
            account_label=payload.account.masked_email if payload.account else None,
            reset_credits=payload.reset_credits,
            groups=[QuotaGroup(group_id="codex", label="Codex", metrics=[
                metric.model_copy(update={"group_id": "codex", "key": f"codex:codex:{metric.metric_type}"})
                for metric in payload.metrics
            ])] if payload.metrics else [],
        )
        return payload.model_copy(update={"providers": {
            "codex": codex,
            "antigravity": agy.get_snapshot(
                trigger_swr=trigger_swr, include_unverified_preview=include_unverified_preview,
            ),
        }})

    def startup(self) -> None:
        # 网页组件仅在需要兜底时启动，不阻塞服务健康检查。
        self.usage_sync_coordinator.start()
        self.antigravity_sync_coordinator.start()

    def shutdown(self) -> None:
        self.antigravity_sync_coordinator.stop()
        self.antigravity_connector.shutdown()
        self.usage_sync_coordinator.stop()
        self.web_session_service.shutdown()
