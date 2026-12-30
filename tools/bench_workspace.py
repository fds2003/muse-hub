"""Measure workspace latency and DOM size on a fixed synthetic sample.

Sample: 10 group channels, target channel with 2,000 messages (Markdown and
images), multi-page history. Starts an isolated local server with a temporary
SQLite database and no real credentials. Never reads a real .env or touches
production data.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8cf00000401010018dd8db10000000049454e44ae426082"
)
PASSWORD = "bench-pass-12345"
JWT = "bench-jwt-secret-0123456789abcdef"


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_env(workdir: Path, port: int) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "MUSE_ENV_FILE": str(workdir / "absent.env"),
        "DB_PATH": str(workdir / "muse.db"),
        "JWT_SECRET": JWT,
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": PASSWORD,
        "ENVIRONMENT": "bench",
        "ENABLE_PASSWORDLESS_LOGIN": "false",
        "ENABLE_HOSTED_RUNNER": "false",
        "ENABLE_MUSE_DIRECT_RUNNER": "false",
        "ENABLE_SCHEDULER": "false",
        "ENABLE_QUOTA_REFRESH": "false",
        "WB2API_BASE_URL": "http://127.0.0.1:9/v1",
        "WB2API_API_KEY": "bench-fake-key",
        "MUSE_DEFAULT_PROXY": "",
        "APPROVAL_PIN": "",
        "CORS_ORIGINS": "*",
        "STATIC_DIR": str(ROOT / "frontend" / "dist"),
        "NOVNC_DIR": str(workdir / "absent-novnc"),
        "PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
        "PYTHONPATH": str(BACKEND),
    })
    return env


def _wait_health(base: str, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{base}/api/health", timeout=2)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError("bench server did not start")


def _percentile(values: list[float], ratio: float = 0.95) -> float:
    ordered = sorted(values)
    index = min(int(len(ordered) * ratio), len(ordered) - 1)
    return round(ordered[index], 2)


def _seed(client: httpx.Client, base: str, db_path: Path) -> tuple[int, str]:
    login = client.post(f"{base}/api/auth/login",
                        json={"username": "admin", "password": PASSWORD}).json()["data"]
    token = login["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    upload = client.post(f"{base}/api/media/upload", headers=headers,
                         files={"file": ("pixel.png", PNG, "image/png")}).json()["data"]
    channel_ids = []
    for index in range(10):
        slug = f"bench-{index}"
        response = client.post(f"{base}/api/channels", headers=headers, json={
            "slug": slug, "name": f"Benchmark {index}", "topic": "sample", "max_hops": 3,
        })
        channel_ids.append(int(response.json()["data"]["id"]))
    target = channel_ids[0]
    meta = json.dumps({"attachments": [upload]})
    rows = []
    for index in range(2000):
        markdown = index % 25 == 0
        content = f"# Heading {index}\n\n**bold** and `code`" if markdown else f"message {index}"
        rows.append((target, "human", 1, "admin", "chat", content, "[]",
                     meta if index % 50 == 0 else "{}", 0, "2026-12-30 00:00:00"))
    with sqlite3.connect(db_path, timeout=30) as connection:
        connection.executemany(
            "INSERT INTO messages (channel_id, sender_type, sender_id, sender_name, msg_type, "
            "content, mentions_json, meta_json, hop_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows,
        )
        connection.commit()
    return target, token


def _backend_latency(base: str, token: str, target: int) -> dict[str, float]:
    headers = {"Authorization": f"Bearer {token}"}
    samples = {"messages_first_page": [], "messages_older_page": [], "channels": [],
               "interactions": []}
    with httpx.Client(base_url=base, headers=headers, timeout=20) as client:
        before = 50
        for _ in range(30):
            started = time.perf_counter()
            client.get(f"/api/channels/{target}/messages?page=1&page_size=60").raise_for_status()
            samples["messages_first_page"].append(time.perf_counter() - started)
            started = time.perf_counter()
            client.get(f"/api/channels/{target}/messages?page=1&page_size=50&before_id={before}").raise_for_status()
            samples["messages_older_page"].append(time.perf_counter() - started)
            started = time.perf_counter()
            client.get("/api/channels?page=1&page_size=100").raise_for_status()
            samples["channels"].append(time.perf_counter() - started)
            started = time.perf_counter()
            client.get("/api/interactions?page=1&page_size=100").raise_for_status()
            samples["interactions"].append(time.perf_counter() - started)
    return {name: _percentile(values) for name, values in samples.items()}


def _login_ui(page, base: str) -> None:
    page.goto(base, wait_until="domcontentloaded")
    page.locator("input[autocomplete='username']").fill("admin")
    page.locator("input[type='password']").fill(PASSWORD)
    page.locator("button[type='submit']").click()
    page.locator("button", has_text="Benchmark 0").first.wait_for(state="visible", timeout=20000)


def _browser_metrics(base: str, target: int) -> dict:
    from playwright.sync_api import sync_playwright

    first_screen, switches, older_pages = [], [], []
    dom_nodes = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            for _ in range(5):
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                started = time.perf_counter()
                page.goto(base, wait_until="domcontentloaded")
                page.locator("input[autocomplete='username']").fill("admin")
                page.locator("input[type='password']").fill(PASSWORD)
                page.locator("button[type='submit']").click()
                page.locator("button", has_text="Benchmark 0").first.wait_for(state="visible", timeout=20000)
                first_screen.append(time.perf_counter() - started)
                context.close()

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.goto(base, wait_until="domcontentloaded")
            page.locator("input[autocomplete='username']").fill("admin")
            page.locator("input[type='password']").fill(PASSWORD)
            page.locator("button[type='submit']").click()
            page.locator("button", has_text="Benchmark 0").first.wait_for(state="visible", timeout=20000)
            for index in range(10):
                started = time.perf_counter()
                with page.expect_response(
                    lambda r, idx=index: f"/api/channels/" in r.url and "/messages?" in r.url
                    and f"channels/" in r.url and r.url.split("channels/")[1].split("/")[0].isdigit()
                ) as response_info:
                    page.locator("button", has_text=f"Benchmark {index}").first.click()
                page.wait_for_timeout(50)
                response_info.value.finished()
                switches.append(time.perf_counter() - started)
                if index == 0:
                    page.locator("[data-testid='chat-feed'] [data-msg-id]").first.wait_for(
                        state="visible", timeout=15000)
                    for _ in range(3):
                        button = page.locator("[data-testid='chat-feed'] button").first
                        if button.count() == 0 or not button.is_enabled():
                            break
                        before_count = page.locator("[data-testid='chat-feed'] [data-msg-id]").count()
                        started = time.perf_counter()
                        button.click()
                        page.wait_for_function(
                            "prev => document.querySelectorAll(\"[data-testid='chat-feed'] [data-msg-id]\").length > prev",
                            arg=before_count, timeout=15000,
                        )
                        older_pages.append(time.perf_counter() - started)
                    dom_nodes = page.locator("*").count()
            context.close()
        finally:
            browser.close()
    return {
        "first_screen_p95_seconds": _percentile(first_screen),
        "channel_switch_p95_seconds": _percentile(switches),
        "load_older_p95_seconds": _percentile(older_pages) if older_pages else 0,
        "loaded_pages": len(older_pages),
        "dom_nodes_after_pages": dom_nodes,
    }


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="muse_bench_", dir=tempfile.gettempdir()))
    port = _port()
    base = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND), env=_server_env(workdir, port),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_health(base)
        with httpx.Client(timeout=30) as client:
            target, token = _seed(client, base, workdir / "muse.db")
        report = {
            "sample": {"channels": 10, "target_messages": 2000, "markdown_every": 25,
                       "image_every": 50, "backend_runs": 30, "browser_runs": 5},
            "backend_p95_seconds": _backend_latency(base, token, target),
            "browser": _browser_metrics(base, target),
        }
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        shutil.rmtree(workdir, ignore_errors=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
