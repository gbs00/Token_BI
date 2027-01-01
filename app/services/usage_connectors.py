from __future__ import annotations

import base64
import asyncio
import json
import logging
import os
import re
import selectors
import shutil
import subprocess
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterable, NamedTuple, Optional, Protocol
from urllib.parse import urljoin
import httpx

from app import __version__
from app.models.account import AccountRecord, AccountStatus, identity_key
from app.services.web_session_service import WebSessionService
from app.services.source_errors import (
    AccountMismatchError,
    LiveSessionRequiredError,
    AnalyticsPageChangedError,
    ScraperUnavailableError,
    SessionExpiredError,
)


class ConnectorNotApplicableError(ScraperUnavailableError):
    pass


class ConnectorRateLimitedError(ScraperUnavailableError):
    def __init__(self, message: str, retry_after_seconds: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class ConnectorNetworkError(ScraperUnavailableError):
    def __init__(self, message: str, immediate_retry: bool = False, offline: bool = False) -> None:
        super().__init__(message)
        self.immediate_retry = immediate_retry
        self.offline = offline


class CliAccountChangedError(AccountMismatchError, ConnectorNetworkError):
    """Retain the CLI's retryable error contract while reporting an identity mismatch."""


class ConnectorTimeoutError(ScraperUnavailableError):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.immediate_retry = True


class ConnectorFailureCategory(str, Enum):
    NOT_APPLICABLE = "not_applicable"
    AUTH_REQUIRED = "auth_required"
    NETWORK_ERROR = "network_error"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    SOURCE_CHANGED = "source_changed"
    WEB_SESSION_INACTIVE = "web_session_inactive"
    ACCOUNT_MISMATCH = "account_mismatch"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True)
class ConnectorFailure:
    connector_name: str
    category: ConnectorFailureCategory
    error_type: str
    message: str
    retry_after_seconds: Optional[float] = None
    immediate_retry: bool = False

    @property
    def invalidates_identity(self) -> bool:
        return self.category in {
            ConnectorFailureCategory.AUTH_REQUIRED,
            ConnectorFailureCategory.ACCOUNT_MISMATCH,
            ConnectorFailureCategory.SOURCE_CHANGED,
        }


@dataclass
class ConnectorIdentityCheck:
    """One refresh, including its immediate retry. Workers can overlap after cancellation."""

    allow_local_snapshot: bool
    on_invalid: Callable[[], None]
    guard: Callable[[], ContextManager]

    def invalidate(self) -> None:
        self.allow_local_snapshot = False
        self.on_invalid()

    @contextmanager
    def observe(self):
        token = _identity_check.set(self)
        try:
            yield
        finally:
            _identity_check.reset(token)


_identity_check: ContextVar[Optional[ConnectorIdentityCheck]] = ContextVar("codex_identity_check", default=None)


class ConnectorChainError(ScraperUnavailableError):
    def __init__(
        self,
        primary_failure: ConnectorFailure,
        failures: Iterable[ConnectorFailure],
    ) -> None:
        super().__init__(primary_failure.message)
        self.primary_failure = primary_failure
        self.failures = tuple(failures)

    @property
    def category(self) -> ConnectorFailureCategory:
        return self.primary_failure.category

    @property
    def retry_after_seconds(self) -> Optional[float]:
        return self.primary_failure.retry_after_seconds

    @property
    def immediate_retry(self) -> bool:
        return self.primary_failure.immediate_retry


@dataclass(frozen=True)
class UsageConnectorResult:
    connector_name: str
    source_type: str
    source_detail: str
    payload: dict


class UsageConnector(Protocol):
    name: str
    source_type: str

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        ...


HttpGet = Callable[[str, dict[str, str], float], dict]
RpcClient = Callable[[str, Any], dict]
logger = logging.getLogger(__name__)


def default_codex_auth_paths() -> list[Path]:
    paths: list[Path] = []
    codex_home = os.getenv("CODEX_HOME")
    if codex_home:
        paths.append(Path(codex_home).expanduser() / "auth.json")
    paths.append(Path.home() / ".codex" / "auth.json")
    return paths


def resolve_codex_binary(configured: str = "codex") -> Optional[str]:
    resolved = shutil.which(configured)
    if resolved or configured != "codex":
        return resolved
    # Finder-launched apps do not inherit the user's interactive shell PATH.
    for candidate in (
        Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex"),
        Path.home() / ".local/bin/codex",
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        Path.home() / "Applications/Codex.app/Contents/Resources/codex",
    ):
        if resolved := shutil.which(str(candidate)):
            return resolved
    return None


class LocalOAuthIdentity(NamedTuple):
    masked_email: Optional[str]
    key: Optional[str]
    expires_at: Optional[float]

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and time.time() >= self.expires_at - 30


