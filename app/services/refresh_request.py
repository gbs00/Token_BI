from __future__ import annotations

from math import ceil
from typing import Literal, Optional

RequestStatus = Literal["started", "joined", "cooldown", "backoff", "disabled", "unavailable"]


def refresh_request(status: RequestStatus, attempt_id: Optional[str] = None, delay: float = 0) -> dict:
    return {"status": status, "attempt_id": attempt_id, "retry_after_seconds": max(0, ceil(delay))}
