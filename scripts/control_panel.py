from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from typing import Optional
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request

from app.app_paths import resolve_app_data_dir, resolve_project_root
from app.process_lifecycle import stop_owned_process, owns_dev_service
from app.http_access import allows_local_management
from app.local_http import LocalHTTPServer as ThreadingHTTPServer, open_local_url
from app.process_logging import capture_process_output, open_process_log
from app.services.local_json_store import write_private_json
import psutil


def _command_stdout(command: list[str]) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


def _system_local_hostname() -> str:
    hostname = _command_stdout(["scutil", "--get", "LocalHostName"])
    return hostname or socket.gethostname().split(".")[0]


PROJECT_ROOT = resolve_project_root()
APP_DATA_DIR = resolve_app_data_dir()
RUNTIME_DIR = APP_DATA_DIR / "runtime"
LOG_DIR = RUNTIME_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_MAIN_PORT = int(os.getenv("TOKEN_BI_PORT", "8787"))
MAX_MAIN_PORT = int(os.getenv("TOKEN_BI_PORT_MAX", "8877"))
CONTROL_HOST = os.getenv("TOKEN_BI_CONTROL_HOST", "127.0.0.1")
CONTROL_PORT = int(os.getenv("TOKEN_BI_CONTROL_PORT", "8790"))
MAIN_SERVICE_MARKER = "token-bi-main-service"
MAIN_SERVER_START_TIMEOUT_SECONDS = 30
DASHBOARD_URL_CACHE_TTL_SECONDS = 5
PID_FILE = RUNTIME_DIR / "token_bi.pid"
RUNTIME_STATE_FILE = RUNTIME_DIR / "token_bi_runtime.json"
LOCAL_HOSTNAME = socket.gethostname().split(".")[0]
_dashboard_url_cache: tuple[float, int, dict[str, str]] | None = None
_runtime_port_cache: tuple[Path, tuple[int, ...], int] | None = None
_server_log_thread: threading.Thread | None = None

ACCOUNTS_FILE = APP_DATA_DIR / "config" / "accounts.json"


def _read_accounts() -> list[dict]:
    if not ACCOUNTS_FILE.exists():
        return []
    try:
        payload = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    if not isinstance(payload, dict) or not payload.get("access_enabled", True):
        return []
    accounts = payload.get("accounts", [])
    return [item for item in accounts if isinstance(item, dict)] if isinstance(accounts, list) else []


def _preferred_account() -> dict | None:
    accounts = _read_accounts()
    if not accounts:
        return None
    active = [item for item in accounts if item.get("status") == "active"]
    if active:
        return active[0]
    return accounts[0]


def _main_visible_accounts() -> list[dict]:
    payload = _main_api_request("GET", "/api/v1/accounts", timeout=5)
    items = payload.get("items") or []
    return [item for item in items if item.get("account_id")]


def _main_runtime_status(viewer: Optional[str] = None, swr: bool = False) -> dict:
    params = {}
    if viewer in {"panel", "dashboard"}:
        params["viewer"] = viewer
    if swr:
        params["swr"] = "1"
    query = "?" + urlencode(params) if params else ""
    payload = _main_api_request("GET", "/api/v1/runtime-status" + query, timeout=5)
    if payload.get("service") != MAIN_SERVICE_MARKER:
        raise RuntimeError("Token BI main service identity check failed.")
    return payload


def _status_account(running: bool, runtime_status: dict | None = None) -> dict | None:
    if runtime_status is not None and "account" in runtime_status:
        return runtime_status["account"]
    if running:
        runtime_account = (runtime_status or {}).get("account")
        if runtime_account:
            return runtime_account
        try:
            accounts = _main_visible_accounts()
        except RuntimeError:
            accounts = []
        if accounts:
            active_accounts = [account for account in accounts if account.get("status") == "active"]
            return (active_accounts or accounts)[0]
    return _preferred_account()