class CodexOAuthConnector:
    name = "codex_oauth"
    source_type = "oauth"

    def __init__(
        self,
        auth_paths: Optional[Iterable[Path]] = None,
        usage_url: str = "https://chatgpt.com/backend-api/wham/usage",
        http_get: Optional[HttpGet] = None,
        timeout_seconds: float = 8.0,
    ) -> None:
        self._auth_paths = list(auth_paths or default_codex_auth_paths())
        self._identity_cache: Optional[tuple[tuple, LocalOAuthIdentity]] = None
        self._usage_url = usage_url
        self._custom_http_get = http_get is not None
        self._http_get = http_get or self._default_http_get
        self._timeout_seconds = timeout_seconds

    def auth_available(self) -> bool:
        try:
            access_token, _ = self._read_auth_tokens()
        except ScraperUnavailableError:
            return False
        return not self._token_expired(access_token)

    def _auth_version(self) -> Optional[tuple]:
        versions = []
        for path in self._auth_paths:
            try:
                info = path.stat()
            except FileNotFoundError:
                versions.append(None)
            except OSError:
                return None
            else:
                versions.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(versions)

    def local_identity(self) -> LocalOAuthIdentity:
        # Public reads during backoff only stat unchanged files. Never cache tokens.
        version = self._auth_version()
        cached = self._identity_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        access_token, id_token = self._read_auth_tokens()
        email = self._extract_email(id_token) or self._extract_email(access_token)
        identity = LocalOAuthIdentity(
            mask_identity(email) if email else None,
            identity_key(email) if email else None,
            self._token_expiry(access_token),
        )
        if version is not None:
            self._identity_cache = (version, identity)
        return identity

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        access_token, id_token = self._read_auth_tokens()
        email = self._extract_email(id_token) or self._extract_email(access_token)
        if account.identity_key and (not email or identity_key(email) != account.identity_key):
            raise AccountMismatchError("本地 OAuth 与 Token BI 绑定账号不同，未请求该账号额度。")
        if self._token_expired(access_token):
            raise SessionExpiredError("Codex local login expired. Please complete Codex login again.")

        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        if not self._custom_http_get and self._http_get == self._default_http_get:
            normalized = self._fetch_usage_and_resets_shared_client(headers)
        else:
            payload = self._http_get(self._usage_url, headers, self._timeout_seconds)
            normalized = normalize_usage_payload(
                payload,
                source_type=self.source_type,
                source_detail="oauth_usage_api",
            )
            resets = normalized.get("reset_credits")
            if resets and resets["available_count"] > 0 and resets["expires_at"] is None:
                # Optional metadata shares this token and the existing background sync, never CLI.
                try:
                    details = self._http_get(
                        urljoin(self._usage_url, "rate-limit-reset-credits"),
                        headers, min(5.0, self._timeout_seconds),
                    )
                    detailed_resets = _normalize_reset_credits(details)
                    if detailed_resets is not None:
                        normalized["reset_credits"] = detailed_resets
                    else:
                        logger.warning("reset_details_unavailable error_type=InvalidPayload")
                except (ScraperUnavailableError, OSError, ValueError, TypeError) as exc:
                    # 可选明细失败不阻断额度，日志不记录响应或凭据。
                    logger.warning("reset_details_unavailable error_type=%s", type(exc).__name__)
        account_identity = self._extract_account_identity(id_token) or self._extract_account_identity(
            access_token
        )
        if account_identity:
            normalized["account_masked_email"] = account_identity
        email = self._extract_email(id_token) or self._extract_email(access_token)
        if email:
            normalized["account_identity_key"] = identity_key(email)
        return UsageConnectorResult(
            connector_name=self.name,
            source_type=self.source_type,
            source_detail="oauth_usage_api",
            payload=normalized,
        )

    def _read_auth_tokens(self) -> tuple[str, Optional[str]]:
        unreadable_paths: list[Path] = []
        for path in self._auth_paths:
            if not path.exists():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                unreadable_paths.append(path)
                continue

            if not isinstance(payload, dict):
                unreadable_paths.append(path)
                continue
            tokens = payload.get("tokens")
            if not isinstance(tokens, dict):
                continue
            access_token = tokens.get("access_token") or tokens.get("accessToken")
            if isinstance(access_token, str) and access_token.strip():
                id_token = tokens.get("id_token") or tokens.get("idToken")
                normalized_id_token = (
                    id_token.strip() if isinstance(id_token, str) and id_token.strip() else None
                )
                return access_token.strip(), normalized_id_token

        if unreadable_paths:
            raise ScraperUnavailableError("Codex auth file is unreadable.")
        raise ConnectorNotApplicableError("Codex local auth is not available.")

    def _token_expiry(self, token: str) -> Optional[float]:
        payload = self._decode_jwt_payload(token)
        exp = payload.get("exp") if isinstance(payload, dict) else None
        return exp if isinstance(exp, (int, float)) else None

    def _token_expired(self, token: str) -> bool:
        expiry = self._token_expiry(token)
        return expiry is not None and time.time() >= expiry - 30

    def _extract_account_identity(self, token: str) -> Optional[str]:
        email = self._extract_email(token)
        return mask_identity(email) if email else None

    def _extract_email(self, token: Optional[str]) -> Optional[str]:
        payload = self._decode_jwt_payload(token)
        if payload is None:
            return None
        profile = payload.get("https://api.openai.com/profile")
        if isinstance(profile, dict):
            email = profile.get("email")
            if isinstance(email, str) and email.strip():
                return email.strip()
        email = payload.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip()
        return None

    def _decode_jwt_payload(self, token: str) -> Optional[dict]:
        try:
            payload_segment = token.split(".")[1]
            padding = "=" * (-len(payload_segment) % 4)
            decoded = base64.urlsafe_b64decode(payload_segment + padding)
            payload = json.loads(decoded)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    async def _async_get_json(
        client: httpx.AsyncClient, url: str, headers: dict[str, str], timeout: float,
    ) -> dict:
        async def read_response() -> bytes:
            async with client.stream("GET", url, headers=headers, timeout=timeout) as response:
                response.raise_for_status()
                chunks = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > 4 * 1024 * 1024:
                        raise AnalyticsPageChangedError("额度响应超过大小限制。")
                    chunks.append(chunk)
                return b"".join(chunks)

        try:
            # 总截止时间包含连接、响应头和响应体，而非仅限制相邻字节的间隔。
            raw = await asyncio.wait_for(read_response(), timeout=timeout)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code == 401:
                raise SessionExpiredError("Codex login is not authorized for usage data.") from exc
            if code == 403:
                raise AnalyticsPageChangedError("Codex 额度访问被拒绝，不能据此判定登录已过期。") from exc
            if code == 429:
                retry_after = _parse_retry_after(exc.response.headers.get("Retry-After"))
                raise ConnectorRateLimitedError(
                    "Codex usage endpoint is rate limited.",
                    retry_after_seconds=retry_after,
                ) from exc
            if code >= 500:
                raise ConnectorNetworkError(
                    "Codex usage endpoint is temporarily unavailable.",
                    immediate_retry=True,
                ) from exc
            raise ScraperUnavailableError(f"Codex usage endpoint returned HTTP {code}.") from exc
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise ConnectorTimeoutError("Codex usage endpoint timed out.") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise ConnectorNetworkError("Unable to reach Codex usage endpoint.") from exc

        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AnalyticsPageChangedError("Codex usage endpoint returned an unsupported payload.") from exc

    def _fetch_usage_and_resets_shared_client(self, headers: dict[str, str]) -> dict:
        async def run() -> dict:
            async with httpx.AsyncClient(follow_redirects=False) as client:
                payload = await self._async_get_json(client, self._usage_url, headers, self._timeout_seconds)
                normalized = normalize_usage_payload(
                    payload,
                    source_type=self.source_type,
                    source_detail="oauth_usage_api",
                )
                resets = normalized.get("reset_credits")
                if resets and resets["available_count"] > 0 and resets["expires_at"] is None:
                    try:
                        details = await self._async_get_json(
                            client,
                            urljoin(self._usage_url, "rate-limit-reset-credits"),
                            headers,
                            min(5.0, self._timeout_seconds),
                        )
                        detailed_resets = _normalize_reset_credits(details)
                        if detailed_resets is not None:
                            normalized["reset_credits"] = detailed_resets
                        else:
                            logger.warning("reset_details_unavailable error_type=InvalidPayload")
                    except (ScraperUnavailableError, OSError, ValueError, TypeError) as exc:
                        logger.warning("reset_details_unavailable error_type=%s", type(exc).__name__)
                return normalized

        return asyncio.run(run())

    def _default_http_get(self, url: str, headers: dict[str, str], timeout: float) -> dict:
        async def run() -> dict:
            async with httpx.AsyncClient(follow_redirects=False) as client:
                return await self._async_get_json(client, url, headers, timeout)

        return asyncio.run(run())


