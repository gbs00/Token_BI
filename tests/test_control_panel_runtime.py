from __future__ import annotations

import socket
import io
import os
import pytest
import subprocess
import sys
import threading
import httpx

from scripts import control_panel


@pytest.mark.parametrize("broken", [b"[]", b"null", b"1", b"{", b"\xff"])
def test_invalid_runtime_state_falls_back_to_default_port(monkeypatch, tmp_path, broken):
    path = tmp_path / "runtime.json"
    path.write_bytes(broken)
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", path)
    assert control_panel._read_runtime_state() == {}
    assert control_panel._current_main_port() == control_panel.DEFAULT_MAIN_PORT


@pytest.mark.parametrize("value", ["Infinity", "NaN", "-1", "0", "65536", "null", "[]", "true", "8788.5"])
def test_invalid_runtime_port_falls_back_without_crashing(monkeypatch, tmp_path, value):
    path = tmp_path / "runtime.json"
    path.write_text('{"port":' + value + '}')
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", path)
    monkeypatch.setattr(control_panel, "_runtime_port_cache", None)
    assert control_panel._current_main_port() == control_panel.DEFAULT_MAIN_PORT
    assert control_panel._runtime_port_cache is None


def test_transient_runtime_read_failure_does_not_cache_fallback(monkeypatch, tmp_path):
    path = tmp_path / "runtime.json"
    path.write_text('{"port":8812}')
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", path)
    monkeypatch.setattr(control_panel, "_runtime_port_cache", None)
    reads = iter([{}, {"port": 8812}])
    monkeypatch.setattr(control_panel, "_read_runtime_state", lambda: next(reads))
    assert control_panel._current_main_port() == control_panel.DEFAULT_MAIN_PORT
    assert control_panel._current_main_port() == 8812
    assert control_panel._current_main_port() == 8812  # Only a validated port can be reused.


def test_runtime_write_is_atomic_and_preserves_previous_state_on_failure(monkeypatch, tmp_path):
    from app.services import local_json_store
    path = tmp_path / "runtime.json"
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", path)
    control_panel._write_runtime_state(8787, 123)
    assert path.stat().st_mode & 0o777 == 0o600
    def fail(*_):
        raise OSError("fixture replace failure")
    monkeypatch.setattr(local_json_store.os, "replace", fail)
    with pytest.raises(OSError):
        control_panel._write_runtime_state(8788, 456)
    assert control_panel._read_runtime_state() == {"port": 8787, "pid": "123"}
    assert list(tmp_path.glob("*.tmp")) == []


def test_status_poll_only_reads_runtime_endpoint(monkeypatch) -> None:
    calls = []
    def request(method, path, **kwargs):
        calls.append(path)
        return {"service": control_panel.MAIN_SERVICE_MARKER, "account": None, "usage": {"state": "empty"}, "dashboard": {"state": "empty", "metrics": []}}
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", request)
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: {})
    monkeypatch.setattr(control_panel, "_tail_log", lambda: "")
    payload = control_panel._status_payload()
    assert calls == ["/api/v1/runtime-status"]
    assert payload["healthy"] is True
    assert payload["dashboard"] == {"state": "empty", "metrics": []}
    assert not {"guide", "chrome_available", "diagnostics", "data_source_status"} & payload.keys()


def test_usage_status_poll_does_not_probe_network_or_read_logs(monkeypatch) -> None:
    calls = []
    def request(method, path, **kwargs):
        calls.append(path)
        return {"service": control_panel.MAIN_SERVICE_MARKER, "access_enabled": True,
                "account": {"account_id": "fixture", "masked_email": "user****@example.test", "status": "active"},
                "dashboard": {"state": "ready", "metrics": [{"remaining_pct": 82}]}}
    def forbidden(*args, **kwargs):
        pytest.fail("额度轮询不得查询局域网地址或读取运行日志")
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", request)
    monkeypatch.setattr(control_panel, "_dashboard_urls", forbidden)
    monkeypatch.setattr(control_panel, "_tail_log", forbidden)
    monkeypatch.setattr(control_panel.subprocess, "run", forbidden)

    for _ in range(6):
        payload = control_panel._status_payload(include_details=False)
        assert payload["healthy"] is True
        assert payload["dashboard"]["metrics"][0]["remaining_pct"] == 82
        assert not {"urls", "log_tail"} & payload.keys()
    assert calls == ["/api/v1/runtime-status"] * 6


def test_network_probe_timeout_is_bounded_and_recoverable(monkeypatch) -> None:
    def timeout(command, **kwargs):
        assert kwargs["timeout"] == 1
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setattr(control_panel.subprocess, "run", timeout)
    assert control_panel._command_stdout(["route", "-n", "get", "default"]) == ""