def _read_runtime_state() -> dict:
    if not RUNTIME_STATE_FILE.exists():
        return {}
    try:
        state = json.loads(RUNTIME_STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (ValueError, OSError):
        return {}


def _write_runtime_state(port: int, pid: int | str | None) -> None:
    global _runtime_port_cache
    write_private_json(RUNTIME_STATE_FILE, {"port": port, "pid": str(pid or "")})
    _runtime_port_cache = None
    _invalidate_dashboard_url_cache()


def _clear_runtime_state() -> None:
    global _runtime_port_cache
    RUNTIME_STATE_FILE.unlink(missing_ok=True)
    _runtime_port_cache = None
    _invalidate_dashboard_url_cache()


def _current_main_port() -> int:
    global _runtime_port_cache
    path = RUNTIME_STATE_FILE
    try:
        st = path.stat()
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        _runtime_port_cache = None
        return DEFAULT_MAIN_PORT
    cached = _runtime_port_cache
    if cached is not None and cached[0] == path and cached[1] == sig:
        return cached[2]
    port = _read_runtime_state().get("port")
    if isinstance(port, str) and len(port) <= 5 and port.isascii() and port.isdigit():
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        # A transient read error can leave the file signature unchanged.
        return DEFAULT_MAIN_PORT
    _runtime_port_cache = (path, sig, port)
    return port


def _cleanup_stale_runtime_state() -> None:
    if PID_FILE.exists():
        pid = PID_FILE.read_text(encoding="utf-8").strip()
        process_identity = _pid_is_token_bi_main(pid) if pid and _pid_alive(pid) else False
        if process_identity is not False:
            return
        PID_FILE.unlink(missing_ok=True)
        _clear_runtime_state()
        return

    state = _read_runtime_state()
    pid = str(state.get("pid") or "").strip()
    if pid and not _pid_alive(pid):
        _clear_runtime_state()


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return False

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def _select_main_port(start_port: int = DEFAULT_MAIN_PORT, max_port: int = MAX_MAIN_PORT) -> int:
    for port in range(start_port, max_port + 1):
        if _port_available(port):
            return port
    raise RuntimeError(f"没有可用端口：{start_port}-{max_port} 都被占用。")


def _main_server_running() -> tuple[bool, str | None]:
    pid = None
    if PID_FILE.exists():
        pid = PID_FILE.read_text(encoding="utf-8").strip() or None
        if pid and _pid_alive(pid):
            process_identity = _pid_is_token_bi_main(pid)
            if process_identity is not False:
                return True, pid
        PID_FILE.unlink(missing_ok=True)
        _clear_runtime_state()

    return False, None


def _pid_alive(pid: str) -> bool:
    try:
        pid_int = int(pid)
    except ValueError:
        return False

    if pid_int <= 0:
        return False

    try:
        waited_pid, _ = os.waitpid(pid_int, os.WNOHANG)
        if waited_pid == pid_int:
            return False
    except ChildProcessError:
        # 控制台重启后主服务可能已不是当前进程的直接子进程。
        pass
    except OSError:
        return False

    try:
        return psutil.Process(pid_int).status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    except psutil.AccessDenied:
        # 存在但状态不可读，后续所有权检查仍负责限制停止操作。
        return True
    except (psutil.Error, OSError):
        return False


def _pid_is_token_bi_main(pid: str) -> bool | None:
    try:
        process = psutil.Process(int(pid))
        args = process.cmdline()
        if process.uids().real != os.getuid():
            return False
        if getattr(sys, "frozen", False):
            return (len(args) > 1 and args[1] == "main-server"
                    and Path(process.exe()).resolve() == Path(_backend_command([])[0]).resolve())
        return owns_dev_service(process, PROJECT_ROOT, "main")
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError, ValueError):
        return None


def _backend_command(args: list[str]) -> list[str]:
    if getattr(sys, "frozen", False):
        override = os.getenv("TOKEN_BI_MAIN_BACKEND_BIN")
        backend_path = (
            Path(override)
            if override
            else Path(sys.executable).with_name("token-bi-backend")
        )
        return [str(backend_path), *args]
    return [sys.executable, "-m", "app.cli", *args]


