"""Sandbox smoke must ignore inherited environment, isolate state and reject skips."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
SCRIPT = BACKEND / "scripts" / "smoke_full_e2e.py"


def _import_script(monkeypatch):
    scripts = str(BACKEND / "scripts")
    if scripts not in sys.path:
        monkeypatch.syspath_prepend(scripts)
    import smoke_full_e2e

    return smoke_full_e2e


def _args(password: str = "unit-pass-12345"):
    from types import SimpleNamespace

    return SimpleNamespace(username="admin", password=password)


def test_local_env_values_force_unique_sandbox_root(monkeypatch, tmp_path):
    smoke_script = _import_script(monkeypatch)
    hostile = {
        "DB_PATH": str(tmp_path / "real.db"),
        "JWT_SECRET": "real-secret-should-not-leak",
        "ADMIN_PASSWORD": "real-password-should-not-leak",
        "WB2API_API_KEY": "sk-real-looking-key",
        "ENABLE_HOSTED_RUNNER": "true",
        "ENABLE_MUSE_DIRECT_RUNNER": "true",
        "ENABLE_SCHEDULER": "true",
        "ENABLE_QUOTA_REFRESH": "true",
    }
    for key, value in hostile.items():
        monkeypatch.setenv(key, value)
    first = smoke_script._local_env_values(_args(), tmp_path / "a")
    second = smoke_script._local_env_values(_args(), tmp_path / "b")
    assert first["DB_PATH"] == str(tmp_path / "a" / "muse-smoke.db")
    assert first["DB_PATH"] != second["DB_PATH"]
    assert first["MUSE_ENV_FILE"] == str(tmp_path / "a" / "absent.env")
    assert first["ENABLE_HOSTED_RUNNER"] == "false"
    assert first["ENABLE_MUSE_DIRECT_RUNNER"] == "false"
    assert first["ENABLE_SCHEDULER"] == "false"
    assert first["ENABLE_QUOTA_REFRESH"] == "false"
    assert first["JWT_SECRET"] != hostile["JWT_SECRET"]
    assert first["ADMIN_PASSWORD"] == _args().password != hostile["ADMIN_PASSWORD"]
    assert first["WB2API_API_KEY"] != hostile["WB2API_API_KEY"]
    assert first["WB2API_BASE_URL"].startswith("http://127.0.0.1")
    assert first["STATIC_DIR"].startswith(str(tmp_path / "a"))
    assert first["NOVNC_DIR"].startswith(str(tmp_path / "a"))
    smoke_script._apply_local_env(first)
    assert os.environ["DB_PATH"] == first["DB_PATH"]
    assert os.environ["ENABLE_QUOTA_REFRESH"] == "false"
    assert os.environ["MUSE_ENV_FILE"] == first["MUSE_ENV_FILE"]


def test_local_network_guard_blocks_external_hosts(monkeypatch):
    smoke_script = _import_script(monkeypatch)
    with smoke_script._local_network_guard():
        with socket.socket() as sock:
            try:
                sock.connect(("198.51.100.10", 80))
            except OSError as error:
                assert "external network blocked" in str(error)
            else:  # pragma: no cover - guard failure
                raise AssertionError("external network was not blocked")
    original = socket.socket.connect
    assert original is not None


def test_strict_summary_fails_on_skip(monkeypatch, capsys):
    smoke_script = _import_script(monkeypatch)
    strict = smoke_script.Smoke(object(), True, "admin", "pass", strict=True)
    strict.rows.append(("scenario", "SKIP", 1.0, "skipped"))
    assert strict.summary() == 1
    relaxed = smoke_script.Smoke(object(), True, "admin", "pass", strict=False)
    relaxed.rows.append(("scenario", "SKIP", 1.0, "skipped"))
    assert relaxed.summary() == 0
    capsys.readouterr()


def _run_sandbox(tmp_path: Path, extra: list[str] | None = None):
    sandbox_tmp = tmp_path / "tmp"
    sandbox_tmp.mkdir()
    env = os.environ.copy()
    env.update({
        "TEMP": str(sandbox_tmp),
        "TMP": str(sandbox_tmp),
        "TMPDIR": str(sandbox_tmp),
        "MUSE_ENV_FILE": str(tmp_path / "hostile.env"),
        "DB_PATH": str(tmp_path / "hostile-real.db"),
        "JWT_SECRET": "hostile-secret-0123456789abcdef",
        "ADMIN_PASSWORD": "hostile-password-12345",
        "WB2API_API_KEY": "sk-hostile-real-key",
        "ENABLE_HOSTED_RUNNER": "true",
        "ENABLE_MUSE_DIRECT_RUNNER": "true",
        "ENABLE_SCHEDULER": "true",
        "ENABLE_QUOTA_REFRESH": "true",
    })
    command = [sys.executable, str(SCRIPT), "--local", "--mode", "sandbox",
               "--password", "ci-smoke-pass-123"]
    command.extend(extra or [])
    return subprocess.run(
        command, cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=180
    )


def test_sandbox_run_ignores_inherited_env_and_has_no_skips(tmp_path):
    hostile_env = tmp_path / "hostile.env"
    hostile_env.write_text("WB2API_API_KEY=sk-from-real-env-file\n", encoding="utf-8")
    hostile_db = tmp_path / "hostile-real.db"
    result = _run_sandbox(tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined[-3000:]
    assert "18 passed, 0 failed, 0 skipped" in combined, combined[-3000:]
    assert not hostile_db.exists(), "sandbox smoke touched inherited DB_PATH"
    leftovers = list((tmp_path / "tmp").glob("muse_smoke_*"))
    assert leftovers == [], f"sandbox workdir leaked: {leftovers}"


def test_sandbox_mode_requires_local_flag(tmp_path):
    env = os.environ.copy()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--mode", "sandbox", "--password", "unit-pass-12345"],
        cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "--local" in (result.stdout + result.stderr)


def test_external_sandbox_refuses_to_run_without_local(tmp_path):
    env = os.environ.copy()
    env.pop("SMOKE_PASSWORD", None)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--mode", "sandbox", "--password", "x",
         "--base-url", "http://127.0.0.1:9"],
        cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "--local" in (result.stdout + result.stderr)