def test_usage_status_http_endpoint_keeps_local_management_guard(monkeypatch):
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_runtime_status", lambda: {
        "service": control_panel.MAIN_SERVICE_MARKER, "account": None,
        "dashboard": {"state": "empty", "metrics": []},
    })
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: pytest.fail("轻量接口不应读取地址"))
    monkeypatch.setattr(control_panel, "_tail_log", lambda: pytest.fail("轻量接口不应读取日志"))
    server = control_panel.ThreadingHTTPServer(("127.0.0.1", 0), control_panel.ControlPanelHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(trust_env=False) as client:
            url = f"http://127.0.0.1:{server.server_port}/api/usage-status"
            response = client.get(url)
            assert response.status_code == 200
            assert response.json()["healthy"] is True
            assert not {"urls", "log_tail"} & response.json().keys()
            assert client.get(url, headers={"Origin": "https://untrusted.example"}).status_code == 403
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.parametrize("broken", ["{", "[]", '{"accounts": null}', '{"accounts": [null]}'])
def test_control_account_fallback_tolerates_corrupt_metadata(monkeypatch, tmp_path, broken):
    path = tmp_path / "accounts.json"
    path.write_text(broken, encoding="utf-8")
    monkeypatch.setattr(control_panel, "ACCOUNTS_FILE", path)
    assert control_panel._preferred_account() is None
    assert path.read_text() == broken


def test_log_tail_reads_bounded_suffix(monkeypatch, tmp_path) -> None:
    data = ("旧日志\n" * 100000 + "\n".join(f"新日志 {i}" for i in range(30)) + "\n").encode()
    log = tmp_path / "server.log"
    log.write_bytes(data)
    reads = []
    class Reader(io.BytesIO):
        def read(self, size=-1):
            result = super().read(size)
            reads.append(len(result))
            return result
    class TextReader(io.StringIO):
        def read(self, size=-1):
            result = super().read(size)
            reads.append(len(result.encode()))
            return result
    monkeypatch.setattr(control_panel, "LOG_DIR", tmp_path)
    monkeypatch.setattr(type(log), "open", lambda _path, mode="r", **kwargs:
                        Reader(data) if "b" in mode else TextReader(data.decode()))
    assert control_panel._tail_log() == "\n".join(f"新日志 {i}" for i in range(10, 30))
    assert sum(reads) <= 65536


def test_log_tail_handles_missing_and_empty_files(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(control_panel, "LOG_DIR", tmp_path)
    assert control_panel._tail_log() == "No server log yet."
    (tmp_path / "server.log").write_bytes(b"")
    assert control_panel._tail_log() == "No server log yet."


def test_pid_alive_does_not_spawn_ps(monkeypatch) -> None:
    def no_subprocess(*args, **kwargs):
        raise AssertionError("存活检查不应启动 ps 子进程")
    monkeypatch.setattr(control_panel.subprocess, "run", no_subprocess)
    assert control_panel._pid_alive(str(os.getpid())) is True


@pytest.mark.parametrize("pid", ["0", "-1", "invalid"])
def test_pid_alive_rejects_invalid_pid_without_waiting(monkeypatch, pid) -> None:
    def no_wait(*args):
        raise AssertionError("无效 PID 不得执行 waitpid")
    monkeypatch.setattr(control_panel.os, "waitpid", no_wait)
    assert control_panel._pid_alive(pid) is False


def test_select_main_port_uses_default_when_available() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    assert control_panel._select_main_port(free_port, free_port + 2) == free_port


def test_select_main_port_falls_back_when_default_is_occupied() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        occupied_port = sock.getsockname()[1]

        assert control_panel._select_main_port(occupied_port, occupied_port + 2) == occupied_port + 1


def test_port_available_detects_wildcard_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))
        sock.listen()
        occupied_port = sock.getsockname()[1]

        assert control_panel._port_available(occupied_port) is False


def test_port_available_allows_recently_closed_listener() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(("127.0.0.1", port))
    connection, _ = listener.accept()
    connection.close()
    client.close()
    listener.close()

    assert control_panel._port_available(port) is True


