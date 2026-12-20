from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Callable, NoReturn, Optional

from app.models.account import identity_key
from app.models.usage_snapshot import MetricCard, QuotaGroup
from app.services.source_errors import AnalyticsPageChangedError, SessionExpiredError
from app.services.usage_connectors import (
    ConnectorNetworkError,
    ConnectorRateLimitedError,
    ConnectorTimeoutError,
    mask_identity,
)


MIN_VERSION = (1, 5, 22)
GROUP_NAMES = {
    "gemini models": ("gemini", "Gemini"),
    "claude and gpt models": ("claude_gpt", "Claude/GPT"),
}
_SOURCE = {"source_type": "cli", "source_detail": "agy_usage_json"}
_SIGNED_OUT = re.compile(
    r"(?:error:\s*)?(?:you are (?:currently )?)?not (?:signed|logged) in\.?"
    r"""(?:\s+(?:please )?run [`'"]?agy login[`'"]?(?: to (?:sign in|log in|authenticate))?\.?)?""", re.I,
)
_API_KEY = re.compile(
    r"(?:(?:using|signed in with) (?:an? )?(?:gemini )?api[ _-]?key(?: mode)?|"
    r"signed in as \S+ \((?:gemini )?api[ _-]?key\))\.?", re.I,
)


class AgyUnavailableError(RuntimeError):
    def __init__(self, availability: str, version: Optional[str] = None) -> None:
        super().__init__(availability)
        self.availability = availability
        self.version = version


@dataclass(frozen=True)
class LoginStatus:
    availability: str
    masked_email: Optional[str] = None
    identity_key: Optional[str] = None


def resolve_agy_binary(configured: str = "agy") -> Optional[str]:
    if configured == "agy":
        found = shutil.which("agy")
        if found:
            return os.path.abspath(found)
        candidates = [Path.home() / ".local/bin/agy", Path("/opt/homebrew/bin/agy"), Path("/usr/local/bin/agy")]
    else:
        candidates = [Path(configured).expanduser()]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.absolute())
    return None


