from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, StrictBool

from app.services.local_json_store import write_private_json


RefreshMode = Literal["manual", "5m", "10m", "15m"]
REFRESH_SECONDS = {"5m": 300, "10m": 600, "15m": 900}


class AntigravityPrefs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = True
    refresh_mode: RefreshMode = "10m"


class ProviderPrefsStore:
    def __init__(self, path: Path, default_enabled: bool = True) -> None:
        self.path = path
        self._default = AntigravityPrefs(enabled=default_enabled)
        self._lock = threading.RLock()

    def load(self) -> AntigravityPrefs:
        with self._lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))["antigravity"]
                return AntigravityPrefs.model_validate({**self._default.model_dump(), **raw})
            except (OSError, ValueError, KeyError, TypeError):
                return self._default

    def update(self, enabled: Optional[bool] = None,
               refresh_mode: Optional[RefreshMode] = None) -> AntigravityPrefs:
        with self._lock:
            current = self.load()
            prefs = AntigravityPrefs(
                enabled=current.enabled if enabled is None else enabled,
                refresh_mode=current.refresh_mode if refresh_mode is None else refresh_mode,
            )
            write_private_json(self.path, {"antigravity": prefs.model_dump()})
            return prefs