def test_stop_pid_reaps_exited_child_process(monkeypatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    monkeypatch.setattr(control_panel, "_pid_is_token_bi_main", lambda _pid: True)

    try:
        assert control_panel._stop_pid(str(process.pid)) is True
        assert control_panel._pid_alive(str(process.pid)) is False
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_start_main_server_cleans_runtime_files_when_readiness_fails(monkeypatch, tmp_path) -> None:
    pid_file = tmp_path / "token_bi.pid"
    runtime_file = tmp_path / "token_bi_runtime.json"
    log_dir = tmp_path / "logs"

    class FakeProcess:
        pid = 12345
        stdout = io.BytesIO()

    monkeypatch.setattr(control_panel, "PID_FILE", pid_file)
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", runtime_file)
    monkeypatch.setattr(control_panel, "LOG_DIR", log_dir)
    monkeypatch.setattr(control_panel, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (False, None))
    monkeypatch.setattr(control_panel, "_select_main_port", lambda start_port, max_port: 8787)
    monkeypatch.setattr(control_panel, "_backend_command", lambda args: ["fake-token-bi"])
    monkeypatch.setattr(control_panel, "_wait_for_main_server", lambda port=None: False)
    monkeypatch.setattr(control_panel, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(control_panel, "_port_available", lambda _port: True)
    monkeypatch.setattr(control_panel.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())

    ok, message = control_panel._start_main_server_process()

    assert ok is False
    assert "did not become ready" in message
    assert not pid_file.exists()
    assert not runtime_file.exists()


def test_packaged_main_server_resets_pyinstaller_environment(monkeypatch, tmp_path) -> None:
    pid_file = tmp_path / "token_bi.pid"
    runtime_file = tmp_path / "token_bi_runtime.json"
    log_dir = tmp_path / "logs"
    captured = {}

    class FakeProcess:
        pid = 12345
        stdout = io.BytesIO()

    def fake_popen(*args, **kwargs):
        captured["env"] = kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr(control_panel, "PID_FILE", pid_file)
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", runtime_file)
    monkeypatch.setattr(control_panel, "LOG_DIR", log_dir)
    monkeypatch.setattr(control_panel, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(control_panel, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (False, None))
    monkeypatch.setattr(control_panel, "_select_main_port", lambda start_port, max_port: 8787)
    monkeypatch.setattr(control_panel, "_backend_command", lambda args: ["fake-token-bi"])
    monkeypatch.setattr(control_panel, "_wait_for_main_server", lambda port=None: False)
    monkeypatch.setattr(control_panel, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(control_panel, "_port_available", lambda _port: True)
    monkeypatch.setattr(control_panel.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(control_panel.sys, "frozen", True, raising=False)

    control_panel._start_main_server_process()

    assert captured["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_packaged_control_uses_sibling_backend_binary(monkeypatch, tmp_path) -> None:
    control_binary = tmp_path / "token-bi-control"
    monkeypatch.setattr(control_panel.sys, "frozen", True, raising=False)
    monkeypatch.setattr(control_panel.sys, "executable", str(control_binary))
    monkeypatch.delenv("TOKEN_BI_MAIN_BACKEND_BIN", raising=False)

    command = control_panel._backend_command(["main-server", "--port", "8787"])

    assert command == [
        str(tmp_path / "token-bi-backend"),
        "main-server",
        "--port",
        "8787",
    ]


def test_dashboard_urls_cache_system_network_probe(monkeypatch) -> None:
    calls = []

    def fake_command_stdout(command):
        calls.append(command)
        if command == ["route", "-n", "get", "default"]:
            return "interface: en5"
        if command == ["ipconfig", "getifaddr", "en5"]:
            return "192.168.1.8"
        return ""

    monkeypatch.setattr(control_panel, "_dashboard_url_cache", None)
    monkeypatch.setattr(control_panel, "_current_main_port", lambda: 8787)
    monkeypatch.setattr(control_panel, "_command_stdout", fake_command_stdout)

    first = control_panel._dashboard_urls()
    second = control_panel._dashboard_urls()

    assert first == second
    assert first["lan"] == "http://192.168.1.8:8787/dashboard"
    assert calls == [
        ["route", "-n", "get", "default"],
        ["ipconfig", "getifaddr", "en5"],
    ]


def test_dashboard_urls_falls_back_when_default_interface_has_no_ipv4(monkeypatch) -> None:
    responses = {
        ("route", "-n", "get", "default"): "interface: utun4",
        ("ipconfig", "getifaddr", "utun4"): "",
        ("ipconfig", "getifaddr", "en0"): "192.168.130.215",
    }

    monkeypatch.setattr(control_panel, "_dashboard_url_cache", None)
    monkeypatch.setattr(control_panel, "_current_main_port", lambda: 8787)
    monkeypatch.setattr(
        control_panel,
        "_command_stdout",
        lambda command: responses.get(tuple(command), ""),
    )

    urls = control_panel._dashboard_urls()

    assert urls["lan"] == "http://192.168.130.215:8787/dashboard"


def test_invalid_interface_addresses_are_not_published(monkeypatch) -> None:
    monkeypatch.setattr(control_panel, "_command_stdout", lambda _command: "127.0.0.1")

    assert control_panel._interface_ipv4("en0") == ""


def test_error_payload_maps_known_failures_to_next_steps() -> None:
    payload = control_panel._error_payload("login_required")

    assert payload["ok"] is False
    assert "登录" in payload["title"]
    assert payload["next_step"]


def test_app_health_payload_identifies_token_bi_control_panel(monkeypatch, tmp_path) -> None:
    pid_file = tmp_path / "token_bi.pid"
    runtime_file = tmp_path / "token_bi_runtime.json"

    monkeypatch.setattr(control_panel, "PID_FILE", pid_file)
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", runtime_file)
    monkeypatch.setattr(control_panel, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(control_panel.sys, "frozen", False, raising=False)

    payload = control_panel._app_health_payload()

    assert payload["ok"] is True
    assert payload["service"] == "token-bi-control-panel"
    assert payload["control_port"] == control_panel.CONTROL_PORT
    assert payload["main_port"] == control_panel.DEFAULT_MAIN_PORT
    assert payload["pid"] == ""
    assert payload["app_data_dir"] == str(tmp_path)
    assert payload["packaged"] is False


def test_app_health_payload_cleans_stale_runtime_state(monkeypatch, tmp_path) -> None:
    pid_file = tmp_path / "token_bi.pid"
    runtime_file = tmp_path / "token_bi_runtime.json"
    stale_pid = "999999"
    pid_file.write_text(stale_pid, encoding="utf-8")
    runtime_file.write_text('{"port": 8799, "pid": "999999"}\n', encoding="utf-8")

    monkeypatch.setattr(control_panel, "PID_FILE", pid_file)
    monkeypatch.setattr(control_panel, "RUNTIME_STATE_FILE", runtime_file)
    monkeypatch.setattr(control_panel, "_pid_alive", lambda pid: False)

    payload = control_panel._app_health_payload()

    assert payload["pid"] == ""
    assert payload["main_port"] == control_panel.DEFAULT_MAIN_PORT
    assert not pid_file.exists()
    assert not runtime_file.exists()


def test_status_payload_prefers_main_service_account(monkeypatch) -> None:
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "12345"))
    monkeypatch.setattr(
        control_panel,
        "_main_visible_accounts",
        lambda: [
            {
                "account_id": "acc_real",
                "masked_email": "tim****@gmail.com",
                "status": "active",
            }
        ],
    )
    monkeypatch.setattr(
        control_panel,
        "_preferred_account",
        lambda: {
            "account_id": "acc_old",
            "masked_email": "Lark...",
            "status": "pending",
        },
    )
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: {})
    monkeypatch.setattr(control_panel, "_main_runtime_status", lambda: {})
    monkeypatch.setattr(control_panel, "_tail_log", lambda: "")
    monkeypatch.setattr(control_panel, "_current_main_port", lambda: 8787)

    payload = control_panel._status_payload()

    assert payload["account"]["account_id"] == "acc_real"
    assert payload["account"]["masked_email"] == "tim****@gmail.com"
    assert payload["account"]["status"] == "active"


def test_status_payload_uses_actual_last_successful_source_and_time(monkeypatch) -> None:
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "12345"))
    monkeypatch.setattr(
        control_panel,
        "_main_runtime_status",
        lambda: {
            "service": "token-bi-main-service",
            "account": {
                "account_id": "acc_real",
                "masked_email": "tim****@gmail.com",
                "status": "active",
            },
            "usage": {
                "state": "ready",
                "updated_at": "2026-07-11T10:20:00+08:00",
                "source_type": "cli_rpc",
                "source_detail": "cli_rate_limits",
                "connector_name": "codex_cli_rpc",
            },
        },
    )
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: {})
    monkeypatch.setattr(control_panel, "_tail_log", lambda: "")
    monkeypatch.setattr(control_panel, "_current_main_port", lambda: 8787)

    payload = control_panel._status_payload()

    assert payload["usage"]["source_type"] == "cli_rpc"
    assert payload["usage"]["updated_at"] == "2026-07-11T10:20:00+08:00"


def test_refresh_live_accounts_bootstraps_local_codex_when_no_accounts(monkeypatch) -> None:
    def fake_request(method: str, path: str, payload: dict | None = None, timeout: int = 30) -> dict:
        assert method == "POST"
        assert path == "/api/v1/dashboard/refresh"
        return {
            "state": "ready",
            "metrics": [{"metric_type": "weekly", "remaining_pct": 99}],
            "account": {
                "account_id": "acc_local",
                "masked_email": "tim****@gmail.com",
            },
            "summary": {
                "source_type": "oauth",
                "source_detail": "oauth_usage_api",
                "connector_name": "codex_oauth",
            },
        }

    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "12345"))
    monkeypatch.setattr(control_panel, "_main_visible_accounts", lambda: [])
    monkeypatch.setattr(control_panel, "_main_api_request", fake_request)

    payload = control_panel._refresh_live_accounts()

    assert payload["ok"] is True
    assert "tim****@gmail.com" in payload["message"]
    assert payload["results"][0]["source_type"] == "oauth"