def _clean_env() -> dict[str, str]:
    allowed = {"HOME", "USER", "LANG", "TMPDIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed or key.startswith("LC_")}
    local_bin = str(Path.home() / ".local/bin")
    env["PATH"] = f"{local_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    return env


def _raise_failure(output: str) -> NoReturn:
    # Never attach subprocess output, auth details or a file path to an exception.
    text = output.lower()
    if re.search(r"\b(429|403)\b|too many requests|rate.?limit|resource_exhausted|forbidden|permission_denied", text):
        raise ConnectorRateLimitedError("Antigravity 暂时限制请求。")
    if re.search(r"\b401\b|unauthenticated|unauthorized|not (?:signed|logged) in|sign in|agy login|invalid_grant|token expired", text):
        raise SessionExpiredError("请重新登录 Antigravity。")
    if re.search(r"timed? ?out|deadline exceeded", text):
        raise ConnectorTimeoutError("Antigravity 请求超时。")
    if re.search(r"network|connection|dial tcp|no such host|offline|unavailable|\b50[0234]\b", text):
        raise ConnectorNetworkError("Antigravity 暂时无法连接。")
    raise AnalyticsPageChangedError("无法读取 Antigravity 额度。")


def _percentage(raw: object) -> Optional[int]:
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return int((min(Decimal(1), max(Decimal(0), value)) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _reset_time(value: object) -> Optional[datetime]:
    try:
        if isinstance(value, str):
            # Python 3.9 accepts only three or six fractional digits in ISO timestamps.
            iso = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
            return datetime.fromisoformat(iso)
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _label(value: object, fallback: str) -> str:
    # Only display names are dynamic. Descriptions and other CLI text stay private.
    if (isinstance(value, str) and re.fullmatch(r"[\w .()+&-]{1,80}", value.strip())
            and not re.search(r"bearer |access_token|identity_key|[a-f0-9]{64}", value, re.I)):
        return value.strip()
    return fallback


def _slug(value: str) -> str:
    return re.sub(r"\W+", "_", value.lower()).strip("_") or "other"


def _metric(bucket: dict, group_id: str, label: str, index: int) -> MetricCard:
    name = _label(bucket.get("name") or bucket.get("label") or bucket.get("window"), f"Window {index}")
    window = _slug(f"{bucket.get('window', '')} {name}").replace("_", " ")
    if re.search(r"\b(?:week(?:ly)?|7 ?d(?:ays?)?|168 ?h(?:ours?)?|604800)\b", window):
        kind, suffix, seconds = "weekly", "7d", 604800
    elif re.search(r"\b(?:(?:5|five) ?h(?:ours?)?|session|18000)\b", window):
        kind, suffix, seconds = "session", "5h", 18000
    else:
        kind, suffix, seconds = _slug(name), name, None
    return MetricCard(
        key=f"antigravity:{group_id}:{kind}", group_id=group_id, metric_type=kind,
        label=f"{label} · {suffix}", remaining_pct=_percentage(bucket.get("remaining_fraction")),
        reset_at=_reset_time(bucket.get("reset_time")), window_seconds=seconds,
        window_minutes=seconds // 60 if seconds else None, **_SOURCE,
    )


def parse_usage(payload: dict) -> list[QuotaGroup]:
    if not isinstance(payload, dict):
        raise AnalyticsPageChangedError("Antigravity 数据格式无效。")
    command = payload.get("command")
    if payload.get("status") != "SUCCESS":
        _raise_failure(json.dumps(payload))
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    result = []
    for index, group in enumerate(groups if isinstance(groups, list) else [], 1):
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        name = _label(group.get("name") or group.get("group_name"), f"Group {index}")
        group_id, label = GROUP_NAMES.get(name.lower(), (_slug(name), name))
        metrics = [
            _metric(bucket, group_id, label, i)
            for i, bucket in enumerate(group["buckets"], 1)
            if isinstance(bucket, dict) and any(key in bucket for key in ("name", "window", "label", "remaining_fraction"))
        ]
        if metrics:
            metrics.sort(key=lambda item: {"session": 0, "weekly": 1}.get(item.metric_type, 2))
            result.append(QuotaGroup(group_id=group_id, label=label, metrics=metrics))
    if not result:
        raise AnalyticsPageChangedError("未找到 Antigravity 额度分组。")
    return result


class AntigravityConnector:
    def __init__(self, agy_bin: str = "agy", timeout_seconds: float = 15.0) -> None:
        self._bin = agy_bin
        self._timeout = timeout_seconds
        self._login_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._active_processes: set[subprocess.Popen] = set()

    def _register_process(self, process: subprocess.Popen) -> None:
        with self._proc_lock:
            self._active_processes.add(process)

    def _unregister_process(self, process: subprocess.Popen) -> None:
        with self._proc_lock:
            self._active_processes.discard(process)

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                process.kill()
            except OSError:
                pass
        except OSError:
            pass

    def shutdown(self) -> None:
        with self._proc_lock:
            processes = list(self._active_processes)
        for process in processes:
            self._terminate_process(process)
            try:
                process.wait(timeout=1)
            except (subprocess.TimeoutExpired, OSError):
                for stream in (process.stdout, process.stderr):
                    if stream:
                        try:
                            stream.close()
                        except OSError:
                            pass
            self._unregister_process(process)

    def _spawn(self, *args: str) -> subprocess.Popen:
        binary = resolve_agy_binary(self._bin)
        if not binary:
            raise AgyUnavailableError("not_installed")
        try:
            process = subprocess.Popen(
                [binary, *args], shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True, env=_clean_env(),
            )
            self._register_process(process)
            return process
        except OSError:
            raise AgyUnavailableError("not_installed") from None

    @staticmethod
    def _communicate(process: subprocess.Popen, timeout: float) -> tuple[str, str]:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            AntigravityConnector._terminate_process(process)
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                # A child in a different session can keep the pipes open after the CLI exits.
                for stream in (process.stdout, process.stderr):
                    if stream:
                        stream.close()
                process.wait(timeout=1)
            raise ConnectorTimeoutError("Antigravity CLI 执行超时。") from None
        return stdout.decode("utf-8", "replace").strip(), stderr.decode("utf-8", "replace").strip()

    def _run(self, *args: str) -> str:
        process = self._spawn(*args)
        try:
            stdout, stderr = self._communicate(process, self._timeout)
        finally:
            self._unregister_process(process)
        if process.returncode:
            # Only an explicit negative status can invalidate a stored account. A generic
            # authentication error (even one suggesting "agy login") is inconclusive.
            if args == ("login", "--status"):
                status = (stdout + "\n" + stderr).strip()
                if _SIGNED_OUT.fullmatch(status) or _API_KEY.fullmatch(status):
                    return status
            _raise_failure(stdout + "\n" + stderr)
        return stdout or stderr

    def check_version(self) -> str:
        output = self._run("--version")
        match = re.search(r"(?<![\d.])(\d{1,5}\.\d{1,5}\.\d{1,5})(?!\d)", output)
        version = match.group(1) if match else None
        if not version:
            raise AnalyticsPageChangedError("无法识别 Antigravity CLI 版本。")
        if tuple(map(int, version.split("."))) < MIN_VERSION:
            raise AgyUnavailableError("unsupported_version", version)
        return version

    def check_login_status(self) -> LoginStatus:
        output = self._run("login", "--status")
        if _SIGNED_OUT.fullmatch(output):
            return LoginStatus("not_logged_in")
        if _API_KEY.fullmatch(output):
            return LoginStatus("api_key")
        match = re.fullmatch(r"Signed in as ([^\s@()*]+@[-.\w]+) \(Google OAuth\)\.?", output, re.I)
        if not match:
            _raise_failure(output)
        email = match.group(1)
        return LoginStatus("available", mask_identity(email), identity_key(email))

    def fetch_usage(self) -> list[QuotaGroup]:
        output = self._run("usage", "--json")
        try:
            payload = json.loads(output)
        except ValueError:
            _raise_failure(output)
        return parse_usage(payload)

    def start_login(self, on_complete: Callable[[], None]) -> bool:
        if not self._login_lock.acquire(blocking=False):
            return False
        try:
            process = self._spawn("login")
        except Exception:
            self._login_lock.release()
            raise

        def wait_for_login() -> None:
            try:
                self._communicate(process, 300.0)
            except (ConnectorTimeoutError, OSError):
                pass
            finally:
                self._unregister_process(process)
                self._login_lock.release()
                on_complete()

        threading.Thread(target=wait_for_login, name="token-bi-agy-login", daemon=True).start()
        return True
