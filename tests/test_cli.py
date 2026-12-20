import json
import plistlib
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.main import create_app
from app import __version__
from app.cli import build_parser, create_dual_stack_listener, run_main_server
from scripts import control_panel


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_VERSION = __version__


def test_cli_has_main_server_command():
    args = build_parser().parse_args(["main-server", "--host", "0.0.0.0", "--port", "8787"])
    assert args.command == "main-server"
    assert args.host == "0.0.0.0"
    assert args.port == 8787


@pytest.mark.parametrize("dual_stack", [False, True])
def test_main_server_disables_access_logs_and_proxy_headers(monkeypatch, dual_stack):
    import uvicorn
    import app.cli

    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    run, config = Mock(), Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(uvicorn, "Config", config)
    monkeypatch.setattr(uvicorn, "Server", Mock())
    monkeypatch.setattr(app.cli.socket, "has_ipv6", True)
    monkeypatch.setattr(app.cli, "create_dual_stack_listener", lambda port: SimpleNamespace(close=lambda: None))

    run_main_server(object(), "0.0.0.0" if dual_stack else "127.0.0.1", 8787)

    expected, unused = (config, run) if dual_stack else (run, config)
    expected.assert_called_once()
    unused.assert_not_called()
    assert expected.call_args.kwargs["access_log"] is False
    assert expected.call_args.kwargs["proxy_headers"] is False


def test_dual_stack_listener_accepts_ipv4_and_ipv6() -> None:
    listener = create_dual_stack_listener(0)
    port = listener.getsockname()[1]
    clients = []
    accepted = []
    try:
        ipv4 = socket.create_connection(("127.0.0.1", port), timeout=1)
        clients.append(ipv4)
        connection, _ = listener.accept()
        accepted.append(connection)

        ipv6 = socket.create_connection(("::1", port), timeout=1)
        clients.append(ipv6)
        connection, _ = listener.accept()
        accepted.append(connection)

        assert listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
    finally:
        for connection in accepted:
            connection.close()
        for client in clients:
            client.close()
        listener.close()


def test_control_panel_backend_command_uses_module_in_dev(monkeypatch):
    monkeypatch.setattr(control_panel.sys, "executable", "/tmp/python")
    monkeypatch.setattr(control_panel.sys, "frozen", False, raising=False)

    assert control_panel._backend_command(["health"]) == ["/tmp/python", "-m", "app.cli", "health"]


def test_control_panel_backend_command_uses_executable_when_frozen(monkeypatch):
    monkeypatch.setattr(control_panel.sys, "executable", "/tmp/token-bi-control")
    monkeypatch.setattr(control_panel.sys, "frozen", True, raising=False)
    monkeypatch.delenv("TOKEN_BI_MAIN_BACKEND_BIN", raising=False)

    assert control_panel._backend_command(["health"]) == ["/tmp/token-bi-backend", "health"]


def test_release_version_metadata_matches_backend() -> None:
    package_json = json.loads((PROJECT_ROOT / "package.json").read_text(encoding="utf-8"))
    package_lock = json.loads((PROJECT_ROOT / "package-lock.json").read_text(encoding="utf-8"))
    tauri_config = json.loads(
        (PROJECT_ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )
    cargo_toml = (PROJECT_ROOT / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    info_plist = plistlib.loads((PROJECT_ROOT / "src-tauri" / "Info.plist").read_bytes())

    assert package_json["version"] == EXPECTED_VERSION
    assert package_lock["version"] == EXPECTED_VERSION
    assert package_lock["packages"][""]["version"] == EXPECTED_VERSION
    assert tauri_config["version"] == EXPECTED_VERSION
    assert tauri_config["bundle"]["macOS"]["infoPlist"] == "Info.plist"
    assert re.search(r'^version = "' + re.escape(EXPECTED_VERSION) + r'"$', cargo_toml, flags=re.MULTILINE)
    assert 'tauri-plugin-single-instance = "2"' in cargo_toml
    assert "target.noindex" in package_json["scripts"]["app:build"]
    assert info_plist["NSLocalNetworkUsageDescription"]
    assert create_app().version == EXPECTED_VERSION
    cargo_lock = (PROJECT_ROOT / "src-tauri" / "Cargo.lock").read_text()
    assert f'name = "token-bi"\nversion = "{EXPECTED_VERSION}"' in cargo_lock