def test_manual_refresh_uses_one_current_account_request(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_visible_accounts", lambda: [{"account_id": "old_a"}, {"account_id": "old_b"}])

    def request(method, path, **kwargs):
        calls.append((method, path))
        return {"state": "stale", "message": "网络超时", "metrics": [{"remaining_pct": 90}]}

    monkeypatch.setattr(control_panel, "_main_api_request", request)
    payload = control_panel._refresh_live_accounts()
    assert calls == [("POST", "/api/v1/dashboard/refresh")]
    assert payload["ok"] is False
    assert payload["message"] == "网络超时"


def test_manual_refresh_never_claims_success_without_metrics(monkeypatch) -> None:
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", lambda *args, **kwargs: {"state": "ready", "metrics": []})
    assert control_panel._refresh_live_accounts()["ok"] is False


def test_status_reports_unhealthy_when_process_exists_but_api_fails(monkeypatch):
    def unavailable():
        raise RuntimeError("not responding")
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "12345"))
    monkeypatch.setattr(control_panel, "_main_runtime_status", unavailable)
    monkeypatch.setattr(control_panel, "_preferred_account", lambda: None)
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: {})
    monkeypatch.setattr(control_panel, "_tail_log", lambda: "")
    def no_second_probe(*args, **kwargs):
        raise AssertionError("已确认主服务失联，不应继续串行等待诊断接口")
    monkeypatch.setattr(control_panel, "_main_api_request", no_second_probe)

    payload = control_panel._status_payload()

    assert payload["running"] is True
    assert payload["healthy"] is False
    assert "未响应" in payload["health_error"]