def _stop_pid(pid: str) -> bool:
    try:
        pid_int = int(pid)
    except ValueError:
        return False
    if not _pid_alive(pid):
        return False
    if _pid_is_token_bi_main(pid) is not True:
        return False

    return stop_owned_process(pid_int, lambda process: _pid_is_token_bi_main(str(process.pid)) is True)


def _default_route_interface() -> str:
    route_output = _command_stdout(["route", "-n", "get", "default"])
    for line in route_output.splitlines():
        key, separator, value = line.strip().partition(":")
        if separator and key == "interface":
            return value.strip()
    return ""


def _interface_ipv4(interface: str) -> str:
    if not interface:
        return ""
    candidate = _command_stdout(["ipconfig", "getifaddr", interface])
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return ""
    if (
        address.version != 4
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
    ):
        return ""
    return str(address)


def _current_lan_ipv4() -> str:
    interfaces = [_default_route_interface(), "en0", "en1"]
    for interface in dict.fromkeys(item for item in interfaces if item):
        if address := _interface_ipv4(interface):
            return address
    return ""


def _invalidate_dashboard_url_cache() -> None:
    global _dashboard_url_cache
    _dashboard_url_cache = None


def _refresh_local_hostname_bg() -> None:
    global LOCAL_HOSTNAME
    resolved = _system_local_hostname()
    if resolved and resolved != LOCAL_HOSTNAME:
        LOCAL_HOSTNAME = resolved
        _invalidate_dashboard_url_cache()


threading.Thread(target=_refresh_local_hostname_bg, name="token-bi-hostname", daemon=True).start()


def _dashboard_urls(force_refresh: bool = False) -> dict[str, str]:
    global _dashboard_url_cache

    now = time.monotonic()
    port = _current_main_port()
    cached = _dashboard_url_cache
    if not force_refresh and cached is not None:
        cached_at, cached_port, cached_urls = cached
        if cached_port == port and now - cached_at < DASHBOARD_URL_CACHE_TTL_SECONDS:
            return dict(cached_urls)

    base = {
        "local": f"http://127.0.0.1:{port}/dashboard",
        "fixed": f"http://{LOCAL_HOSTNAME}.local:{port}/dashboard" if LOCAL_HOSTNAME else "",
    }
    wifi_ip = _current_lan_ipv4()
    base["lan"] = f"http://{wifi_ip}:{port}/dashboard" if wifi_ip else ""
    _dashboard_url_cache = (now, port, dict(base))
    return base


@lru_cache(maxsize=16)
def _qrcode_svg(url: str) -> str:
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError as exc:
        raise RuntimeError("Missing qrcode dependency. Run ./.venv/bin/pip install -r requirements.txt") from exc

    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    raw = image.to_string()
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return raw


_main_start_lock = threading.Lock()
_shutdown_requested = threading.Event()


def _start_main_server_process() -> tuple[bool, str]:
    # App 自动启动和登录重试可以同时到达，只允许创建一个主服务。
    with _main_start_lock:
        return _start_main_server_locked()


