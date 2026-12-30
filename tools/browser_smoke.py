"""End-to-end browser smoke for a running or candidate Muse Hub deployment.

Covers desktop and mobile login, sending a message, a hosted agent reply via a
local fake OpenAI-compatible provider, approving an interaction card, and
recovering a missed message after an offline period. Never uses real secrets.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADMIN_PASSWORD = "browser-smoke-pass-12345"
JWT_SECRET = "browser-smoke-jwt-secret-0123456789"


class _FakeProvider(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible chat endpoint returning a deterministic reply."""

    def log_message(self, *_args) -> None:  # noqa: D401 - silence test noise
        return

    def _send(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            body = {}
        messages = body.get("messages") or []
        user_text = ""
        for message in messages:
            if message.get("role") == "user":
                content = message.get("content")
                user_text = content if isinstance(content, str) else str(content)
        reply = f"Agent smoke reply: {user_text[:120]}"
        self._send({
            "id": "chatcmpl-browser-smoke",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }],
        })


def _start_provider() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("0.0.0.0", 0), _FakeProvider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, int(server.server_address[1])


def _request(base: str, method: str, path: str, token: str | None = None,
             body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        status = error.code
    return status, json.loads(raw.decode("utf-8")) if raw else {}


def _data(base: str, method: str, path: str, token: str | None = None,
          body: dict | None = None) -> dict:
    status, payload = _request(base, method, path, token, body)
    if status >= 400:
        raise RuntimeError(f"{method} {path} returned {status}: {payload}")
    return payload.get("data", payload)


def _wait_health(base: str, version: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, payload = _request(base, "GET", "/api/health")
            data = payload.get("data", payload)
            if status == 200 and data.get("status") == "ok" and data.get("version") == version:
                return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(2)
    raise RuntimeError(f"health did not become ready at {base}")


def _login(base: str, username: str, password: str) -> str:
    data = _data(base, "POST", "/api/auth/login",
                 body={"username": username, "password": password})
    return str(data["access_token"])


def _seed(base: str, token: str, provider_url: str, suffix: str) -> dict:
    channel = _data(base, "POST", "/api/channels", token=token, body={
        "slug": f"browser-smoke-{suffix}", "name": f"Browser Smoke {suffix}",
        "topic": "browser smoke", "max_hops": 3,
    })
    agent = _data(base, "POST", "/api/agents", token=token, body={
        "handle": f"smoke-{suffix}", "display_name": f"Smoke Agent {suffix}",
        "transport": "hosted", "model_id": "smoke-model", "llm_base_url": provider_url,
        "llm_api_key": "sk-browser-smoke-fake", "approval_policy": "manual",
    })
    _data(base, "POST", f"/api/channels/{channel['id']}/members", token=token, body={
        "agent_id": agent["id"], "auto_reply": True,
    })
    return {
        "channel_id": int(channel["id"]),
        "channel_name": str(channel["name"]),
        "agent_id": int(agent["id"]),
        "agent_handle": str(agent["handle"]),
        "agent_token": str(agent["agent_token"]),
    }


def _login_ui(page, base: str, username: str, password: str, channel_name: str) -> None:
    page.goto(base, wait_until="domcontentloaded")
    page.locator("input[autocomplete='username']").fill(username)
    page.locator("input[type='password']").fill(password)
    page.locator("button[type='submit']").click()
    page.locator("button", has_text=channel_name).first.wait_for(
        state="visible", timeout=20000
    )


def _open_channel(page, channel_name: str) -> None:
    button = page.locator("button", has_text=channel_name).first
    button.wait_for(state="visible", timeout=15000)
    button.click()
    page.locator("textarea").first.wait_for(state="visible", timeout=15000)


def _send_ui(page, content: str) -> None:
    box = page.locator("textarea").first
    box.fill(content)
    button = page.locator("button").filter(
        has=page.locator("svg[class*='arrow-up']")
    ).first
    if button.count() == 0:
        box.press("Enter")
        return
    button.click()


def _wait_text(page, text: str, timeout: int = 30000) -> None:
    """Wait for text to appear in the chat feed, not the hidden list preview."""
    # MessageBubble renders inside div[class*=rounded] inside the chat feed.
    # Use the feed container scoped to [data-msg-id] rows.
    locator = page.locator("[data-msg-id]").filter(has_text=text).last
    locator.wait_for(state="visible", timeout=timeout)


def _approve_via_ui(page, base: str, title: str, status_token: str,
                    channel_name: str) -> None:
    page.reload(wait_until="domcontentloaded")
    page.locator("button", has_text=channel_name).first.wait_for(
        state="visible", timeout=20000
    )
    nav = page.locator("button:has(svg[class*='shield-check']):visible").first
    nav.click()
    # In the approval center the title appears in the row meta span and the
    # FeishuCard; use get_by_text which finds it in the visible approval view.
    page.get_by_text(title, exact=False).first.wait_for(
        state="visible", timeout=15000
    )
    button = page.locator("button").filter(
        has_text=re.compile(r"^(Approve|批准执行)$")
    ).first
    button.wait_for(state="visible", timeout=15000)
    button.click()
    deadline = time.monotonic() + 15000
    while time.monotonic() < deadline:
        status, payload = _request(
            base, "GET", "/api/interactions?status=approved&page_size=100", token=status_token
        )
        items = payload.get("data", {}).get("items", [])
        if status == 200 and any(item.get("title") == title for item in items):
            return
        time.sleep(0.5)
    raise RuntimeError(f"interaction {title!r} was not approved")


def _offline_recovery(page, context, base: str, token: str, channel_id: int,
                      channel_name: str, suffix: str, mobile: bool) -> None:
    if mobile:
        _open_channel(page, channel_name)
    context.set_offline(True)
    missed = f"missed while offline {suffix}"
    _data(base, "POST", f"/api/channels/{channel_id}/messages", token=token,
          body={"content": missed, "dispatch_mode": "chat"})
    page.wait_for_timeout(1500)
    context.set_offline(False)
    _wait_text(page, missed, timeout=30000)


def _run_viewport(pw, base: str, token: str, seed: dict, suffix: str,
                  name: str, viewport: dict, mobile: bool) -> list[str]:
    browser = pw.chromium.launch(headless=True)
    context = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = context.new_page()
    checks: list[str] = []
    try:
        _login_ui(page, base, "admin", ADMIN_PASSWORD, seed["channel_name"])
        checks.append("login")
        _open_channel(page, seed["channel_name"])
        checks.append("open-channel")
        hello = f"Browser hello {name} {suffix}"
        _send_ui(page, f"@{seed['agent_handle']} {hello}")
        _wait_text(page, hello, timeout=20000)
        checks.append("send-message")
        _wait_text(page, "Agent smoke reply", timeout=45000)
        checks.append("agent-reply")
        approval_title = f"Browser approval {name} {suffix}"
        _data(
            base, "POST", "/api/agent-bridge/interactions", token=seed["agent_token"],
            body={
                "channel_id": seed["channel_id"], "kind": "approval",
                "title": approval_title, "description": "browser smoke approval",
            },
        )
        _approve_via_ui(page, base, approval_title, token, seed["channel_name"])
        checks.append("approval")
        chat_nav = page.locator("button:has(svg[class*='message-square']):visible").first
        if chat_nav.count():
            chat_nav.click()
            page.wait_for_timeout(500)
        _offline_recovery(page, context, base, token, seed["channel_id"],
                          seed["channel_name"], f"{name}-{suffix}", True)
        checks.append("offline-recovery")
    finally:
        context.close()
        browser.close()
    return checks


def _run_browser(base: str, seed: dict, token: str, suffix: str) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:  # pragma: no cover - environment guard
        raise RuntimeError("playwright is not installed (pip install playwright)") from error
    report: dict = {}
    with sync_playwright() as pw:
        report["desktop"] = _run_viewport(
            pw, base, token, seed, suffix, "desktop",
            {"width": 1440, "height": 900}, False,
        )
        report["mobile"] = _run_viewport(
            pw, base, token, seed, suffix, "mobile",
            {"width": 390, "height": 844}, True,
        )
    return report


def _run_cmd(args: list[str], timeout: int = 300) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(args)}\n{result.stderr[-1000:]}")
    return result.stdout.strip()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_container(image: str, name: str, volume: str, port: int,
                     env: dict[str, str]) -> None:
    command = [
        "docker", "run", "-d", "--name", name,
        "--add-host=host.docker.internal:host-gateway",
        "-p", f"127.0.0.1:{port}:8910", "-v", f"{volume}:/app/data",
    ]
    for key, value in env.items():
        command.extend(["-e", f"{key}={value}"])
    command.append(image)
    _run_cmd(command)


def _container_env(provider_url: str) -> dict[str, str]:
    return {
        "JWT_SECRET": JWT_SECRET,
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": ADMIN_PASSWORD,
        "ENVIRONMENT": "production",
        "ENABLE_PASSWORDLESS_LOGIN": "false",
        "ENABLE_HOSTED_RUNNER": "true",
        "ENABLE_MUSE_DIRECT_RUNNER": "false",
        "ENABLE_SCHEDULER": "false",
        "ENABLE_QUOTA_REFRESH": "false",
        "MUSE_DEFAULT_PROXY": "",
        "WB2API_BASE_URL": "http://127.0.0.1:9/v1",
        "WB2API_API_KEY": "browser-smoke-fake",
    }


def _run_with_image(image: str, version: str, timeout: float) -> dict:
    if not shutil.which("docker"):
        raise RuntimeError("docker CLI not available")
    provider, provider_port = _start_provider()
    suffix = uuid.uuid4().hex[:10]
    name = f"muse-browser-{suffix}"
    volume = f"muse-browser-data-{suffix}"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    provider_url = f"http://host.docker.internal:{provider_port}/v1"
    env = _container_env(provider_url)
    try:
        _run_cmd(["docker", "pull", image], timeout=600)
        _run_cmd(["docker", "volume", "create", volume])
        _start_container(image, name, volume, port, env)
        _wait_health(base, version, timeout)
        token = _login(base, "admin", ADMIN_PASSWORD)
        seed = _seed(base, token, provider_url, suffix)
        report = _run_browser(base, seed, token, suffix)
        return {"ok": True, "image": image, "version": version, "checks": report}
    finally:
        provider.shutdown()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", volume],
                       capture_output=True, text=True, check=False)


def _run_with_base(base_url: str, provider_url: str | None) -> dict:
    provider = None
    try:
        if provider_url:
            public_url = provider_url
        else:
            provider, port = _start_provider()
            public_url = f"http://127.0.0.1:{port}/v1"
        base = base_url.rstrip("/")
        suffix = uuid.uuid4().hex[:10]
        token = _login(base, "admin", ADMIN_PASSWORD)
        seed = _seed(base, token, public_url, suffix)
        checks = _run_browser(base, seed, token, suffix)
        return {"ok": True, "base_url": base, "checks": checks}
    finally:
        if provider is not None:
            provider.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muse Hub browser smoke")
    parser.add_argument("--image", help="immutable candidate image reference with digest")
    parser.add_argument("--version", default="", help="expected version for --image mode")
    parser.add_argument("--base-url", default="http://127.0.0.1:8910")
    parser.add_argument("--provider-url", default=None,
                        help="fake provider URL reachable from the target server")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    try:
        if args.image:
            if not args.version:
                parser.error("--version is required with --image")
            report = _run_with_image(args.image, args.version, args.timeout)
        else:
            report = _run_with_base(args.base_url, args.provider_url)
    except Exception as error:  # noqa: BLE001 - CI-friendly failure report
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