def test_retired_console_routes_are_not_served(monkeypatch):
    monkeypatch.setattr(control_panel, "_app_health_payload", lambda: {"service": "token-bi-control-panel"})
    server = control_panel.ThreadingHTTPServer(("127.0.0.1", 0), control_panel.ControlPanelHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            for path in ("/", "/api/qrcode"):
                assert client.get(path).status_code == 404
            for path in ("/api/service-action", "/api/account-action", "/api/stop", "/api/open-dashboard", "/api/clear-log"):
                assert client.post(path).status_code == 404
            assert client.get("/api/app/health").json()["service"] == "token-bi-control-panel"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)


def test_console_rejects_cross_site_control_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(control_panel, "_login_account_flow", lambda: calls.append("account") or {"ok": True})
    server = control_panel.ThreadingHTTPServer(("127.0.0.1", 0), control_panel.ControlPanelHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/add-account"
        with httpx.Client(trust_env=False) as client:
            assert client.post(url, headers={"Origin": "https://untrusted.example"}).status_code == 403
            assert client.post(url, headers={"Host": "untrusted.example"}).status_code == 403
            assert calls == []
            assert client.post(url).status_code == 200
            assert calls == ["account"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)


def test_status_account_does_not_resurrect_local_identity_when_disconnected(monkeypatch):
    monkeypatch.setattr(control_panel, "_preferred_account", lambda: {"account_id": "old"})
    assert control_panel._status_account(True, {"account": None, "access_enabled": False}) is None


def test_pairing_does_not_retry_internal_type_error_with_cached_urls(monkeypatch):
    from types import SimpleNamespace

    calls = []
    def broken_urls(force_refresh=False):
        calls.append(force_refresh)
        raise TypeError("invalid network result")

    monkeypatch.setattr(control_panel, "_dashboard_urls", broken_urls)
    handler = SimpleNamespace(path="/api/pairing?kind=lan", _allow_request=lambda: True)
    with pytest.raises(TypeError, match="invalid network result"):
        control_panel.ControlPanelHandler.do_GET(handler)
    assert calls == [True]


def test_pairing_keeps_qr_and_url_in_same_snapshot_and_stays_local(monkeypatch):
    captured = []

    def fresh_urls(*, force_refresh):
        assert force_refresh is True
        return {"lan": "http://192.168.1.20:8787/dashboard", "fixed": ""}

    monkeypatch.setattr(control_panel, "_dashboard_urls", fresh_urls)
    monkeypatch.setattr(control_panel, "_qrcode_svg", lambda url: captured.append(url) or "<svg/>")
    monkeypatch.setattr(control_panel, "_logout_account_flow", lambda: {"ok": True, "action": "logout"})
    server = control_panel.ThreadingHTTPServer(("127.0.0.1", 0), control_panel.ControlPanelHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            body = client.get("/api/pairing?kind=lan").json()
            assert body == {"ok": True, "url": captured[0], "svg": "<svg/>"}
            assert client.get("/api/pairing?kind=fixed").json()["ok"] is False
            assert client.get("/api/pairing?kind=local").json()["ok"] is False
            assert client.get("/api/pairing?kind=lan", headers={"Origin": "https://untrusted.example"}).status_code == 403
            assert client.post("/api/logout", headers={"Origin": "https://untrusted.example"}).status_code == 403
            assert client.post("/api/logout").json()["action"] == "logout"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)


def test_parallel_auto_start_and_login_cannot_spawn_concurrently(wait_release, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    def start():
        calls.append(1)
        entered.set()
        wait_release(release, timeout=2)
        return True, "ready"
    monkeypatch.setattr(control_panel, "_start_main_server_locked", start)
    first = threading.Thread(target=control_panel._start_main_server_process)
    second = threading.Thread(target=control_panel._start_main_server_process)
    first.start()
    try:
        assert entered.wait(1)
        second.start()
        assert calls == [1]
    finally:
        release.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
        assert not first.is_alive() and not second.is_alive()
    assert calls == [1, 1]


def test_quit_waits_for_inflight_start_before_stopping(wait_release, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    def start():
        entered.set()
        wait_release(release, timeout=2)
        calls.append("pid_written")
        return True, "ready"
    monkeypatch.setattr(control_panel, "_start_main_server_locked", start)
    monkeypatch.setattr(control_panel, "_stop_main_server_locked", lambda: calls.append("stop") or (True, "stopped"))
    first = threading.Thread(target=control_panel._start_main_server_process)
    second = threading.Thread(target=control_panel._stop_main_server_process)
    first.start()
    try:
        assert entered.wait(1)
        second.start()
        assert calls == []
    finally:
        release.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
        assert not first.is_alive() and not second.is_alive()
    assert calls == ["pid_written", "stop"]


def _control_request(method, path, payload=None, origin=None):
    """Feed a real HTTP request to the handler without opening a listening socket."""
    import json
    from unittest.mock import Mock

    data = json.dumps(payload).encode() if payload is not None else b""
    headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", f"Content-Length: {len(data)}"]
    if origin:
        headers.append("Origin: " + origin)
    transport = Mock()
    transport.makefile.return_value = io.BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + data)
    output = io.BytesIO()
    transport.sendall.side_effect = output.write
    control_panel.ControlPanelHandler(transport, ("127.0.0.1", 4242), Mock())
    head, _, body = output.getvalue().partition(b"\r\n\r\n")
    code = int(head.split()[1])
    return code, json.loads(body) if code == 200 else None


@pytest.mark.parametrize("endpoint", ["usage-status", "status"])
def test_status_http_forwards_only_viewer_and_swr(monkeypatch, endpoint):
    paths = []
    prefs = {"antigravity": {"enabled": True, "refresh_mode": "10m"}}

    def request(method, path, **kwargs):
        paths.append(path)
        return {"service": control_panel.MAIN_SERVICE_MARKER, "account": None, "provider_prefs": prefs}

    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", request)
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: {})
    monkeypatch.setattr(control_panel, "_tail_log", lambda: "")
    for query in ("", "?viewer=icon", "?viewer=panel&swr=1&token=private", "?viewer=dashboard"):
        code, response = _control_request("GET", "/api/" + endpoint + query)
        assert code == 200 and response["provider_prefs"] == prefs
        assert ("urls" in response) == (endpoint == "status")
    assert paths == ["/api/v1/runtime-status", "/api/v1/runtime-status",
                     "/api/v1/runtime-status?viewer=panel&swr=1", "/api/v1/runtime-status?viewer=dashboard"]


@pytest.mark.parametrize("action", ["settings", "redetect", "login"])
def test_antigravity_control_post_is_local_and_bridges_json(monkeypatch, action):
    calls = []

    def request(method, path, payload, **kwargs):
        calls.append((method, path, payload))
        return {"ok": True}

    monkeypatch.setattr(control_panel, "_main_api_request", request)
    path = "/api/antigravity/" + action
    body = {"enabled": True, "refresh_mode": "15m"} if action == "settings" else {}
    assert _control_request("POST", path, body, origin="https://external.example")[0] == 403
    assert _control_request("POST", path, [1])[1]["ok"] is False
    assert _control_request("POST", path, body) == (200, {"ok": True})
    assert calls == [("POST", "/api/v1/providers/antigravity/" + action, body)]


@pytest.mark.parametrize("codex,agy", [(False, True), (True, False), (False, False), (True, True)])
def test_refresh_reports_individual_outcomes(monkeypatch, codex, agy):
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", lambda *args, **kwargs: {
        "state": "ready" if codex else "stale", "metrics": [{"remaining_pct": 55}],
        "refresh_results": {
            "codex": {"ok": codex, "message": None if codex else "超时"},
            "antigravity": {"ok": agy, "message": None if agy else "请求受限"},
        },
    })
    code, outcome = _control_request("POST", "/api/refresh-status")
    assert code == 200 and outcome["ok"] == (codex or agy)
    assert [result["ok"] for result in outcome["results"]] == [codex, agy]
    assert ("Codex 已刷新" if codex else "Codex 超时") in outcome["message"]
    assert ("Antigravity 已刷新" if agy else "Antigravity 请求受限") in outcome["message"]