def _start_main_server_locked() -> tuple[bool, str]:
    global _server_log_thread
    if _shutdown_requested.is_set():
        return False, "Token BI 正在退出，无法启动服务。"
    running, pid = _main_server_running()
    if running:
        try:
            health = _main_api_request("GET", "/api/v1/health", timeout=3)
        except RuntimeError:
            health = {}
        if health.get("ok") and health.get("service") == MAIN_SERVICE_MARKER and str(health.get("pid")) == pid:
            return True, f"Token BI is already running · PID {pid or '--'} · Port {_current_main_port()}"
        ok, message = _stop_main_server_locked()
        if not ok:
            return False, message

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        port = _select_main_port(DEFAULT_MAIN_PORT, MAX_MAIN_PORT)
    except RuntimeError as exc:
        return False, str(exc)

    env = os.environ.copy()
    env["TOKEN_BI_HOST"] = os.getenv("TOKEN_BI_HOST", "0.0.0.0")
    env["TOKEN_BI_PORT"] = str(port)
    env["TOKEN_BI_APP_DATA_DIR"] = str(APP_DATA_DIR)
    if getattr(sys, "frozen", False):
        # 主服务是 one-file sidecar 的独立实例，不能复用控制台临时解压目录。
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    command = _backend_command(
        [
            "main-server",
            "--host",
            env["TOKEN_BI_HOST"],
            "--port",
            str(port),
        ]
    )

    if _server_log_thread is not None:
        _server_log_thread.join(timeout=1)
        if _server_log_thread.is_alive():
            return False, "上次运行日志尚未收尾，请稍后重试。"
    log_handler = None
    try:
        log_handler = open_process_log(LOG_DIR / "server.log")
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        _server_log_thread = capture_process_output(process.stdout, log_handler)
    except OSError as exc:
        if log_handler is not None:
            log_handler.close()
        return False, str(exc)

    PID_FILE.write_text(str(process.pid), encoding="utf-8")
    _write_runtime_state(port=port, pid=process.pid)
    if not _wait_for_main_server(port=port):
        stopped, message = _stop_main_server_locked()
        if not stopped:
            return False, f"主服务启动超时；{message}"
        return False, "Token BI start command completed, but the API did not become ready in time."
    return True, f"Token BI started · PID {process.pid} · Port {port}"


def _stop_main_server_process() -> tuple[bool, str]:
    # 等待在途启动写入 PID，避免刚打开便退出时留下无人管理的主服务。
    with _main_start_lock:
        return _stop_main_server_locked()


def _stop_main_server_locked() -> tuple[bool, str]:
    stopped = False
    messages = []
    had_runtime = PID_FILE.exists() or RUNTIME_STATE_FILE.exists()
    if PID_FILE.exists():
        existing_pid = PID_FILE.read_text(encoding="utf-8").strip()
        if existing_pid and _pid_alive(existing_pid):
            if not _stop_pid(existing_pid):
                return False, f"Token BI 主服务无法停止（PID {existing_pid}）。"
            stopped = True
            messages.append(f"Token BI stopped (PID {existing_pid}).")
    if had_runtime and not _port_available(_current_main_port()):
        return False, "主服务端口仍被占用，未确认完全停止；请检查后重试。"
    if _server_log_thread is not None:
        _server_log_thread.join(timeout=1)
    PID_FILE.unlink(missing_ok=True)
    if stopped:
        _clear_runtime_state()
        return True, " ".join(dict.fromkeys(messages))
    _clear_runtime_state()
    return True, "Token BI is not running."


def _main_api_url(path: str, port: int | None = None) -> str:
    return f"http://127.0.0.1:{port or _current_main_port()}{path}"


