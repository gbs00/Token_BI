from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

# app.main constructs the default container at import time.
os.environ["TOKEN_BI_AGY_ENABLED"] = "false"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.container import ServiceContainer
from app.main import create_app
from app.models.account import identity_key
from app.services.antigravity_connector import AntigravityConnector, LoginStatus, parse_usage


@pytest.fixture
def wait_release():
    timed_out = threading.Event()

    def wait(event, timeout=3):
        if not event.wait(timeout):
            timed_out.set()
            raise TimeoutError("worker was not released")

    yield wait
    assert not timed_out.is_set(), "worker was not released before timeout"


@pytest.fixture
def readiness_diagnostics():
    def collect(process, stream):
        stream.seek(0)
        output = stream.read()[-2000:]
        if sys.platform == "darwin" and process.poll() is None:
            try:
                sample = subprocess.run(
                    ["/usr/bin/sample", str(process.pid), "1", "1"],
                    capture_output=True, text=True, timeout=5,
                )
                graph = sample.stdout.partition("Call graph:")[2].partition("\nBinary Images:")[0]
                output += "\nProcess stack:\n" + (graph[:6000] or sample.stderr[-1000:])
            except (OSError, subprocess.TimeoutExpired) as error:
                output += f"\nStack unavailable: {type(error).__name__}"
        return output
    return collect


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    project_root = tmp_path
    settings = Settings(
        project_root=project_root,
        config_dir=project_root / "config",
        runtime_dir=project_root / "runtime",
        runtime_contexts_dir=project_root / "runtime" / "contexts",
        runtime_cache_dir=project_root / "runtime" / "cache",
        runtime_local_connector_dir=project_root / "runtime" / "cache" / "local_codex",
        runtime_logs_dir=project_root / "runtime" / "logs",
        templates_dir=PROJECT_ROOT / "app" / "templates",
        static_dir=PROJECT_ROOT / "app" / "static",
        accounts_file=project_root / "config" / "accounts.json",
        host="127.0.0.1",
        port=8787,
        web_session_bin=project_root / "missing-web-session",
        codex_auth_paths=[project_root / "missing-codex-auth.json"],
        codex_oauth_usage_url="https://chatgpt.com/backend-api/wham/usage",
        codex_cli_bin="missing-codex-for-tests",
        codex_cli_timeout_seconds=2.0,
        local_snapshot_connector_enabled=True,
        agy_enabled=False,
        agy_cli_bin=str(tmp_path / "missing-agy"),
    )
    settings.ensure_directories()
    settings.accounts_file.write_text(json.dumps({"accounts": []}) + "\n", encoding="utf-8")
    return settings


@pytest.fixture
def container(test_settings: Settings) -> ServiceContainer:
    container = ServiceContainer(test_settings)
    yield container
    container.shutdown()


@pytest.fixture
def app(container: ServiceContainer, test_settings: Settings):
    return create_app(settings=test_settings, container=container)


@pytest.fixture
def agy_stub():
    cli = Mock(spec=AntigravityConnector)
    cli.check_version.return_value = "1.5.22"
    cli.check_login_status.return_value = LoginStatus(
        "available", "test****@example.test", identity_key("testing@example.test"),
    )
    cli.fetch_usage.return_value = parse_usage({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [{"name": "Session", "remaining_fraction": 0.45}]},
    ]}}})
    return cli
