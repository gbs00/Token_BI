from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.models.account import AccountRecord


class PageState(str, Enum):
    EMPTY = "empty"
    READY = "ready"
    STALE = "stale"
    ERROR = "error"
    REAUTH_REQUIRED = "reauth_required"
    RATE_LIMITED = "rate_limited"
    SOURCE_CHANGED = "source_changed"


class MetricCard(BaseModel):
    metric_type: str
    label: str
    key: Optional[str] = None
    group_id: Optional[str] = None
    remaining_pct: Optional[int] = None
    reset_at: Optional[datetime] = None
    window_seconds: Optional[int] = None
    window_minutes: Optional[int] = None
    source_type: str = "unknown"
    source_detail: str = "unknown"


class DetailLink(BaseModel):
    label: str
    url: str
    requires_same_account_login: bool = True


class ResetCredits(BaseModel):
    available_count: int = Field(ge=0)
    # None means details were not returned; individual None values mean unknown expiry.
    expires_at: Optional[list[Optional[datetime]]] = None
    details_stale: bool = False
    details_updated_at: Optional[datetime] = None


class DashboardSummary(BaseModel):
    updated_at: Optional[datetime] = None
    last_attempt_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    next_sync_at: Optional[datetime] = None
    source_type: str = "scraped"
    source_detail: str = "unknown"
    connector_name: Optional[str] = None
    is_estimated: bool = False


class QuotaGroup(BaseModel):
    group_id: str
    label: str
    metrics: list[MetricCard]


class ProviderSnapshot(BaseModel):
    provider_id: str
    label: str
    state: PageState = PageState.EMPTY
    availability: str = "available"
    enabled: bool = True
    unverified_preview: bool = False
    syncing: bool = False
    attempt_id: Optional[str] = None
    attempt_status: Optional[Literal["running", "success", "failed"]] = None
    message: Optional[str] = None
    account_label: Optional[str] = None
    cli_version: Optional[str] = None
    refresh_mode: Optional[str] = None
    summary: DashboardSummary = Field(default_factory=DashboardSummary)
    groups: list[QuotaGroup] = Field(default_factory=list)
    reset_credits: Optional[ResetCredits] = None


class DashboardPayload(BaseModel):
    account: Optional[AccountRecord] = None
    state: PageState = PageState.EMPTY
    message: Optional[str] = None
    summary: DashboardSummary = Field(default_factory=DashboardSummary)
    metrics: list[MetricCard] = Field(default_factory=list)
    reset_credits: Optional[ResetCredits] = None
    detail_links: list[DetailLink] = Field(default_factory=list)
    providers: dict[str, ProviderSnapshot] = Field(default_factory=dict)