def _main_api_request(
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: int = 30,
    port: int | None = None,
) -> dict:
    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(
        _main_api_url(path, port=port),
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with open_local_url(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict):
                raise ValueError("Main service response must be a JSON object.")
            return payload
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(raw or f"Main service returned HTTP {exc.code}.") from exc
    except (URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"Unable to reach Token BI service: {exc}") from exc


def _wait_for_main_server(
    timeout_seconds: int = MAIN_SERVER_START_TIMEOUT_SECONDS,
    port: int | None = None,
) -> bool:
    started = time.monotonic()
    deadline = started + timeout_seconds
    while time.monotonic() < deadline:
        running, pid = _main_server_running()
        if running:
            try:
                payload = _main_api_request("GET", "/api/v1/health", timeout=3, port=port)
                if (
                    payload.get("ok")
                    and payload.get("service") == MAIN_SERVICE_MARKER
                    and (not pid or str(payload.get("pid")) == pid)
                ):
                    return True
            except RuntimeError:
                pass
        elapsed = time.monotonic() - started
        interval = 0.025 if elapsed < 1.0 else (0.05 if elapsed < 3.0 else 0.15)
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    return False


def _login_account_flow() -> dict:
    ok, message = _start_main_server_process()
    if not ok:
        return {"ok": False, "message": message}

    try:
        payload = _main_api_request("POST", "/api/v1/account-session/login", payload={}, timeout=80)
    except RuntimeError as exc:
        return _error_payload("login_required", details=str(exc))

    return {
        "ok": payload.get("ok", True),
        "message": payload.get("message")
        or "已打开 Token BI 原生登录窗口，完成登录后自动同步额度。",
        "account": payload.get("account"),
        "session": payload.get("session"),
        "action": payload.get("action", "login"),
    }


def _logout_account_flow() -> dict:
    ok, message = _start_main_server_process()
    if not ok:
        return _error_payload("service_stopped", details=message)

    account = _preferred_account()
    account_id = account.get("account_id") if account else None
    path = "/api/v1/account-session/logout"
    if account_id:
        path = f"{path}?account_id={account_id}"
    try:
        payload = _main_api_request("POST", path, payload={})
    except RuntimeError as exc:
        return _error_payload("worker_lost", details=str(exc))

    return {
        "ok": True,
        "message": payload.get("message") or "已退出账号。",
        "account_id": payload.get("account_id"),
        "action": "logout",
    }


def _refresh_live_accounts(async_mode: bool = False) -> dict:
    running, _ = _main_server_running()
    if not running:
        return {"ok": False, "message": "Token BI is not running. Start it first."}

    # The coordinator owns the current account and source priority, not saved records.
    try:
        path = "/api/v1/dashboard/refresh" + ("?async_mode=1" if async_mode else "")
        timeout = 5 if async_mode else 50
        # A timed-out POST may still be running on an older server. Never resend it.
        payload = _main_api_request("POST", path, payload={}, timeout=timeout)
    except RuntimeError as exc:
        return {"ok": False, "message": str(exc), "results": []}
    if async_mode and isinstance(payload.get("refresh_requests"), dict):
        dashboard = dict(payload)
        requests = dashboard.pop("refresh_requests")
        return {"ok": True, "async_mode": True, "refresh_requests": requests, "dashboard": dashboard}
    account = payload.get("account") or {}
    summary = payload.get("summary") or {}
    result = {
        "provider_id": "codex",
        "account_id": account.get("account_id"),
        "state": payload.get("state"),
        "masked_email": account.get("masked_email"),
        "source_type": summary.get("source_type"),
        "source_detail": summary.get("source_detail"),
        "connector_name": summary.get("connector_name"),
        "message": payload.get("message"),
    }
    if async_mode:
        fallback = _legacy_async_refresh_result(payload, result)
        if fallback is not None:
            return fallback

    ready = payload.get("state") == "ready" and bool(payload.get("metrics"))
    summaries = payload.get("refresh_results") or {}
    codex = summaries.get("codex") or {}
    agy = summaries.get("antigravity") or {}
    ready = ready and codex.get("ok", True)
    if agy and agy.get("availability") not in {"disabled", "not_installed"}:
        results = [{**result, **codex}, {"provider_id": "antigravity", **agy}]
        messages = []
        for label, outcome, ok in (("Codex", codex, ready), ("Antigravity", agy, agy.get("ok"))):
            if outcome.get("availability") == "disabled":
                continue
            if ok:
                detail = "使用最近缓存" if outcome.get("cached") else "已刷新"
            else:
                detail = outcome.get("message") or "同步失败"
            messages.append(detail if label in detail else f"{label} {detail}")
        return {"ok": ready or bool(agy.get("ok")), "message": "；".join(messages), "results": results}
    message = (
        f"状态已刷新，已获取 usage：{account.get('masked_email') or 'Codex 本机账号'}。"
        f"数据源：{summary.get('source_type') or 'unknown'}"
        if ready else payload.get("message") or "本次同步未成功，将自动重试。"
    )
    return {"ok": ready, "message": message, "results": [result]}


def _legacy_async_refresh_result(payload: dict, result: dict) -> dict | None:
    """Read explicit outcomes when an older server ignored async_mode."""
    if payload.get("ok") is False:
        return {"ok": False, "message": payload.get("message") or "本次同步失败。", "results": []}
    if payload.get("cached"):
        return {"ok": False, "message": "正在显示最近缓存。", "results": [{**result, "cached": True}]}

    # Keep explicit per-source outcomes, including a lone failure or cached result.
    summaries = payload.get("refresh_results") or {}
    reports = [{"provider_id": name, **item} for name, item in summaries.items()] or payload.get("results")
    if reports:
        results, messages = [], []
        updated = False
        for item in reports:
            name = item.get("provider_id", "codex")
            label = "Antigravity" if name == "antigravity" else "Codex"
            results.append({**result, **item} if name == "codex" else item)
            if item.get("enabled") is False or item.get("availability") in {"disabled", "not_installed"}:
                continue
            if item.get("ok") is False or item.get("state", "ready") != "ready":
                detail = item.get("message") or "同步失败"
            elif item.get("cached"):
                detail = "使用最近缓存"
            elif item.get("ok") or item.get("state") == "ready":
                detail = "已刷新"
                updated = True
            else:
                detail = "同步失败"
            messages.append(detail if label in detail else f"{label} {detail}")
        return {"ok": updated, "message": "；".join(messages) or "暂无可用数据源", "results": results}
    return None


def _open_url(url: str) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["open", url],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return 1, str(exc)
    output = (result.stdout + result.stderr).strip()
    return result.returncode, output or f"Opened {url}"


def _tail_log(lines: int = 20) -> str:
    log_file = LOG_DIR / "server.log"
    if lines <= 0:
        return ""
    try:
        # 状态轮询只读末尾 64 KiB，避免常驻日志增长拖慢控制台。
        with log_file.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - 65536))
            content = handle.read(65536).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "No server log yet."
    return "\n".join(content[-lines:]) if content else "No server log yet."