class CodexCliRpcConnector:
    name = "codex_cli_rpc"
    source_type = "cli_rpc"

    def __init__(
        self,
        codex_bin: str = "codex",
        rpc_client: Optional[RpcClient] = None,
        timeout_seconds: float = 8.0,
    ) -> None:
        self._codex_bin = codex_bin
        self._rpc_client = rpc_client
        self._timeout_seconds = timeout_seconds

    def cli_available(self) -> bool:
        return self._rpc_client is not None or resolve_codex_binary(self._codex_bin) is not None

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        if not self.cli_available():
            raise ConnectorNotApplicableError("Codex CLI is not installed.")

        deadline = time.monotonic() + self._timeout_seconds
        requests = [
            ("account/read", {"refreshToken": False}),
            ("account/rateLimits/read", None),
            ("account/read", {"refreshToken": False}),
        ]
        if self._rpc_client is not None:
            responses = [self._rpc_client(method, params) for method, params in requests]
        else:
            responses = self._rpc_sequence(requests, deadline)
        account_payload, rate_limit_payload, verified_account = responses
        account_identity = self._extract_account_identity(account_payload)
        if account_payload.get("requiresOpenaiAuth") and account_payload.get("account") is None:
            raise SessionExpiredError("Codex CLI is not signed in. Please complete Codex login.")

        if account_payload.get("account") != verified_account.get("account"):
            raise CliAccountChangedError("CLI 账号在采集期间发生变化，正在重新读取。", immediate_retry=True)
        normalized = normalize_usage_payload(
            rate_limit_payload,
            source_type=self.source_type,
            source_detail="cli_rate_limits",
        )
        if account_identity:
            normalized["account_masked_email"] = account_identity
            normalized["account_identity_key"] = identity_key(account_payload["account"]["email"])
        return UsageConnectorResult(
            connector_name=self.name,
            source_type=self.source_type,
            source_detail="cli_rate_limits",
            payload=normalized,
        )

    def _rpc_sequence(self, requests: list[tuple[str, Any]], deadline: Optional[float] = None) -> list[dict]:
        deadline = deadline if deadline is not None else time.monotonic() + self._timeout_seconds
        if time.monotonic() >= deadline:
            raise ConnectorTimeoutError("Codex CLI 采集超时。")
        executable = resolve_codex_binary(self._codex_bin)
        if executable is None:
            raise ConnectorNotApplicableError("Codex CLI is not installed.")

        try:
            process = subprocess.Popen(
                [executable, "app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "PATH": os.pathsep.join(dict.fromkeys([
                    str(Path(executable).parent), "/opt/homebrew/bin", "/usr/local/bin",
                    os.environ.get("PATH", os.defpath),
                ]))},
            )
        except OSError as exc:
            raise ScraperUnavailableError("Codex app-server is not available.") from exc

        try:
            self._write_jsonrpc(
                process,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "token-bi", "version": __version__},
                        "capabilities": {"experimentalApi": True},
                    },
                },
            )
            initialized = self._read_jsonrpc_response(process, request_id=1, deadline=deadline)
            if "error" in initialized:
                raise ScraperUnavailableError("Codex app-server 初始化失败。")
            self._write_jsonrpc(process, {"jsonrpc": "2.0", "method": "initialized"})
            results = []
            for request_id, (method, params) in enumerate(requests, start=2):
                self._write_jsonrpc(process, {
                    "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
                })
                response = self._read_jsonrpc_response(process, request_id=request_id, deadline=deadline)
                if "error" in response:
                    raise ScraperUnavailableError("Codex app-server returned an RPC error.")
                result = response.get("result")
                if not isinstance(result, dict):
                    raise AnalyticsPageChangedError("Codex app-server returned an unsupported payload.")
                if method == "account/read" and result.get("requiresOpenaiAuth") and result.get("account") is None:
                    raise SessionExpiredError("Codex CLI is not signed in. Please complete Codex login.")
                results.append(result)
            return results
        finally:
            self._stop_rpc_process(process)

    def _write_jsonrpc(self, process: subprocess.Popen, request: dict) -> None:
        if process.stdin is None:
            raise ScraperUnavailableError("Codex app-server RPC is not writable.")
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
        except OSError as exc:
            raise ScraperUnavailableError("Codex app-server RPC is not writable.") from exc

    def _read_jsonrpc_response(
        self, process: subprocess.Popen, request_id: int, deadline: Optional[float] = None,
    ) -> dict:
        if process.stdout is None:
            raise ScraperUnavailableError("Codex app-server RPC is not readable.")
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        if process.stderr is not None:
            selector.register(process.stderr, selectors.EVENT_READ)
        deadline = deadline if deadline is not None else time.monotonic() + self._timeout_seconds
        buffer = b""
        try:
            while time.monotonic() < deadline and selector.get_map():
                events = selector.select(timeout=min(0.1, max(0, deadline - time.monotonic())))
                for key, _ in events:
                    # 按可读字节分帧，不能让 readline 等待半行而越过截止时间。
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        continue
                    buffer += chunk
                    if len(buffer) > 4 * 1024 * 1024:
                        raise AnalyticsPageChangedError("Codex RPC 响应超过大小限制。")
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        try:
                            payload = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if isinstance(payload, dict) and payload.get("id") == request_id:
                            if time.monotonic() >= deadline:
                                raise ConnectorTimeoutError("Codex app-server RPC 超时。")
                            return payload
        finally:
            selector.close()
        raise ConnectorTimeoutError("Codex app-server RPC timed out.")

    def _stop_rpc_process(self, process: subprocess.Popen) -> None:
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    def _extract_account_identity(self, payload: dict) -> Optional[str]:
        account = payload.get("account")
        if not isinstance(account, dict):
            return None
        email = account.get("email")
        if isinstance(email, str) and email.strip():
            return mask_identity(email)
        return None


