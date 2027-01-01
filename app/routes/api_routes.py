from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.http_access import allows_local_management
from app.models.account import AccountStatus, CreateAccountRequest
from app.models.usage_snapshot import DashboardPayload, PageState
from app.services.provider_prefs import RefreshMode
from app.services.refresh_request import RequestStatus, refresh_request
from app.services.usage_connectors import mask_identity


_AUTHORITY = re.compile(
    r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?"
)
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _validated_host(authority: str) -> str:
    match = _AUTHORITY.fullmatch(authority)
    if not match or int(match["port"] or 0) > 65535:
        raise HTTPException(status_code=403, detail="无效的主机地址。")
    host = match["host"]
    if host.startswith("["):
        try:
            return str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            raise HTTPException(status_code=403, detail="无效的 IPv6 地址。") from None
    name = host.removesuffix(".")
    if len(name) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in name.split(".")):
        raise HTTPException(status_code=403, detail="无效的主机名。")
    return host.lower()


def _request_host(request: Request) -> str:
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or len(request.headers.getlist("origin")) > 1:
        raise HTTPException(status_code=403, detail="无效的请求头。")
    return _validated_host(hosts[0])


def require_public_access(request: Request) -> None:
    _request_host(request)
    origin = request.headers.get("origin")
    if request.method == "POST" and origin is not None:
        if origin != f"{request.scope['scheme']}://{request.headers['host']}":
            raise HTTPException(status_code=403, detail="不允许跨站发起同步。")


def require_local_management(request: Request) -> None:
    host = _request_host(request)
    origin = request.headers.get("origin")
    if origin is not None:
        scheme, _, authority = origin.partition("://")
        if scheme not in {"http", "https"}:
            raise HTTPException(status_code=403, detail="无效的请求来源。")
        _validated_host(authority)
    if not allows_local_management(request.client.host if request.client else "", host, origin):
        raise HTTPException(status_code=403, detail="账号和运维操作仅允许在 Mac 本机控制台执行。")


router = APIRouter(prefix="/api/v1")
public_router = APIRouter(dependencies=[Depends(require_public_access)])
management_router = APIRouter(dependencies=[Depends(require_local_management)])
MAIN_SERVICE_MARKER = "token-bi-main-service"
_REFRESH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="token-bi-refresh")


class AntigravitySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Optional[StrictBool] = None
    refresh_mode: Optional[RefreshMode] = None


class RefreshRequest(BaseModel):
    status: RequestStatus
    attempt_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,48}$")
    retry_after_seconds: int = Field(default=0, ge=0)


# Explicit nested includes keep future internal fields private by default.
_SUMMARY = {"updated_at", "last_attempt_at", "last_success_at", "next_sync_at",
            "source_type", "source_detail", "connector_name", "is_estimated"}
_METRICS = {"__all__": {"metric_type", "label", "key", "group_id", "remaining_pct", "reset_at",
                        "window_seconds", "window_minutes", "source_type", "source_detail"}}
_RESETS = {"available_count", "expires_at", "details_stale", "details_updated_at"}
_PROVIDER = {
    "provider_id": True, "label": True, "state": True, "availability": True, "enabled": True,
    "attempt_id": True, "attempt_status": True, "unverified_preview": True,
    "syncing": True, "message": True, "account_label": True, "cli_version": True, "refresh_mode": True,
    "summary": _SUMMARY, "reset_credits": _RESETS,
    "groups": {"__all__": {"group_id": True, "label": True, "metrics": _METRICS}},
}
_DASHBOARD = {
    "account": {"account_id", "masked_email", "status"}, "state": True, "message": True,
    "summary": _SUMMARY, "metrics": _METRICS, "reset_credits": _RESETS,
    "detail_links": {"__all__": {"label", "url", "requires_same_account_login"}},
    "providers": {"codex": _PROVIDER, "antigravity": _PROVIDER},
}