ERROR_COPIES = {
    "service_stopped": (
        "服务未启动",
        "请点击“启动 Token BI”。如果端口被占用，Token BI 会自动切换到下一个可用端口。",
    ),
    "login_required": (
        "需要登录账号",
        "请点击“登录账号”，在 Token BI 原生窗口完成同一账号登录和真人验证。",
    ),
    "worker_lost": (
        "登录窗口已关闭或失联",
        "请点击“登录账号”重新拉起专用窗口，登录后再点击“刷新状态”。",
    ),
    "usage_page_changed": (
        "Usage 页面结构可能变化",
        "请点击“打开看板”跳到官方 usage 页面核对；如果官方页面正常，请更新 Token BI。",
    ),
    "network_unreachable": (
        "副屏无法访问 Mac",
        "请确认副屏设备和 Mac 在同一 Wi-Fi，关闭路由器客户端隔离，并检查 Mac 防火墙。",
    ),
}


def _error_payload(code: str, details: str | None = None) -> dict:
    title, next_step = ERROR_COPIES.get(
        code,
        ("出现未知问题", "请刷新状态；如果仍失败，查看运行日志中的最近错误。"),
    )
    message = f"{title}。{next_step}"
    if details:
        message = f"{message}（{details}）"
    return {
        "ok": False,
        "code": code,
        "title": title,
        "next_step": next_step,
        "message": message,
    }


def _status_payload(*, include_details: bool = True, viewer: Optional[str] = None, swr: bool = False) -> dict:
    running, pid = _main_server_running()
    runtime_status = {}
    health_error = None
    if running:
        try:
            runtime_status = _main_runtime_status(viewer, swr) if viewer or swr else _main_runtime_status()
        except RuntimeError:
            health_error = "主服务进程存在，但状态接口未响应；请点击重试以恢复本地服务。"
            runtime_status = {"account": _preferred_account()}
    healthy = running and runtime_status.get("service") == MAIN_SERVICE_MARKER
    account = _status_account(running, runtime_status)
    payload = {
        "running": running,
        "healthy": healthy,
        "health_error": health_error,
        "access_enabled": runtime_status.get("access_enabled", True),
        "pid": pid,
        "port": _current_main_port(),
        "control_port": CONTROL_PORT,
        "hostname": LOCAL_HOSTNAME,
        "packaged": bool(getattr(sys, "frozen", False)),
        "app_data_dir": str(APP_DATA_DIR),
        "usage": runtime_status.get("usage"),
        "dashboard": runtime_status.get("dashboard"),
        "provider_prefs": runtime_status.get("provider_prefs"),
        "account": {
            "masked_email": account.get("masked_email"),
            "status": account.get("status"),
            "account_id": account.get("account_id"),
        }
        if account
        else None,
    }
    if include_details:
        payload.update(urls=_dashboard_urls(), log_tail=_tail_log())
    return payload