class LocalCodexConnector:
    name = "local_codex"
    source_type = "local_snapshot"

    def __init__(self, snapshot_dir: Path) -> None:
        self._snapshot_dir = snapshot_dir

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        snapshot_path = self._snapshot_dir / f"{account.account_id}.json"
        if not snapshot_path.exists():
            raise ConnectorNotApplicableError(
                "Local Codex connector is not configured for this account."
            )

        try:
            payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ScraperUnavailableError(
                f"Invalid local connector snapshot: {snapshot_path.name}"
            ) from exc

        normalized = normalize_usage_payload(
            payload,
            source_type=self.source_type,
            source_detail="local_snapshot_json",
        )
        return UsageConnectorResult(
            connector_name=self.name,
            source_type=self.source_type,
            source_detail="local_snapshot_json",
            payload=normalized,
        )


class WebSessionConnector:
    name = "wkwebview"
    source_type = "web_session"

    def __init__(self, web_session_service: WebSessionService) -> None:
        self._web_session_service = web_session_service

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        try:
            result = self._web_session_service.fetch_usage(account)
        except TimeoutError as exc:
            raise ConnectorTimeoutError("网页组件未在截止时间内响应。") from exc
        except OSError as exc:
            raise ConnectorNetworkError("网页组件暂不可用，已保留上次成功数据。") from exc
        category = result.get("category")
        if category == "auth_required":
            raise SessionExpiredError("网页会话已失效，请在 Token BI 中重新登录。")
        if category == "rate_limited":
            delays = [row.get("retry_after_seconds", 20) for row in result.get("requests", []) if isinstance(row, dict)]
            delay = max([20, *[v for v in delays if isinstance(v, (float, int)) and 0 <= v <= 86400]])
            raise ConnectorRateLimitedError("网页额度接口暂时限流。", delay)
        if category in {"network_error", "offline", "web_process_terminated", "javascript_error"}:
            raise ConnectorNetworkError("网页额度暂不可用，已保留上次成功数据。", offline=category == "offline")
        if category == "timeout":
            raise ConnectorTimeoutError("网页额度读取超时。")
        if category in {"account_mismatch", "identity_changed", "identity_unknown"}:
            raise AccountMismatchError("网页账号与当前账号不一致或无法确认，未采纳额度。")
        if category != "success" or not isinstance(result.get("usage"), dict):
            raise AnalyticsPageChangedError("网页验证未完成或额度格式变化，请在 Token BI 查看登录网页。")
        identity = result.get("identity") or {}
        key = identity.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
            raise AccountMismatchError("无法确认网页账号，未采纳额度。")
        if account.identity_key and account.identity_key != key:
            raise AccountMismatchError("网页账号与当前账号不同，未采纳额度。")
        payload = result["usage"]
        source_detail = "dom_fallback" if result.get("source_detail") == "dom_fallback" else "wkwebview_json"
        source_type = "dom_fallback" if source_detail == "dom_fallback" else self.source_type
        normalized = normalize_usage_payload(
            payload,
            source_type=source_type,
            source_detail=source_detail,
        )
        normalized["account_identity_key"] = key
        normalized["account_masked_email"] = mask_identity(str(identity.get("masked") or "Codex 账号"))
        return UsageConnectorResult(
            connector_name=self.name,
            source_type=source_type,
            source_detail=source_detail,
            payload=normalized,
        )


