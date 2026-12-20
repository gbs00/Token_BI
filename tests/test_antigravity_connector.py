from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.config import get_settings
from app.models.account import identity_key
from app.services import antigravity_connector as agy
from app.services.provider_prefs import ProviderPrefsStore
from app.services.source_errors import AnalyticsPageChangedError, SessionExpiredError
from app.services.usage_connectors import ConnectorNetworkError, ConnectorRateLimitedError, ConnectorTimeoutError


def test_config_env_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_BI_APP_DATA_DIR", str(tmp_path))
    for key in ("BIN", "TIMEOUT_SECONDS", "ENABLED"):
        monkeypatch.delenv("TOKEN_BI_AGY_" + key, raising=False)
    settings = get_settings.__wrapped__()
    assert settings.agy_enabled and settings.agy_cli_bin == "agy"
    assert settings.agy_cli_timeout_seconds == 15
    assert settings.provider_prefs_file == tmp_path / "config/provider_prefs.json"
    monkeypatch.setenv("TOKEN_BI_AGY_ENABLED", "false")
    monkeypatch.setenv("TOKEN_BI_AGY_BIN", "/fixture/agy")
    monkeypatch.setenv("TOKEN_BI_AGY_TIMEOUT_SECONDS", "1.5")
    settings = get_settings.__wrapped__()
    assert not settings.agy_enabled
    assert (settings.agy_cli_bin, settings.agy_cli_timeout_seconds) == ("/fixture/agy", 1.5)


@pytest.mark.parametrize("broken", [b"not json", b"null", b'{"antigravity":[]}', b'{"antigravity":{"enabled":"true"}}',
                                    b'{"antigravity":{"refresh_mode":"1m"}}', b"\xff"])
def test_preferences_are_private_validate_and_recover(tmp_path, broken):
    path = tmp_path / "prefs.json"
    store = ProviderPrefsStore(path)
    path.write_bytes(broken)
    assert store.load().model_dump() == {"enabled": True, "refresh_mode": "10m"}
    store.update(enabled=False)
    store.update(refresh_mode="manual")
    assert json.loads(path.read_text()) == {"antigravity": {"enabled": False, "refresh_mode": "manual"}}
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError):
        store.update(refresh_mode="1m")
    assert not store.load().enabled and store.load().refresh_mode == "manual"


def test_lookup_is_ordered_and_explicit_path_never_falls_back(tmp_path, monkeypatch):
    binary = tmp_path / ".local/bin/agy"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o700)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    which = Mock(return_value="/fixture/from-path")
    monkeypatch.setattr(agy.shutil, "which", which)
    assert agy.resolve_agy_binary(str(tmp_path / "missing")) is None
    assert agy.resolve_agy_binary(str(binary)) == str(binary)
    which.assert_not_called()
    assert agy.resolve_agy_binary() == "/fixture/from-path"
    which.return_value = None
    assert agy.resolve_agy_binary() == str(binary)
    binary.chmod(0o600)
    assert agy.resolve_agy_binary(str(binary)) is None
    checked = []
    monkeypatch.setattr(Path, "is_file", lambda path: checked.append(str(path)) or False)
    assert agy.resolve_agy_binary() is None
    assert checked == [str(binary), "/opt/homebrew/bin/agy", "/usr/local/bin/agy"]