def _tray_status_payload() -> dict:
    """Minimal tray-only snapshot (never includes unverified history, logs, or URLs)."""
    running, _ = _main_server_running()
    runtime_status = {}
    if running:
        try:
            runtime_status = _main_runtime_status()
        except RuntimeError:
            runtime_status = {}
    healthy = running and runtime_status.get("service") == MAIN_SERVICE_MARKER
    if not healthy:
        return {"healthy": False, "access_enabled": False, "syncing": False, "dashboard": None}
    dashboard = runtime_status.get("dashboard") or {}
    providers = dashboard.get("providers") or {}
    codex_p = providers.get("codex") or {}
    agy_p = providers.get("antigravity") or {}
    syncing = bool(codex_p.get("syncing") or agy_p.get("syncing"))
    slim_agy = None
    if agy_p and agy_p.get("enabled") is not False and agy_p.get("availability") == "available" and not agy_p.get("unverified_preview"):
        gemini_groups = [
            {
                "group_id": "gemini",
                "metrics": [
                    {"metric_type": m.get("metric_type"), "remaining_pct": m.get("remaining_pct")}
                    for m in (g.get("metrics") or [])
                    if isinstance(m, dict)
                ],
            }
            for g in (agy_p.get("groups") or [])
            if isinstance(g, dict) and g.get("group_id") == "gemini"
        ]
        slim_agy = {
            "enabled": True,
            "availability": "available",
            "state": agy_p.get("state"),
            "unverified_preview": False,
            "groups": gemini_groups,
        }
    account = dashboard.get("account")
    visible_states = {"ready", "stale", "rate_limited"}
    show_codex = (
        runtime_status.get("access_enabled") is True
        and isinstance(account, dict) and account.get("status") == "active"
        and dashboard.get("state") in visible_states
        and codex_p.get("state", dashboard["state"]) in visible_states
        and codex_p.get("enabled", True) and codex_p.get("availability", "available") == "available"
        and not codex_p.get("unverified_preview")
    )
    slim_metrics = [
        {
            "metric_type": m.get("metric_type"),
            "remaining_pct": m.get("remaining_pct"),
            "window_minutes": m.get("window_minutes"),
            "window_seconds": m.get("window_seconds"),
        }
        for m in (dashboard.get("metrics") or [])
        if isinstance(m, dict)
    ] if show_codex else []
    return {
        "healthy": True,
        "access_enabled": runtime_status.get("access_enabled", True),
        "syncing": syncing,
        "dashboard": {
            "account": {"status": account.get("status")} if isinstance(account, dict) else None,
            "state": dashboard.get("state"),
            "metrics": slim_metrics,
            "providers": {"antigravity": slim_agy} if slim_agy is not None else {},
        },
    }


def _etag_matches(header_value: str | None, etag: str) -> bool:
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


def _app_health_payload() -> dict:
    _cleanup_stale_runtime_state()
    running, pid = _main_server_running()
    return {
        "ok": True,
        "service": "token-bi-control-panel",
        "control_port": CONTROL_PORT,
        "main_port": _current_main_port(),
        "pid": pid or "",
        "main_running": running,
        "app_data_dir": str(APP_DATA_DIR),
        "packaged": bool(getattr(sys, "frozen", False)),
    }