class UsageConnectorManager:
    def __init__(self, connectors: Iterable[UsageConnector]) -> None:
        self._connectors = list(connectors)
        self.last_connector_errors: list[dict[str, str]] = []
        self._rate_limited_until = 0.0
        self._rate_limited_account = None
        self.network_available = lambda: None

    @property
    def connectors(self) -> list[UsageConnector]:
        return list(self._connectors)

    def local_identity(self) -> Optional[LocalOAuthIdentity]:
        for connector in self._connectors:
            if isinstance(connector, CodexOAuthConnector):
                try:
                    return connector.local_identity()
                except ScraperUnavailableError:
                    return None
        return None

    def fetch_usage(self, account: AccountRecord) -> UsageConnectorResult:
        failures: list[ConnectorFailure] = []
        check = _identity_check.get()
        if self.network_available() is False:
            failure = self._to_failure("network", ConnectorNetworkError("本机网络未连接。", offline=True))
            raise ConnectorChainError(failure, [failure])
        remaining = self._rate_limited_until - time.monotonic()
        account_key = account.identity_key or account.account_id
        if remaining > 0 and account_key == self._rate_limited_account:
            failure = self._to_failure("quota_api", ConnectorRateLimitedError("额度接口限流冷却中。", remaining))
            raise ConnectorChainError(failure, [failure])
        selected = None
        limited_until = None
        for connector in self._connectors:
            # Local fixtures cannot authenticate a bound account or override a
            # failed identity check. Still allow a later verified web session.
            if connector.name == LocalCodexConnector.name and (
                account.identity_key or account.status in {AccountStatus.EXPIRED, AccountStatus.INVALID}
                or (account.status == AccountStatus.PENDING and account.last_validated_at is not None)
                or (check is not None and not check.allow_local_snapshot)
                or any(item.invalidates_identity for item in failures)
            ):
                continue
            try:
                result = connector.fetch_usage(account)
                if connector.name in {"codex_oauth", "codex_cli_rpc", "wkwebview"}:
                    key = result.payload.get("account_identity_key")
                    if not key or (account.identity_key and account.identity_key != key):
                        raise AccountMismatchError("数据源账号与当前绑定不一致或无法确认，未采纳额度。")
                selected = result
                break
            except ScraperUnavailableError as exc:
                failure = self._to_failure(connector.name, exc)
                failures.append(failure)
                if check is not None and failure.invalidates_identity:
                    # A later connector can block past the deadline or return success.
                    check.invalidate()
                if isinstance(exc, ConnectorRateLimitedError):
                    limited_until = time.monotonic() + max(20, exc.retry_after_seconds or 0)
                    break
                if isinstance(exc, ConnectorNetworkError) and exc.offline:
                    break
                continue
            except Exception as exc:
                failures.append(
                    ConnectorFailure(
                        connector_name=connector.name,
                        category=ConnectorFailureCategory.INTERNAL_ERROR,
                        error_type=exc.__class__.__name__,
                        message="Usage connector failed unexpectedly.",
                    )
                )
                continue

        # A cancelled worker can still finish after its replacement. Publish only
        # this attempt's diagnostics and cooldown while the coordinator guard holds.
        errors = self._serialize_failures(failures)
        with check.guard() if check else nullcontext():
            self.last_connector_errors = errors
            if limited_until is not None:
                self._rate_limited_account = account_key
                self._rate_limited_until = limited_until
        if selected is not None:
            return selected
        if not failures:
            failures.append(
                ConnectorFailure(
                    connector_name="connector_manager",
                    category=ConnectorFailureCategory.INTERNAL_ERROR,
                    error_type="NoConnectorError",
                    message="No usage connector is configured.",
                )
            )
        raise ConnectorChainError(self._select_primary_failure(failures), failures)

    def _to_failure(self, connector_name: str, exc: ScraperUnavailableError) -> ConnectorFailure:
        category = ConnectorFailureCategory.INTERNAL_ERROR
        if isinstance(exc, ConnectorNotApplicableError):
            category = ConnectorFailureCategory.NOT_APPLICABLE
        elif isinstance(exc, SessionExpiredError):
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

        return ConnectorFailure(
            connector_name=connector_name,
            category=category,
            error_type=exc.__class__.__name__,
            message=redact_sensitive_text(str(exc)),
            retry_after_seconds=getattr(exc, "retry_after_seconds", None),
            immediate_retry=bool(getattr(exc, "immediate_retry", False)),
        )

    def _select_primary_failure(self, failures: list[ConnectorFailure]) -> ConnectorFailure:
        primary_names = {"codex_oauth", "codex_cli_rpc"}
        primary_failures = [
            item for item in failures
            if item.connector_name in primary_names
            and item.category != ConnectorFailureCategory.NOT_APPLICABLE
        ]
        candidates = primary_failures or [
            item
            for item in failures
            if item.category not in {
                ConnectorFailureCategory.WEB_SESSION_INACTIVE,
                ConnectorFailureCategory.NOT_APPLICABLE,
            }
        ]
        candidates = candidates or failures

        # 高优数据源的真实错误优先，Web Session 仅作为最后兜底，不能覆盖根因。
        for category in (
            ConnectorFailureCategory.RATE_LIMITED,
            ConnectorFailureCategory.ACCOUNT_MISMATCH,
            ConnectorFailureCategory.SOURCE_CHANGED,
            ConnectorFailureCategory.TIMEOUT,
            ConnectorFailureCategory.NETWORK_ERROR,
            ConnectorFailureCategory.INTERNAL_ERROR,
            ConnectorFailureCategory.AUTH_REQUIRED,
            ConnectorFailureCategory.WEB_SESSION_INACTIVE,
            ConnectorFailureCategory.NOT_APPLICABLE,
        ):
            matching = [item for item in candidates if item.category == category]
            if matching:
                return matching[0]
        return failures[0]

    def _serialize_failures(self, failures: list[ConnectorFailure]) -> list[dict[str, str]]:
        return [
            {
                "connector_name": item.connector_name,
                "category": item.category.value,
                "error_type": item.error_type,
                "message": item.message,
            }
            for item in failures
        ]


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return max(0.0, float(value.strip()))
    except (TypeError, ValueError):
        return None