@pytest.mark.parametrize("availability", ["disabled", "not_installed"])
@pytest.mark.parametrize("has_metrics", [True, False])
def test_sync_refresh_preserves_single_codex_contract(monkeypatch, availability, has_metrics):
    calls = []

    def request(method, path, payload, timeout):
        calls.append((method, path, payload, timeout))
        return {
            "account": {"account_id": "acc", "masked_email": "demo****@example.com"},
            "summary": {"source_type": "oauth", "source_detail": "usage", "connector_name": "codex_oauth"},
            "state": "ready", "metrics": [{"remaining_pct": 55}] if has_metrics else [],
            "refresh_results": {
                "codex": {"ok": True, "cached": True},
                "antigravity": {"ok": False, "availability": availability},
            },
        }

    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", request)
    code, result = _control_request("POST", "/api/refresh-status")
    assert calls == [("POST", "/api/v1/dashboard/refresh", {}, 50)]
    assert code == 200
    assert result == {
        "ok": has_metrics,
        "message": ("状态已刷新，已获取 usage：demo****@example.com。数据源：oauth"
                    if has_metrics else "本次同步未成功，将自动重试。"),
        "results": [{
            "provider_id": "codex", "account_id": "acc", "state": "ready",
            "masked_email": "demo****@example.com", "source_type": "oauth", "source_detail": "usage",
            "connector_name": "codex_oauth", "message": None,
        }],
    }