def _public_dashboard(payload: DashboardPayload, *, include_unverified_preview: bool = False) -> dict:
    result = payload.model_dump(mode="json", include=_DASHBOARD)
    codex = result["providers"].get("codex")
    visible_states = {"ready", "stale", "rate_limited"}
    if (not result["account"] or result["account"]["status"] != "active"
            or result["state"] not in visible_states
            or (codex and (not codex["enabled"] or codex["availability"] != "available"
                           or codex["unverified_preview"] or codex["state"] not in visible_states))):
        # Both shapes are public, including the local panel's runtime-status response.
        result["metrics"] = []
        if codex:
            codex["groups"] = []
        for section in (result, codex):
            if section:
                section["reset_credits"] = None
                section["summary"].update(updated_at=None, last_success_at=None, last_attempt_at=None)
    agy = result["providers"].get("antigravity")
    if agy and agy.get("unverified_preview"):
        if include_unverified_preview and agy["enabled"] and agy["availability"] in {"detecting", "probe_failed"}:
            agy["account_label"] = None
        else:
            # Fail closed even if a caller accidentally passes a panel snapshot to a public route.
            del result["providers"]["antigravity"]
    elif agy and agy["availability"] in {"detecting", "probe_failed"}:
        agy["account_label"] = None
        agy["groups"] = []
        agy["summary"].update(updated_at=None, last_success_at=None)
    if result["account"]:
        result["account"]["masked_email"] = mask_identity(result["account"]["masked_email"])
    for provider in result["providers"].values():
        if provider["account_label"]:
            provider["account_label"] = mask_identity(provider["account_label"])
    # Strings from local snapshots are not trusted paths or arbitrary links.
    result["detail_links"] = [
        link for link in result["detail_links"]
        if link["url"] == "https://chatgpt.com/codex/cloud/settings/analytics#usage"
    ]
    _filter_public_text(result)
    return result


def _is_forbidden_public_text(key: str, value: str) -> bool:
    if re.search(r"[\\\r\n{}]|bearer |access_token|identity_key|[a-f0-9]{64}", value, re.I):
        return True
    if "@" in value and key not in {"masked_email", "account_label"}:
        return True
    if "/" in value:
        if key != "label":
            return True
        # Allow clean display labels like "Claude/GPT · 5h", but reject any path-like string.
        if (
            value.count("/") > 1
            or re.search(r"(?:^|[\s'\"(:~.])/", value)
            or re.search(r"/(?:$|\s|\.|[^A-Za-z0-9])", value)
        ):
            return True
    return False


