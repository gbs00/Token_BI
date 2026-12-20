from __future__ import annotations

import json
import os
import re
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot, QuotaGroup
from app.services.local_json_store import staged_private_json
from app.services.usage_connectors import mask_identity


@dataclass(frozen=True)
class CachedQuota:
    """Internal cache data. The binding key must never enter a provider response."""

    identity_key: str = field(repr=False)
    summary: DashboardSummary
    groups: list[QuotaGroup]


def _valid_reset_at(value: object) -> bool:
    if value is None:
        return True
    # fromisoformat normalizes invalid offsets such as +00:60.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


class AntigravitySnapshotStore:
    """Read history privately until login --status confirms the account."""

    VERSION = 1

    def __init__(self, snapshot_path: Path) -> None:
        self.snapshot_path = snapshot_path
        self._lock = threading.RLock()

    def load_unverified(self, *, now: Optional[datetime] = None) -> Optional[CachedQuota]:
        entry = self._read(None, now)
        return entry[0] if entry else None

    def load(self, identity_key: str, *, now: Optional[datetime] = None, guard=nullcontext) -> Optional[ProviderSnapshot]:
        entry = self._read(identity_key or "", now, guard)
        if not entry:
            return None
        quota, raw = entry
        return ProviderSnapshot(
            provider_id="antigravity", label="Antigravity", state=PageState.STALE,
            account_label=mask_identity(raw["account_masked_email"]), cli_version=raw["cli_version"],
            summary=quota.summary, groups=quota.groups,
        )

    def _read(self, expected_key: Optional[str], now: Optional[datetime],
              guard=nullcontext) -> Optional[tuple[CachedQuota, dict]]:
        with self._lock:
            try:
                raw = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != self.VERSION:
                    return None
                key = raw.get("account_identity_key")
                if expected_key is not None and (not expected_key or key != expected_key):
                    self.clear(guard)
                    return None
                if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
                    return None
                if (not isinstance(raw["account_masked_email"], str)
                        or not isinstance(raw["cli_version"], (str, type(None)))):
                    return None
                stamp = raw["summary"]["last_success_at"]
                if not isinstance(stamp, str):
                    return None
                success = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if (success.tzinfo is None or success < datetime(2000, 1, 1, tzinfo=timezone.utc)
                        or success > (now or datetime.now(timezone.utc))):
                    return None
                # Never import scheduling, attempt state or arbitrary source text from disk.
                summary = DashboardSummary(
                    updated_at=success, last_success_at=success,
                    source_type="cli", source_detail="agy_usage_json", connector_name="antigravity_cli",
                )
                groups = [QuotaGroup.model_validate(item) for item in raw["groups"]]
                # Check raw values too: model validation can coerce booleans and numeric strings.
                metrics = [metric for group in raw["groups"] for metric in group["metrics"]]
                if any(not _valid_reset_at(metric.get("reset_at")) for metric in metrics):
                    return None
                percentages = [metric["remaining_pct"] for metric in metrics if metric.get("remaining_pct") is not None]
                if not percentages or any(type(pct) is not int or not 0 <= pct <= 100 for pct in percentages):
                    return None
                return CachedQuota(key, summary, groups), raw
            except (ValueError, TypeError, KeyError, OSError, OverflowError, RecursionError):
                return None

    def save(self, snapshot: ProviderSnapshot, identity_key: str, guard=nullcontext) -> None:
        if not identity_key or snapshot.unverified_preview or snapshot.state != PageState.READY or not snapshot.groups:
            raise ValueError("Only successful Antigravity snapshots can be persisted.")
        stored = {
            "version": self.VERSION,
            "account_masked_email": mask_identity(snapshot.account_label or ""),
            "account_identity_key": identity_key,
            "cli_version": snapshot.cli_version,
            "summary": snapshot.summary.model_dump(mode="json"),
            "groups": [group.model_dump(mode="json") for group in snapshot.groups],
        }
        with staged_private_json(self.snapshot_path, stored) as temporary:
            with self._lock, guard():
                os.replace(temporary, self.snapshot_path)

    def clear(self, guard=nullcontext) -> None:
        with self._lock, guard():
            self.snapshot_path.unlink(missing_ok=True)