def normalize_usage_payload(payload: dict, source_type: str, source_detail: str) -> dict:
    windows = _extract_windows(payload, source_type=source_type, source_detail=source_detail)
    if not windows:
        raise AnalyticsPageChangedError("Usage payload is missing official usage windows.")

    normalized: dict[str, Any] = {
        "updated_at": _coerce_datetime(payload.get("updated_at")) or datetime.now().astimezone(),
        "is_estimated": bool(payload.get("is_estimated", False)),
        "windows": windows,
    }
    account_identity = payload.get("account_masked_email")
    if isinstance(account_identity, str) and account_identity.strip():
        normalized["account_masked_email"] = account_identity.strip()
    if isinstance(payload.get("account_identity_key"), str):
        normalized["account_identity_key"] = payload["account_identity_key"]
    normalized["reset_credits"] = _normalize_reset_credits(
        _first_present(payload, ("rate_limit_reset_credits", "rateLimitResetCredits"))
    )
    return normalized


def _normalize_reset_credits(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    count = _first_present(raw, ("available_count", "availableCount"))
    if type(count) is not int or count < 0:
        return None
    expirations = None
    if count == 0:
        expirations = []
    elif isinstance(raw.get("credits"), list):
        expirations, seen = [], set()
        for row in raw["credits"]:
            if not isinstance(row, dict) or row.get("status") != "available":
                continue
            if _first_present(row, ("reset_type", "resetType")) not in ("codex_rate_limits", "codexRateLimits"):
                continue
            credit_id = row.get("id")
            if not isinstance(credit_id, str) or not credit_id or credit_id in seen:
                continue
            seen.add(credit_id)
            try:
                raw_expiry = _first_present(row, ("expires_at", "expiresAt"))
                expiry = None if isinstance(raw_expiry, bool) else _coerce_datetime(raw_expiry)
                if expiry is not None and expiry.tzinfo is None:
                    expiry = None
            except (AnalyticsPageChangedError, ValueError, TypeError):
                expiry = None
            expirations.append(expiry)
        expirations.sort(key=lambda expiry: expiry.timestamp() if expiry else float("inf"))
        expirations = expirations[:count]
    # Preserve the authoritative count even if the upstream caps its detail rows.
    return {"available_count": count, "expires_at": expirations}


def _extract_windows(payload: dict, source_type: str, source_detail: str) -> list[dict]:
    if isinstance(payload.get("windows"), list):
        return [
            window
            for window in (
                _normalize_window(
                    item,
                    source_type=source_type,
                    source_detail=source_detail,
                    default_display_name=None,
                    metric_type=item.get("metric_type") if isinstance(item, dict) else None,
                )
                for item in payload["windows"]
                if isinstance(item, dict)
            )
            if window is not None
        ]

    rate_limit = payload.get("rate_limit")
    if isinstance(rate_limit, dict):
        return _extract_wham_rate_limit_windows(rate_limit, source_type, source_detail)

    if "rateLimits" in payload or "rateLimitsByLimitId" in payload:
        return _extract_cli_rate_limit_windows(payload, source_type, source_detail)

    return _extract_legacy_windows(payload, source_type, source_detail)


def _extract_wham_rate_limit_windows(rate_limit: dict, source_type: str, source_detail: str) -> list[dict]:
    windows: list[dict] = []
    for role, key in (("primary", "primary_window"), ("secondary", "secondary_window")):
        raw_window = rate_limit.get(key)
        if not isinstance(raw_window, dict):
            continue
        window = _normalize_window(
            raw_window,
            source_type=source_type,
            source_detail=source_detail,
            default_display_name=None,
            role=role,
        )
        if window is not None:
            windows.append(window)
    return windows


def _extract_cli_rate_limit_windows(payload: dict, source_type: str, source_detail: str) -> list[dict]:
    snapshots: list[tuple[str, dict]] = []
    by_limit_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_limit_id, dict) and by_limit_id:
        if isinstance(by_limit_id.get("codex"), dict):
            snapshots.append(("codex", by_limit_id["codex"]))
        else:
            snapshots.extend((str(key), value) for key, value in by_limit_id.items() if isinstance(value, dict))
    elif isinstance(payload.get("rateLimits"), dict):
        snapshot = payload["rateLimits"]
        snapshots.append((str(snapshot.get("limitId") or "rateLimits"), snapshot))

    windows: list[dict] = []
    for limit_id, snapshot in snapshots:
        limit_name = _first_string(snapshot, ("limitName", "limit_name")) or limit_id
        for role in ("primary", "secondary"):
            raw_window = snapshot.get(role)
            if not isinstance(raw_window, dict):
                continue
            window = _normalize_window(
                raw_window,
                source_type=source_type,
                source_detail=source_detail,
                default_display_name=None,
                role=role,
                limit_id=limit_id,
                limit_name=limit_name,
            )
            if window is not None:
                windows.append(window)
    return windows


