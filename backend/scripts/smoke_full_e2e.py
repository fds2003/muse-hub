#!/usr/bin/env python3
"""Full 18-scenario smoke suite for Muse Hub (docs/11).

readonly mode never writes: it only logs in and inspects existing data.
sandbox mode creates isolated channels/agents/jobs and deletes them in finally.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smoke_support import Smoke, Skipped, require


def _readonly_live(smoke: Smoke) -> str:
    channels = smoke.request("GET", "/api/channels?page=1&page_size=1")
    if not channels["items"]:
        raise Skipped("no channel to inspect")
    data = smoke.request("GET", f"/api/channels/{channels['items'][0]['id']}/live-status")
    return f"items={data['total']}"


def _readonly_scheduled(smoke: Smoke) -> str:
    data = smoke.request("GET", "/api/scheduled-jobs?page=1&page_size=1")
    return f"jobs={data['total']}"


def _readonly_vm(smoke: Smoke) -> str:
    agents = smoke.request("GET", "/api/agents?page=1&page_size=50")
    direct = [a for a in agents["items"] if a.get("transport") == "muse_direct"]
    if not direct:
        raise Skipped("no direct agent")
    data = smoke.request("GET", f"/api/agents/{direct[0]['id']}/vm-files?subdir=your_files")
    return f"files={len(data['files'])}"


def _readonly_openai(smoke: Smoke) -> str:
    data = smoke.request("GET", "/api/settings")
    if not data.get("openai_api_key"):
        raise Skipped("OpenAI key not configured")
    raise Skipped("key plaintext is hidden; refused to invent one")


def _readonly_export(smoke: Smoke) -> str:
    channels = smoke.request("GET", "/api/channels?page=1&page_size=1")
    if not channels["items"]:
        raise Skipped("no channel to export")
    response = smoke.raw("GET", f"/api/channels/{channels['items'][0]['id']}/export?format=markdown")
    require(response.status_code == 200, f"export returned {response.status_code}")
    require("attachment" in response.headers.get("content-disposition", ""), "export headers missing")
    return f"bytes={len(response.content)}"


def _local_env_values(args: argparse.Namespace, workdir: Path) -> dict[str, str]:
    """Force every runtime knob toward an isolated temporary sandbox."""
    return {
        "MUSE_ENV_FILE": str(workdir / "absent.env"),
        "ENVIRONMENT": "smoke",
        "JWT_SECRET": "smoke-jwt-secret-0123456789abcdef",
        "ADMIN_USERNAME": args.username,
        "ADMIN_PASSWORD": args.password,
        "DB_PATH": str(workdir / "muse-smoke.db"),
        "PUBLIC_BASE_URL": "http://testserver",
        "ENABLE_HOSTED_RUNNER": "false",
        "ENABLE_MUSE_DIRECT_RUNNER": "false",
        "ENABLE_SCHEDULER": "false",
        "ENABLE_QUOTA_REFRESH": "false",
        "WB2API_BASE_URL": "http://127.0.0.1:9/v1",
        "WB2API_API_KEY": "smoke-fake-upstream-key",
        "MUSE_DEFAULT_PROXY": "",
        "APPROVAL_PIN": "",
        "CORS_ORIGINS": "*",
        "ENABLE_PASSWORDLESS_LOGIN": "false",
        "STATIC_DIR": str(workdir / "absent-static"),
        "NOVNC_DIR": str(workdir / "absent-novnc"),
    }


def _apply_local_env(values: dict[str, str]) -> None:
    """Overwrite inherited environment and real .env values with sandbox settings."""
    for key, value in values.items():
        os.environ[key] = value


def _load_local_client():
    """Import the app only after the isolated environment is in place."""
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def _cleanup_workdir(workdir: Path) -> None:
    """Dispose SQLite connections, then remove the temporary smoke directory."""
    try:
        from app.core.db import engine

        engine.dispose()
    except Exception:  # noqa: BLE001 - cleanup must never mask smoke results
        pass
    for _ in range(5):
        shutil.rmtree(workdir, ignore_errors=True)
        if not workdir.exists():
            return
        time.sleep(0.2)


def _local_client(args: argparse.Namespace):
    workdir = Path(tempfile.mkdtemp(prefix="muse_smoke_"))
    _apply_local_env(_local_env_values(args, workdir))
    return _load_local_client(), workdir


def _remote_client(args: argparse.Namespace):
    import httpx

    return httpx.Client(base_url=args.base_url.rstrip("/"), timeout=args.timeout)


@contextlib.contextmanager
def _local_network_guard():
    """Reject non-loopback sockets while running locally mocked scenarios."""
    original = socket.socket.connect

    def guarded(self, address):
        if isinstance(address, tuple) and address:
            host = str(address[0])
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise OSError(f"external network blocked in local smoke: {host}")
        return original(self, address)

    socket.socket.connect = guarded
    try:
        yield
    finally:
        socket.socket.connect = original


def _checks(smoke: Smoke):
    """Build the full 18-scenario table used by sandbox mode."""
    from smoke_scenarios_a import check_auth, check_channels, check_concurrent, check_stop, check_websocket
    from smoke_scenarios_b import check_choice_and_approval, check_live_status, check_secret
    from smoke_scenarios_c import check_media, check_memory
    from smoke_scenarios_d import check_device_guard, check_persona, check_scheduled, check_side_chat
    from smoke_scenarios_e import check_export, check_openai, check_proxy, check_vm_files

    return [
        ("01 auth and rate limit", check_auth),
        ("02 websocket events", check_websocket),
        ("03 channel lifecycle and hops", check_channels),
        ("04 concurrent run ordering", check_concurrent),
        ("05 stop generation", check_stop),
        ("06 live progress", check_live_status),
        ("07 secret burn-after-reading", check_secret),
        ("08 choice and approval cards", check_choice_and_approval),
        ("09 media attachments", check_media),
        ("10 three-tier memory and burn", check_memory),
        ("11 persona burn and sync", check_persona),
        ("12 side-chat isolation", check_side_chat),
        ("13 official app device guard", check_device_guard),
        ("14 scheduled jobs", check_scheduled),
        ("15 VM file traversal guard", check_vm_files),
        ("16 hot proxy and network", check_proxy),
        ("17 OpenAI compatibility", check_openai),
        ("18 Markdown export", check_export),
    ]


def _readonly_checks(smoke: Smoke):
    """Keep read-only probes and skip every scenario that writes to the server."""
    probes = {"06": _readonly_live, "14": _readonly_scheduled, "15": _readonly_vm,
              "17": _readonly_openai, "18": _readonly_export}
    keep = set(probes) | {"01"}
    table = []
    for name, function in _checks(smoke):
        prefix = name.split(" ", 1)[0]
        if prefix in probes:
            table.append((name, probes[prefix]))
        elif prefix in keep:
            table.append((name, function))
        else:
            table.append((name, lambda _smoke: (_ for _ in ()).throw(Skipped("readonly mode: write scenario"))))
    return table


def _execute_table(args: argparse.Namespace, client, smoke: Smoke) -> None:
    """Run health/login and the selected scenario table."""
    with client:
        health = client.get("/api/health")
        require(health.status_code == 200, f"health returned {health.status_code}")
        smoke.login()
        table = _checks(smoke)
        if args.mode == "readonly":
            table = _readonly_checks(smoke)
        for name, function in table:
            smoke.run(name, lambda fn=function: fn(smoke))
        if args.mode == "sandbox":
            smoke.cleanup()


def main(argv: list[str] | None = None) -> int:
    """Run the table, always cleaning sandbox data, and return an exit code."""
    parser = argparse.ArgumentParser(description="Muse Hub full 18-scenario smoke")
    parser.add_argument("--base-url", default=os.getenv("SMOKE_BASE_URL", "http://127.0.0.1:8910"))
    parser.add_argument("--username", default=os.getenv("SMOKE_USERNAME", "admin"))
    parser.add_argument("--password", default=os.getenv("SMOKE_PASSWORD", ""))
    parser.add_argument("--mode", choices=["readonly", "sandbox"], default="readonly")
    parser.add_argument("--local", action="store_true", help="use an isolated TestClient database")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)
    if args.mode == "sandbox" and not args.local:
        parser.error("sandbox mode requires --local for an isolated temporary database")
    if not args.password:
        args.password = getpass.getpass("admin password: ")
    workdir: Path | None = None
    started = time.perf_counter()
    try:
        if args.local:
            workdir = Path(tempfile.mkdtemp(prefix="muse_smoke_"))
            _apply_local_env(_local_env_values(args, workdir))
            client = _load_local_client()
        else:
            client = _remote_client(args)
        smoke = Smoke(client, args.local, args.username, args.password, strict=args.mode == "sandbox")
        guard = _local_network_guard() if args.local else contextlib.nullcontext()
        with guard:
            _execute_table(args, client, smoke)
    finally:
        if workdir is not None:
            _cleanup_workdir(workdir)
    print(f"mode={args.mode} local={args.local} total={(time.perf_counter() - started):.1f}s")
    return smoke.summary()


if __name__ == "__main__":
    sys.exit(main())