def test_sync_refresh_retains_cached_antigravity_success(monkeypatch):
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", lambda *args, **kwargs: {
        "state": "stale", "metrics": [], "refresh_results": {
            "codex": {"ok": False, "message": "超时"},
            "antigravity": {"ok": True, "cached": True, "availability": "available"},
        },
    })
    result = control_panel._refresh_live_accounts()
    assert result["ok"] is True
    assert result["message"] == "Codex 超时；Antigravity 使用最近缓存"
    assert result["results"][1] == {
        "provider_id": "antigravity", "ok": True, "cached": True, "availability": "available",
    }


@pytest.mark.parametrize("report,expected", [
    ({"refresh_results": {"codex": {"ok": True, "cached": True}}}, "缓存"),
    ({"refresh_results": {"antigravity": {"ok": False}}}, "失败"),
    ({"results": [{"state": "ready", "ok": False}]}, "失败"),
    ({"ok": False}, "失败"),
])
def test_legacy_refresh_bridge_never_promotes_ready_cache(monkeypatch, report, expected):
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", lambda *args, **kwargs: {
        "state": "ready", "metrics": [{"remaining_pct": 55}], **report,
    })
    result = control_panel._refresh_live_accounts(async_mode=True)
    assert result["ok"] is False
    assert expected in result["message"]
    assert "已刷新" not in result["message"]


@pytest.mark.parametrize("legacy", [False, True])
def test_async_refresh_forwards_mode_and_accepts_legacy_sync_response(monkeypatch, legacy):
    calls = []
    snapshot = {"state": "ready", "metrics": [{"remaining_pct": 55}], "providers": {"codex": {"syncing": True}}}
    requests = {"codex": {"status": "started", "attempt_id": "a", "retry_after_seconds": 0}}

    def request(method, path, payload, timeout):
        calls.append((method, path, payload, timeout))
        return snapshot if legacy else {**snapshot, "refresh_requests": requests}

    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_api_request", request)
    code, result = _control_request("POST", "/api/refresh-status?async_mode=1&unknown=1")
    assert len(calls) == 1
    method, path, body, timeout = calls[0]
    assert (method, path, body) == ("POST", "/api/v1/dashboard/refresh?async_mode=1", {})
    assert timeout == 5
    assert code == 200 and result["ok"]
    if legacy:
        assert "refresh_requests" not in result and result["results"][0]["state"] == "ready"
    else:
        assert result == {"ok": True, "async_mode": True, "refresh_requests": requests, "dashboard": snapshot}