def _extract_legacy_windows(payload: dict, source_type: str, source_detail: str) -> list[dict]:
    windows: list[dict] = []
    legacy_specs = (
        ("session", "5h Session", "session_remaining_pct", "session_reset_at"),
        ("weekly", "Weekly", "weekly_remaining_pct", "weekly_reset_at"),
    )
    for metric_type, display_name, remaining_key, reset_key in legacy_specs:
        if remaining_key not in payload and reset_key not in payload:
            continue
        raw_window = {
            "remaining_pct": payload.get(remaining_key),
            "reset_at": payload.get(reset_key),
            "display_name": display_name,
        }
        window = _normalize_window(
            raw_window,
            source_type=source_type,
            source_detail=source_detail,
            default_display_name=display_name,
            metric_type=metric_type,
        )
        if window is not None:
            windows.append(window)
    return windows


def _normalize_window(
    raw_window: dict,
    source_type: str,
    source_detail: str,
    default_display_name: Optional[str],
    metric_type: Optional[str] = None,
    role: Optional[str] = None,
    limit_id: Optional[str] = None,
    limit_name: Optional[str] = None,
) -> Optional[dict]:
    remaining_pct = _remaining_pct(raw_window)
    reset_at = _coerce_datetime(
        _first_present(raw_window, ("reset_at", "resetAt", "resetsAt"))
    )
    window_seconds = _window_seconds(raw_window)
    window_minutes = _window_minutes(raw_window, window_seconds)
    display_name = (
        _first_string(raw_window, ("display_name", "displayName", "name", "label", "title"))
        or default_display_name
        or _duration_display_name(window_seconds=window_seconds, window_minutes=window_minutes, limit_name=limit_name)
        or (f"{role.title()} window" if role else None)
        or "Usage window"
    )

    if remaining_pct is None and reset_at is None and window_seconds is None and window_minutes is None:
        return None

    return {
        "raw_window": raw_window,
        "display_name": display_name,
        "metric_type": metric_type,
        "remaining_pct": remaining_pct,
        "reset_at": reset_at,
        "window_seconds": window_seconds,
        "window_minutes": window_minutes,
        "source_type": source_type,
        "source_detail": source_detail,
        "limit_id": limit_id,
        "role": role,
    }


