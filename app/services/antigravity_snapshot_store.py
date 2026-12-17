from __future__ import annotations

import json
import os
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Optional

from app.models.usage_snapshot import DashboardSummary, PageState, ProviderSnapshot, QuotaGroup
from app.services.local_json_store import staged_private_json
from app.services.usage_connectors import mask_identity


class AntigravitySnapshotStore:
    """Restore only after login --status has confirmed the account."""

    VERSION = 1

    def __init__(self, snapshot_path: Path) -> None:
        self.snapshot_path = snapshot_path
        self._lock = threading.RLock()

    def load(self, identity_key: str) -> Optional[ProviderSnapshot]:
        with self._lock:
            try:
                raw = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("version") != self.VERSION:
                    return None
                if not identity_key or raw.get("account_identity_key") != identity_key:
                    self.clear()
                    return None
                summary = DashboardSummary.model_validate(raw["summary"])
                if not summary.last_success_at or summary.last_success_at.tzinfo is None:
                    return None
                groups = [QuotaGroup.model_validate(item) for item in raw["groups"]]
                if not any(group.metrics for group in groups) or not isinstance(raw["account_masked_email"], str):
                    return None
                return ProviderSnapshot(
                    provider_id="antigravity", label="Antigravity", state=PageState.STALE,
                    account_label=mask_identity(raw["account_masked_email"] or ""),
                    cli_version=raw["cli_version"], summary=summary, groups=groups,
                )
            except (ValueError, TypeError, KeyError, OSError):
                return None

    def save(self, snapshot: ProviderSnapshot, identity_key: str, guard=nullcontext) -> None:
        if not identity_key or snapshot.state != PageState.READY or not snapshot.groups:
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
            with guard(), self._lock:
                os.replace(temporary, self.snapshot_path)

    def clear(self) -> None:
        with self._lock:
            self.snapshot_path.unlink(missing_ok=True)