def test_async_refresh_timeout_does_not_resend_post(monkeypatch):
    calls = []

    def timed_out(request, timeout):
        calls.append((request.get_method(), request.selector, timeout))
        raise TimeoutError("timed out")

    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_current_main_port", lambda: 8787)
    monkeypatch.setattr(control_panel, "open_local_url", timed_out)
    code, result = _control_request("POST", "/api/refresh-status?async_mode=1")
    assert len(calls) == 1
    method, path, timeout = calls[0]
    assert (method, path) == ("POST", "/api/v1/dashboard/refresh?async_mode=1")
    assert timeout == 5
    assert code == 200 and result["ok"] is False and result["results"] == []
    assert "timed out" in result["message"]


@pytest.mark.parametrize("status,state,provider", [
    ("active", "source_changed", {}), ("active", "reauth_required", {}),
    ("pending", "ready", {}), ("expired", "stale", {}), ("invalid", "ready", {}),
    ("active", "ready", {"state": "source_changed"}), ("active", "ready", {"enabled": False}),
    ("active", "stale", {"unverified_preview": True}),
])
def test_tray_hides_unconfirmed_codex_even_if_backend_includes_metrics(monkeypatch, status, state, provider):
    runtime = {
        "service": control_panel.MAIN_SERVICE_MARKER, "access_enabled": True,
        "dashboard": {
            "account": {"status": status}, "state": state,
            "metrics": [{"metric_type": "weekly", "remaining_pct": 88}],
            "providers": {
                "codex": {"syncing": True, **provider},
                "antigravity": {"availability": "available", "groups": [
                    {"group_id": "gemini", "metrics": [{"metric_type": "session", "remaining_pct": 42}]},
                ]},
            },
        },
    }
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_runtime_status", lambda: runtime)
    tray = control_panel._tray_status_payload()
    assert tray["syncing"]
    assert tray["dashboard"]["metrics"] == []
    assert tray["dashboard"]["providers"]["antigravity"]["groups"][0]["metrics"][0]["remaining_pct"] == 42


def test_tray_status_endpoint_supports_etag_304_and_excludes_private_preview(monkeypatch):
    runtime_state = {
        "service": control_panel.MAIN_SERVICE_MARKER,
        "access_enabled": True,
        "dashboard": {
            "account": {"status": "active", "masked_email": "secret****@example.com"},
            "state": "ready",
            "metrics": [{"metric_type": "session", "remaining_pct": 88, "window_minutes": 300}],
            "providers": {
                "codex": {"syncing": False},
                "antigravity": {
                    "enabled": True,
                    "availability": "detecting",
                    "unverified_preview": True,
                    "groups": [{"group_id": "gemini", "metrics": [{"metric_type": "session", "remaining_pct": 97}]}],
                },
            },
        },
    }
    monkeypatch.setattr(control_panel, "_main_server_running", lambda: (True, "123"))
    monkeypatch.setattr(control_panel, "_main_runtime_status", lambda: runtime_state)
    monkeypatch.setattr(control_panel, "_dashboard_urls", lambda: pytest.fail("托盘接口不应探测局域网"))
    monkeypatch.setattr(control_panel, "_tail_log", lambda: pytest.fail("托盘接口不应读取日志"))
    server = control_panel.ThreadingHTTPServer(("127.0.0.1", 0), control_panel.ControlPanelHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            assert client.get("/api/tray-status", headers={"Origin": "https://untrusted.example"}).status_code == 403
            first = client.get("/api/tray-status")
            assert first.status_code == 200
            assert first.headers.get("cache-control") == "no-store"
            etag = first.headers.get("etag")
            assert etag
            body = first.json()
            assert body["healthy"] is True
            assert body["dashboard"]["metrics"][0]["remaining_pct"] == 88
            assert "secret****" not in first.text
            assert body["dashboard"]["providers"] == {}

            second = client.get("/api/tray-status", headers={"If-None-Match": etag})
            assert second.status_code == 304
            assert second.content == b""

            runtime_state["dashboard"]["metrics"][0]["remaining_pct"] = 77
            third = client.get("/api/tray-status", headers={"If-None-Match": etag})
            assert third.status_code == 200
            assert third.headers.get("etag") != etag
            assert third.json()["dashboard"]["metrics"][0]["remaining_pct"] == 77
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