def _filter_public_text(fields: dict) -> None:
    for key, value in fields.items():
        if isinstance(value, dict):
            _filter_public_text(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _filter_public_text(item)
        elif isinstance(value, str) and key != "url":
            if _is_forbidden_public_text(key, value):
                fields[key] = None


@management_router.get("/accounts")
def list_accounts(request: Request) -> dict[str, list[dict[str, str]]]:
    container = request.app.state.container
    if not container.account_service.access_state()[0]:
        return {"items": []}
    items = [
        {
            "account_id": account.account_id,
            "account_alias": account.account_alias,
            "masked_email": account.masked_email,
            "status": account.status.value,
        }
        for account in container.account_service.list_visible_accounts()
    ]
    return {"items": items}


@public_router.get("/health")
def health(request: Request) -> dict:
    return {
        "ok": True,
        "service": MAIN_SERVICE_MARKER,
        "pid": os.getpid(),
        "port": request.app.state.settings.port,
        "version": request.app.version,
    }


def _etag_matches(header_value: Optional[str], etag: str) -> bool:
    if not header_value:
        return False
    target = etag.removeprefix("W/").strip()
    for raw in header_value.split(","):
        token = raw.strip()
        if token == "*":
            return True
        if token.removeprefix("W/").strip() == target:
            return True
    return False


@management_router.get("/runtime-status")
def runtime_status(
    request: Request, response: Response, viewer: Optional[str] = None, swr: bool = False,
) -> dict:
    container = request.app.state.container
    # require_local_management has already checked client, Host and Origin for this local-only route.
    # The icon reads the same route without viewer=panel. Public routes never opt in.
    panel = viewer == "panel"
    cached = container.get_aggregated_dashboard(viewer=viewer, trigger_swr=swr, include_unverified_preview=panel)
    dashboard = _public_dashboard(cached, include_unverified_preview=panel)
    summary = dashboard["summary"]
    usage = {
        "state": dashboard["state"],
        "message": dashboard["message"],
        "has_data": bool(dashboard["metrics"]),
        "updated_at": summary["last_success_at"] or summary["updated_at"],
        "source_updated_at": summary["updated_at"],
        "last_attempt_at": summary["last_attempt_at"],
        "next_sync_at": summary["next_sync_at"],
        "source_type": summary["source_type"],
        "source_detail": summary["source_detail"],
        "connector_name": summary["connector_name"],
    }
    codex = cached.providers.get("codex") if cached.providers else None
    access_enabled = codex.enabled if codex is not None else container.account_service.access_state()[0]
    response.headers["Cache-Control"] = "no-store"
    return {
        "ok": True,
        "service": MAIN_SERVICE_MARKER,
        "pid": os.getpid(),
        "account": dashboard["account"],
        "usage": usage,
        "dashboard": dashboard,
        "provider_prefs": container.antigravity_sync_coordinator.preferences(),
        "access_enabled": access_enabled,
    }


@public_router.get("/dashboard")
def get_dashboard(request: Request, account_id: Optional[str] = None, swr: bool = False) -> Response:
    container = request.app.state.container
    payload = container.get_aggregated_dashboard(account_id=account_id, viewer="dashboard", trigger_swr=swr)
    public = _public_dashboard(payload)
    body = json.dumps(public, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()[:24]}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@management_router.post("/accounts", status_code=status.HTTP_201_CREATED)
def create_account(request: Request, body: CreateAccountRequest) -> dict:
    container = request.app.state.container
    account = container.account_service.create_account(body)
    container.session_service.ensure_context_dir(account.account_id)
    return {
        "account": account.model_dump(mode="json"),
        "next_step": "在 Mac 端打开 Token BI 登录窗口，完成同一账号登录后读取额度。",
    }


@management_router.post("/accounts/{account_id}/validate")
def validate_account(request: Request, account_id: str) -> dict:
    container = request.app.state.container
    account = container.account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")

    payload = container.usage_sync_coordinator.refresh(account_id=account_id)
    updated = container.account_service.get_account(account_id)
    session = container.web_session_service.get_session_snapshot(account_id)
    if payload.state == PageState.READY:
        container.web_session_service.minimize_session(account_id)
    if updated is None:
        raise HTTPException(status_code=500, detail="Unable to update account state.")
    return {
        "account": updated.model_dump(mode="json"),
        "validated": payload.state.value == "ready",
        "dashboard_state": payload.state.value,
        "session": session.model_dump(mode="json") if session else None,
    }


@management_router.get("/accounts/{account_id}/session")
def get_account_session(request: Request, account_id: str) -> dict:
    container = request.app.state.container
    account = container.account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")

    session = container.web_session_service.get_session_snapshot(account_id)
    return {
        "account_id": account_id,
        "session": session.model_dump(mode="json") if session else None,
    }


@management_router.post("/accounts/{account_id}/reauth")
def reauth_account(request: Request, account_id: str) -> dict:
    container = request.app.state.container
    account = container.account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")

    container.usage_sync_coordinator.resume()
    context_dir = container.session_service.ensure_context_dir(account_id)
    container.account_service.update_account_status(account_id=account_id, status="pending")
    session = container.web_session_service.start_login_session(
        account_id=account_id,
        context_dir=context_dir,
        expected_identity=account.identity_key,
    )
    return {
        "account_id": account_id,
        "context_dir": str(context_dir),
        "session": session.model_dump(mode="json"),
        "next_step": "完成同一账号登录后窗口会收起，网页登录状态会保留。",
    }


@management_router.post("/account-session/login")
def login_account_session(request: Request) -> dict:
    container = request.app.state.container
    container.usage_sync_coordinator.resume()
    local_available = any(
        (connector.name == "codex_oauth" and connector.auth_available())
        or (connector.name == "codex_cli_rpc" and connector.cli_available())
        for connector in container.usage_connector_manager.connectors
    )
    if local_available:
        payload = container.usage_sync_coordinator.refresh()
        if payload.state == PageState.READY:
            return {
                "ok": True, "action": "resume", "next_button_label": "退出账号",
                "account": payload.account.model_dump(mode="json"), "session": None,
                "message": "已恢复账号接入，并同步本机 Codex 额度。",
            }
        if payload.state not in {PageState.REAUTH_REQUIRED, PageState.SOURCE_CHANGED}:
            return {"ok": False, "action": "resume", "session": None, "message": payload.message}
    account = container.account_service.preferred_account()
    if account is None:
        account = container.account_service.create_account(CreateAccountRequest())
    else:
        refreshed_account = container.account_service.update_account_status(
            account_id=account.account_id,
            status=AccountStatus.PENDING.value,
        )
        if refreshed_account is not None:
            account = refreshed_account

    context_dir = container.session_service.ensure_context_dir(account.account_id)
    session = container.web_session_service.start_login_session(
        account_id=account.account_id,
        context_dir=context_dir,
        expected_identity=account.identity_key,
    )
    return {
        "ok": session.state.value != "error",
        "action": "login",
        "next_button_label": "登录账号",
        "account": account.model_dump(mode="json"),
        "session": session.model_dump(mode="json"),
        "message": ("未能打开原生登录窗口，请重试。" if session.state.value == "error" else
                    "已打开 Token BI 登录窗口，完成登录后会自动同步额度。"),
    }


@management_router.post("/account-session/logout")
def logout_account_session(request: Request, account_id: Optional[str] = None) -> dict:
    container = request.app.state.container
    account = container.account_service.preferred_account(account_id)
    # 只解除本工具的接入；不清理 WebKit/Chrome Cookie 或外部授权文件。
    container.usage_sync_coordinator.disconnect()
    container.web_session_service.close_session()
    container.account_service.clear_accounts()
    if account is None:
        return {
            "action": "logout",
            "account_id": None,
            "next_button_label": "登录账号",
            "message": "已暂停 Token BI 账号接入，本机 Codex 登录态保持不变。",
        }

    return {
        "action": "logout",
        "account_id": account.account_id,
        "next_button_label": "登录账号",
        "message": (
            "已解除 Token BI 账号接入授权。"
            "Codex、CLI 和网页的登录状态保持不变。"
            "自动读取已暂停，点击登录账号后恢复接入。"
        ),
    }


@management_router.post("/accounts/{account_id}/minimize-worker")
def minimize_account_worker(request: Request, account_id: str) -> dict:
    container = request.app.state.container
    account = container.account_service.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    minimized = container.web_session_service.minimize_session(account_id)
    return {"account_id": account_id, "minimized": minimized}


@management_router.get("/diagnostics")
def diagnostics(request: Request) -> dict:
    container = request.app.state.container
    agy = container.antigravity_sync_coordinator.get_snapshot()
    web_available = container.web_session_service.available()
    connector_names = {connector.name for connector in container.usage_connector_manager.connectors}
    oauth_connector = next(
        (connector for connector in container.usage_connector_manager.connectors if connector.name == "codex_oauth"),
        None,
    )
    codex_auth_available = bool(
        oauth_connector is not None
        and hasattr(oauth_connector, "auth_available")
        and oauth_connector.auth_available()
    )
    codex_cli_available = any(
        connector.name == "codex_cli_rpc" and connector.cli_available()
        for connector in container.usage_connector_manager.connectors
    )
    last_connector_error = "No connector errors recorded."
    if container.usage_connector_manager.last_connector_errors:
        last_connector_error = "；".join(
            f"{item['connector_name']} {item['error_type']}"
            for item in container.usage_connector_manager.last_connector_errors
        )
    items = [
        {
            "code": "service_ready",
            "title": "服务状态",
            "severity": "ok",
            "next_step": "如果副屏打不开看板，请确认控制台里显示的实际端口，并重新扫码。",
        },
        {
            "code": "webview_available",
            "title": "原生登录窗口",
            "severity": "ok" if web_available else "warning",
            "next_step": "网页登录使用系统 WKWebView，无需安装 Chrome。组件缺失时请重新安装 Token BI。",
        },
        {
            "code": "login_required",
            "title": "账号登录态",
            "severity": "info",
            "next_step": "看到登录态失效或真人验证未完成时，点击控制台的“登录账号”重新拉起专用窗口。",
        },
        {
            "code": "network_reachable",
            "title": "副屏连接",
            "severity": "info",
            "next_step": "副屏设备需和 Mac 位于同一局域网；如果 .local 不可达，请改用局域网 IP 入口。",
        },
        {
            "code": "codex_auth_available",
            "title": "Codex 本机登录态",
            "severity": "ok" if codex_auth_available else "warning",
            "next_step": "未检测到可用本机登录态时，请在 Codex App 或 Codex CLI 完成一次登录授权。",
        },
        {
            "code": "codex_cli_available",
            "title": "Codex CLI 能力",
            "severity": "ok" if codex_cli_available else "warning",
            "next_step": "未检测到 Codex CLI 时，Token BI 会跳过 CLI RPC 并尝试下一条数据源。",
        },
        {
            "code": "antigravity_cli_available",
            "title": "Antigravity CLI",
            "severity": "ok" if agy.availability == "available" else (
                "info" if agy.availability in {"disabled", "detecting", "not_installed"} else "warning"
            ),
            "availability": agy.availability,
            "cli_version": agy.cli_version,
            "next_step": "如需查看额度，请安装 agy 1.5.22 或更高版本，使用 Google OAuth 登录后重新检测。",
        },
        {
            "code": "oauth_connector_ready",
            "title": "OAuth 数据源",
            "severity": "ok"
            if "codex_oauth" in connector_names and codex_auth_available
            else "warning",
            "next_step": "OAuth 数据源是常规刷新首选链路，不会打开登录网页。",
        },
        {
            "code": "cli_rpc_connector_ready",
            "title": "CLI RPC 数据源",
            "severity": "ok"
            if "codex_cli_rpc" in connector_names and codex_cli_available
            else "warning",
            "next_step": "OAuth 不可用时将尝试读取 Codex app-server rate limit 数据。",
        },
        {
            "code": "web_session_available",
            "title": "Web Session 兜底",
            "severity": "info" if "wkwebview" in connector_names else "warning",
            "next_step": "仅当前两条主链路不可用时，才尝试同账号 WKWebView 会话。",
        },
        {
            "code": "last_connector_error",
            "title": "最近数据源降级",
            "severity": "info",
            "next_step": last_connector_error,
        },
    ]
    return {"items": items}


@management_router.post("/providers/antigravity/settings")
def antigravity_settings(request: Request, body: AntigravitySettings) -> dict:
    coordinator = request.app.state.container.antigravity_sync_coordinator
    try:
        snapshot = coordinator.update_preferences(body.enabled, body.refresh_mode)
    except OSError:
        raise HTTPException(status_code=500, detail="无法保存 Antigravity 设置。") from None
    return {
        "ok": True,
        "provider_prefs": coordinator.preferences(),
        "provider": snapshot.model_dump(mode="json", include=_PROVIDER),
    }


@management_router.post("/providers/antigravity/redetect")
def antigravity_redetect(request: Request) -> dict:
    snapshot = request.app.state.container.antigravity_sync_coordinator.redetect()
    detected = snapshot.availability == "available"
    synced = detected and snapshot.state == PageState.READY and any(g.metrics for g in snapshot.groups)
    if not snapshot.enabled:
        msg = "Antigravity 已关闭，请先开启后再检测。"
    elif synced:
        msg = "已检测到 Antigravity CLI 并同步最新额度。"
    elif detected:
        msg = snapshot.message or "已检测到 Antigravity CLI（保留退避/上次记录）。"
    else:
        msg = snapshot.message or "未检测到可用的 Antigravity CLI。"
    return {
        "ok": detected,
        "detected": detected,
        "synced": synced,
        "message": msg,
        "provider": snapshot.model_dump(mode="json", include=_PROVIDER),
    }


@management_router.post("/providers/antigravity/login")
def antigravity_login(request: Request) -> dict:
    started = request.app.state.container.antigravity_sync_coordinator.trigger_login()
    return {
        "ok": started,
        "message": "已启动 Antigravity 登录，完成后将自动同步。" if started else "未能启动登录，请检查 CLI 或等待当前登录完成。",
    }


@public_router.post("/dashboard/refresh")
def refresh_dashboard(request: Request, account_id: Optional[str] = None, async_mode: bool = False) -> dict:
    container = request.app.state.container
    agy = container.antigravity_sync_coordinator
    if async_mode:
        requests = {}
        for name, trigger in (
            ("codex", lambda: container.usage_sync_coordinator.trigger_refresh(account_id)),
            ("antigravity", agy.trigger_refresh),
        ):
            try:
                requests[name] = RefreshRequest.model_validate(trigger()).model_dump()
            except Exception:
                requests[name] = refresh_request("unavailable")
        result = _public_dashboard(container.get_aggregated_dashboard(account_id=account_id))
        result["refresh_requests"] = requests
        return result

    previous = agy.get_snapshot().summary.last_success_at
    failures = set()
    # Let both coordinators join their respective in-flight jobs independently.
    pending = _REFRESH_POOL.submit(agy.refresh)
    try:
        container.usage_sync_coordinator.refresh(account_id=account_id)
    except Exception:
        failures.add("codex")
    try:
        pending.result()
    except Exception:
        failures.add("antigravity")
    payload = container.get_aggregated_dashboard(account_id=account_id)
    result = _public_dashboard(payload)
    summaries = {}
    for name, provider in result["providers"].items():
        ok = (name not in failures and provider["state"] == PageState.READY.value
              and any(group["metrics"] for group in provider["groups"]))
        summaries[name] = {
            "ok": ok, "state": provider["state"], "availability": provider["availability"],
            "message": provider["message"] if name not in failures else "本次同步失败。",
            "cached": bool(ok and name == "antigravity" and previous == payload.providers[name].summary.last_success_at),
        }
    result["refresh_results"] = summaries
    return result


router.include_router(public_router)
router.include_router(management_router)