class ControlPanelHandler(BaseHTTPRequestHandler):
    def _allow_request(self) -> bool:
        try:
            host = urlparse("http://" + self.headers.get("Host", "")).hostname or ""
        except ValueError:
            host = ""
        if allows_local_management(self.client_address[0], host, self.headers.get("Origin")):
            return True
        self.send_error(HTTPStatus.FORBIDDEN, "Local console requests only")
        return False

    def do_GET(self) -> None:
        if not self._allow_request():
            return
        parsed = urlparse(self.path)
        if parsed.path in {"/api/status", "/api/usage-status"}:
            query = parse_qs(parsed.query)
            self._send_json(_status_payload(
                include_details=parsed.path == "/api/status",
                viewer=query.get("viewer", [None])[0],
                swr=query.get("swr", [""])[0].lower() in {"1", "true", "yes"},
            ))
            return
        if parsed.path == "/api/tray-status":
            payload = _tray_status_payload()
            content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
            etag = f'"{hashlib.sha256(content).hexdigest()[:24]}"'
            if _etag_matches(self.headers.get("If-None-Match"), etag):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/api/app/health":
            self._send_json(_app_health_payload())
            return
        if parsed.path == "/api/pairing":
            kind = parse_qs(parsed.query).get("kind", ["lan"])[0]
            # Always bypass URL cache read on pairing so concurrent requests cannot backfill a stale IP;
            # SVG generation stays LRU-cached by exact URL.
            urls = _dashboard_urls(force_refresh=True)
            target = urls.get(kind) if kind in {"lan", "fixed"} else None
            if not target:
                self._send_json({"ok": False, "message": "当前入口不可用，请检查 Mac 网络连接。"})
                return
            try:
                self._send_json({"ok": True, "url": target, "svg": _qrcode_svg(target)})
            except RuntimeError as exc:
                self._send_json({"ok": False, "message": str(exc)})
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        if not self._allow_request():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/start":
            ok, message = _start_main_server_process()
            self._send_json({"ok": ok, "message": message})
            return
        if parsed.path == "/api/open-url":
            kind = parse_qs(parsed.query).get("kind", [""])[0]
            urls = _dashboard_urls()
            target = urls.get(kind) or ""
            if not target:
                self._send_json({"ok": False, "message": "入口不可用。"})
                return
            code, output = _open_url(target)
            self._send_json({"ok": code == 0, "message": output, "url": target})
            return
        if parsed.path == "/api/add-account":
            self._send_json(_login_account_flow())
            return
        if parsed.path == "/api/logout":
            self._send_json(_logout_account_flow())
            return
        if parsed.path == "/api/refresh-status":
            _invalidate_dashboard_url_cache()
            async_mode = parse_qs(parsed.query).get("async_mode", [""])[0].lower() in {"1", "true", "yes"}
            self._send_json(_refresh_live_accounts(async_mode=True) if async_mode else _refresh_live_accounts())
            return
        if parsed.path in {"/api/antigravity/settings", "/api/antigravity/redetect", "/api/antigravity/login"}:
            self._antigravity_action(parsed.path.rsplit("/", 1)[1])
            return
        if parsed.path == "/api/app/shutdown":
            expected_pid = self.headers.get("X-Token-BI-Control-Pid")
            if expected_pid is not None and expected_pid != str(os.getpid()):
                self._send_json({"ok": False, "message": "控制服务实例已变化，拒绝停止其他实例。"})
                return
            _shutdown_requested.set()
            try:
                ok, message = _stop_main_server_process()
            except (OSError, RuntimeError) as exc:
                ok, message = False, f"停止后台失败：{exc}"
            if ok:
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                _shutdown_requested.clear()
            self._send_json({"ok": ok, "message": message or "Token BI app services stopped."})
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def _antigravity_action(self, action: str) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._send_json({"ok": False, "message": "Antigravity 请求格式无效。"})
            return
        try:
            result = _main_api_request("POST", f"/api/v1/providers/antigravity/{action}", payload=body, timeout=65)
        except RuntimeError:
            result = {"ok": False, "message": "Antigravity 操作失败，请检查主服务与设置。"}
        self._send_json(result)

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _send_json(self, payload: dict) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)


def main() -> None:
    server = ThreadingHTTPServer((CONTROL_HOST, CONTROL_PORT), ControlPanelHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