def _remaining_pct(raw_window: dict) -> Optional[int]:
    remaining = _first_present(
        raw_window,
        ("remaining_pct", "remainingPercent", "remaining_percent"),
    )
    if remaining is not None:
        return _clamp_pct(remaining)

    used = _first_present(raw_window, ("used_percent", "usedPercent", "used_percentage"))
    if used is not None:
        try:
            return _clamp_pct(100 - float(used))
        except (TypeError, ValueError, OverflowError) as exc:
            raise AnalyticsPageChangedError("Usage percentage has an unsupported value.") from exc
    return None


def _window_seconds(raw_window: dict) -> Optional[int]:
    value = _first_present(
        raw_window,
        ("window_seconds", "windowSeconds", "limit_window_seconds", "limitWindowSeconds"),
    )
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnalyticsPageChangedError("Usage window duration has an unsupported value.") from exc


def _window_minutes(raw_window: dict, window_seconds: Optional[int]) -> Optional[int]:
    value = _first_present(
        raw_window,
        ("window_minutes", "windowMinutes", "windowDurationMins"),
    )
    if value is not None:
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AnalyticsPageChangedError("Usage window duration has an unsupported value.") from exc
    if window_seconds is not None:
        return max(1, int(window_seconds / 60))
    return None


def _duration_display_name(
    window_seconds: Optional[int],
    window_minutes: Optional[int],
    limit_name: Optional[str],
) -> Optional[str]:
    minutes = window_minutes
    if minutes is None and window_seconds is not None:
        minutes = max(1, int(window_seconds / 60))
    if minutes is None:
        return None

    if minutes % 1440 == 0:
        duration = f"{minutes // 1440}d window"
    elif minutes % 60 == 0:
        duration = f"{minutes // 60}h window"
    else:
        duration = f"{minutes}m window"
    return f"{limit_name} {duration}" if limit_name else duration


def _first_present(payload: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _first_string(payload: dict, keys: tuple[str, ...]) -> Optional[str]:
    value = _first_present(payload, keys)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).astimezone()
        except (OverflowError, OSError, ValueError) as exc:
            raise AnalyticsPageChangedError("Usage reset time has an unsupported value.") from exc
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AnalyticsPageChangedError("Usage reset time has an unsupported value.") from exc
    raise AnalyticsPageChangedError(f"Unsupported datetime payload: {type(value).__name__}")


def _clamp_pct(value: Any) -> int:
    try:
        pct = int(round(float(value)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnalyticsPageChangedError("Usage percentage has an unsupported value.") from exc
    return max(0, min(100, pct))


def mask_identity(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value or "").strip()
    if not normalized:
        return ""
    if "@" not in normalized:
        return normalized if len(normalized) <= 4 else f"{normalized[:4]}..."
    local, _, domain = normalized.partition("@")
    if not local or not domain:
        return normalized if len(normalized) <= 4 else f"{normalized[:4]}..."
    masked = re.fullmatch(r"([^*]{1,4})\*{4,7}", local)
    if masked:
        return f"{masked.group(1)}****@{domain}"
    keep = min(4, max(1, len(local)))
    return f"{local[:keep]}****@{domain}"


def redact_sensitive_text(value: str) -> str:
    redacted = value or ""
    redacted = re.sub(
        r"(?i)(authorization\s*[:=]\s*)bearer\s+[A-Za-z0-9._~+/=-]+",
        r"\1Bearer [redacted]",
        redacted,
    )
    redacted = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", redacted)
    redacted = re.sub(
        r"(?i)(access[_-]?token|refresh[_-]?token|id[_-]?token|authorization|cookie)(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[redacted]",
        redacted,
    )
    redacted = re.sub(
        r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
        lambda match: mask_identity(match.group(0)),
        redacted,
    )
    return redacted