def test_version_and_oauth_use_isolated_subprocess(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    for name in ("_MEIPASS2", "DYLD_FRAMEWORK_PATH", "LD_PRELOAD", "PYTHONPATH", "TOKEN_BI_KEY", "API_KEY"):
        monkeypatch.setenv(name, "private-value")
    monkeypatch.setenv("https_proxy", "http://example.test:9999")
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PATH", "/bad-path")
    binary = tmp_path / "fixture agy"
    binary.touch(mode=0o700)
    process = Mock(returncode=0)
    process.communicate.side_effect = [
        (b"agy v1.5.22 (build 12)", b""),
        (b"Signed in as alice@example.test (Google OAuth).", b""),
        (b"", b"network error alice@example.test secret"),
    ]
    popen = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", popen)
    connector = agy.AntigravityConnector(str(binary), 2)
    assert connector.check_version() == "1.5.22"
    login = connector.check_login_status()
    assert login == agy.LoginStatus("available", "alic****@example.test", identity_key("alice@example.test"))
    process.returncode = 1
    with pytest.raises(ConnectorNetworkError) as exc:
        connector.fetch_usage()
    for text in (caplog.text, str(exc.value), repr(login)):
        assert "alice@example.test" not in text and "secret" not in text
    assert [call.args[0] for call in popen.call_args_list] == [
        [str(binary), "--version"], [str(binary), "login", "--status"], [str(binary), "usage", "--json"],
    ]
    options = popen.call_args.kwargs
    assert options["shell"] is False and options["start_new_session"] is True
    assert options["stdin"] == subprocess.DEVNULL
    assert options["stdout"] == options["stderr"] == subprocess.PIPE
    env = options["env"]
    assert "private-value" not in env.values() and "/bad-path" not in env["PATH"]
    assert env["HOME"] == os.environ["HOME"] and env["LC_ALL"] == "C"
    assert env["https_proxy"] == "http://example.test:9999"
    process.communicate.assert_called_with(timeout=2)


@pytest.mark.parametrize("version", ["1.5.21", "v1.4.99"])
def test_unsupported_version(monkeypatch, version):
    connector = agy.AntigravityConnector()
    monkeypatch.setattr(connector, "_run", lambda *args: version)
    with pytest.raises(agy.AgyUnavailableError, match="unsupported_version"):
        connector.check_version()


@pytest.mark.parametrize("line,expected", [
    ("Not signed in.", "not_logged_in"),
    ("You are not logged in. Run agy login to sign in.", "not_logged_in"),
    ("Signed in as robot@example.test (API Key).", "api_key"),
    ("Using API_KEY.", "api_key"),
    ("Using Gemini API key.", "api_key"),
    ("Signed in with an API key.", "api_key"),
])
def test_non_oauth_never_binds_an_identity(monkeypatch, line, expected):
    connector = agy.AntigravityConnector()
    monkeypatch.setattr(connector, "_run", lambda *args: line)
    assert connector.check_login_status() == agy.LoginStatus(expected)


@pytest.mark.parametrize("line", [
    "", "unknown", "Signed in as robot@example.test (unknown).",
    "Signed in as robo****@example.test (Google OAuth).", "API Key mode is not enabled.",
    "Signed in as one@example.test (Google OAuth).\nSigned in as two@example.test (Google OAuth).",
])
def test_unknown_status_is_inconclusive_never_signed_out(monkeypatch, line):
    connector = agy.AntigravityConnector()
    monkeypatch.setattr(connector, "_run", lambda *args: line)
    for probe in (connector.check_version, connector.check_login_status):
        with pytest.raises(AnalyticsPageChangedError) as error:
            probe()
        assert "example.test" not in str(error.value)


def test_nonzero_status_distinguishes_logout_from_login_hint(monkeypatch):
    connector = agy.AntigravityConnector()
    process = Mock(returncode=1)
    process.communicate.side_effect = [
        (b"", b"Not signed in."),
        (b"", b"401: could not check account. Run agy login."),
        (b"", b"network unavailable"),
    ]
    monkeypatch.setattr(connector, "_spawn", Mock(return_value=process))
    assert connector.check_login_status() == agy.LoginStatus("not_logged_in")
    with pytest.raises(SessionExpiredError):
        connector.check_login_status()
    with pytest.raises(ConnectorNetworkError):
        connector.check_login_status()


def test_timeout_kills_group_and_reaps_child(monkeypatch):
    process = Mock(pid=1234)
    process.communicate.side_effect = [subprocess.TimeoutExpired("fixture", 1), (b"", b"")]
    kill = Mock()
    monkeypatch.setattr(os, "killpg", kill)
    with pytest.raises(ConnectorTimeoutError):
        agy.AntigravityConnector._communicate(process, 1)
    kill.assert_called_once_with(1234, signal.SIGKILL)
    assert process.communicate.call_count == 2


def test_login_starts_once_and_completes_asynchronously(monkeypatch):
    release, completed = threading.Event(), threading.Event()
    process = Mock()
    process.communicate.side_effect = lambda timeout: (release.wait(2) and b"done", b"")
    connector = agy.AntigravityConnector()
    spawn = Mock(return_value=process)
    monkeypatch.setattr(connector, "_spawn", spawn)
    assert connector.start_login(completed.set)
    assert not connector.start_login(completed.set)
    spawn.assert_called_once_with("login")
    assert not completed.is_set()
    release.set()
    assert completed.wait(2)


def _usage(groups):
    return {"status": "SUCCESS", "command": {"data": {"groups": groups}}}


def test_usage_maps_groups_windows_zero_and_rounding(monkeypatch):
    buckets = [
        {"name": "Weekly", "remaining_fraction": 0, "reset_time": "2026-06-06T03:00:00Z"},
        {"name": "5-hour", "remaining_fraction": 0.145},
    ]
    payload = _usage([
        {"name": name, "description": "sensitive", "buckets": buckets}
        for name in ("Gemini Models", "Claude and GPT models", "New Model")
    ])
    connector = agy.AntigravityConnector()
    monkeypatch.setattr(connector, "_run", lambda *args: json.dumps(payload))
    groups = connector.fetch_usage()
    assert [group.group_id for group in groups] == ["gemini", "claude_gpt", "new_model"]
    assert [group.label for group in groups] == ["Gemini", "Claude/GPT", "New Model"]
    for group in groups:
        session, weekly = group.metrics
        assert session.group_id == weekly.group_id == group.group_id
        assert session.key == f"antigravity:{group.group_id}:session"
        assert weekly.key == f"antigravity:{group.group_id}:weekly"
        assert (session.label, weekly.label) == (group.label + " · 5h", group.label + " · 7d")
        assert session.remaining_pct == 15 and weekly.remaining_pct == 0
        assert session.reset_at is None and weekly.reset_at == datetime(2026, 6, 6, 3, tzinfo=timezone.utc)
        assert "sensitive" not in group.model_dump_json()


@pytest.mark.parametrize("raw,expected", [
    (1.8, 100), (-1, 0), ("0.005", 1), ("NaN", None), (float("inf"), None), (None, None), (False, None),
])
def test_fraction_and_unknown_window(raw, expected):
    groups = agy.parse_usage(_usage([{"name": "Extra", "buckets": [
        {"name": "Daily", "remaining_fraction": raw, "reset_time": "invalid"},
    ]}]))
    metric = groups[0].metrics[0]
    assert metric.remaining_pct == expected and metric.reset_at is None
    assert metric.key == "antigravity:extra:daily"


@pytest.mark.parametrize("failure,exc", [
    ("HTTP 429", ConnectorRateLimitedError), ("403 Forbidden", ConnectorRateLimitedError),
    ("401", SessionExpiredError), ("connection reset", ConnectorNetworkError),
    ("deadline exceeded", ConnectorTimeoutError), ("unknown", AnalyticsPageChangedError),
])
def test_non_success_does_not_fall_through_to_data(failure, exc):
    payload = _usage([{"name": "Gemini Models", "buckets": [{"remaining_fraction": 1}]}])
    payload.update(status="ERROR", error=failure + " private-data")
    with pytest.raises(exc) as error:
        agy.parse_usage(payload)
    assert "private-data" not in str(error.value)


@pytest.mark.parametrize("payload", [None, {}, {"status": "SUCCESS"}, _usage([]), _usage([{"buckets": None}])])
def test_invalid_data_never_replaces_quota(payload):
    with pytest.raises(AnalyticsPageChangedError):
        agy.parse_usage(payload)


def test_real_subprocess_with_isolated_cli_fixture(tmp_path):
    fixture = tmp_path / "fake agy"
    fixture.write_text("""#!/bin/sh
case "$*" in
  --version) echo 'Antigravity 1.6.0' ;;
  'login --status') echo 'Signed in as synthetic@example.test (Google OAuth).' ;;
  'usage --json') echo '{"status":"SUCCESS","command":{"data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"5h","remaining_fraction":0}]}]}}}' ;;
  *) exit 42 ;;
esac
""")
    fixture.chmod(0o700)
    cli = agy.AntigravityConnector(str(fixture), timeout_seconds=2)
    assert cli.check_version() == "1.6.0"
    assert cli.check_login_status().masked_email == "synt****@example.test"
    assert cli.fetch_usage()[0].metrics[0].remaining_pct == 0


def test_real_timeout_reaps_isolated_process_and_its_pipe_holding_child(tmp_path):
    fixture = tmp_path / "slow agy"
    fixture.write_text("#!/bin/sh\nsleep 3 &\nwait\n")
    fixture.chmod(0o700)
    cli = agy.AntigravityConnector(str(fixture), timeout_seconds=0.1)
    process = cli._spawn("--version")
    with pytest.raises(ConnectorTimeoutError):
        cli._communicate(process, 0.1)
    assert process.returncode == -signal.SIGKILL
    assert process.stdout.closed and process.stderr.closed


def test_buckets_with_window_only_and_nanosecond_reset_time():
    groups = agy.parse_usage(_usage([{"name": "Gemini Models", "buckets": [
        {"window": "WEEKLY", "remaining_fraction": 0.2},
        {"window": "FIVE_HOURS", "remaining_fraction": 0.5, "reset_time": "2026-01-01T01:00:00.123456789Z"},
        {"window": "15 hours", "remaining_fraction": 0.8},
    ]}]))
    assert [metric.metric_type for metric in groups[0].metrics] == ["session", "weekly", "15_hours"]
    assert groups[0].metrics[0].reset_at.microsecond == 123456


def test_shutdown_terminates_and_reaps_active_subprocesses(tmp_path):
    fixture = tmp_path / "slow-shutdown-agy"
    fixture.write_text("#!/bin/sh\nsleep 10 &\nwait\n")
    fixture.chmod(0o700)
    cli = agy.AntigravityConnector(str(fixture), timeout_seconds=5)
    process = cli._spawn("--version")
    assert process in cli._active_processes
    cli.shutdown()
    assert process not in cli._active_processes
    assert process.poll() is not None
