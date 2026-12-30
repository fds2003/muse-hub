"""Verify one immutable Muse Hub candidate image over real Docker HTTP traffic.

Checks health/version, index-referenced JS/CSS, noVNC static assets and that data
written through the API survives a container restart on the same non-empty volume.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ADMIN_USER = "admin"
ADMIN_PASSWORD = "verify-image-pass-12345"
JWT_SECRET = "verify-image-jwt-secret-0123456789"
ASSET_RE = re.compile(r'(?:src|href)="(/assets/[^"?#]+\.(?:js|css))"')


def _run(args: list[str], timeout: int = 300) -> str:
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"command failed ({result.returncode}): {' '.join(args)}\n"
            f"{result.stdout[-1200:]}\n{result.stderr[-1200:]}"
        )
    return result.stdout.strip()


def _http(base: str, method: str, path: str, token: str | None = None, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(base: str, version: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status, _, raw = _http(base, "GET", "/api/health")
            payload = json.loads(raw.decode("utf-8"))
            data = payload.get("data", payload)
            if status == 200 and data.get("status") == "ok":
                if data.get("version") != version:
                    raise RuntimeError(
                        f"health version {data.get('version')} != expected {version}"
                    )
                return data
            last = f"status={status} body={raw[:160]!r}"
        except (urllib.error.URLError, OSError, ValueError) as error:
            last = str(error)
        time.sleep(2)
    raise RuntimeError(f"health timeout after {timeout}s: {last}")


def _login(base: str) -> str:
    status, _, raw = _http(
        base, "POST", "/api/auth/login",
        body={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
    )
    if status != 200:
        raise RuntimeError(f"login failed: {status} {raw[:200]!r}")
    return json.loads(raw.decode("utf-8"))["data"]["access_token"]


def _check_index_assets(base: str) -> list[str]:
    status, _, raw = _http(base, "GET", "/")
    if status != 200:
        raise RuntimeError(f"index returned {status}")
    html = raw.decode("utf-8", "replace")
    assets = sorted(set(ASSET_RE.findall(html)))
    js = [path for path in assets if path.endswith(".js")]
    css = [path for path in assets if path.endswith(".css")]
    if not js or not css:
        raise RuntimeError(f"index assets incomplete: js={js} css={css}")
    for path in assets:
        asset_status, _, body = _http(base, "GET", path)
        if asset_status != 200 or not body:
            raise RuntimeError(f"asset {path} returned {asset_status} bytes={len(body)}")
    return assets


def _check_novnc(base: str) -> list[str]:
    checked: list[str] = []
    for path in ("/novnc/package.json", "/novnc/vnc.html"):
        status, _, raw = _http(base, "GET", path)
        if status != 200 or not raw:
            raise RuntimeError(f"{path} returned {status}")
        checked.append(path)
    package = json.loads(_http(base, "GET", "/novnc/package.json")[2].decode("utf-8"))
    if package.get("name") != "novnc":
        raise RuntimeError(f"unexpected noVNC package payload: {package}")
    return checked


def _seed_channel(base: str, token: str, slug: str) -> int:
    status, _, raw = _http(
        base, "POST", "/api/channels", token=token,
        body={"slug": slug, "name": "verify persistence", "topic": "restart", "max_hops": 3},
    )
    if status not in (200, 201):
        raise RuntimeError(f"create channel failed: {status} {raw[:200]!r}")
    return int(json.loads(raw.decode("utf-8"))["data"]["id"])


def _channel_exists(base: str, token: str, slug: str) -> bool:
    status, _, raw = _http(base, "GET", "/api/channels?page=1&page_size=100", token=token)
    if status != 200:
        raise RuntimeError(f"list channels failed: {status}")
    items = json.loads(raw.decode("utf-8"))["data"]["items"]
    return any(item.get("slug") == slug for item in items)


def _start_container(image: str, name: str, volume: str, port: int) -> None:
    _run([
        "docker", "run", "-d", "--name", name,
        "--add-host=host.docker.internal:host-gateway",
        "-p", f"127.0.0.1:{port}:8910",
        "-v", f"{volume}:/app/data",
        "-e", f"JWT_SECRET={JWT_SECRET}",
        "-e", f"ADMIN_USERNAME={ADMIN_USER}",
        "-e", f"ADMIN_PASSWORD={ADMIN_PASSWORD}",
        "-e", "ENVIRONMENT=production",
        "-e", "ENABLE_PASSWORDLESS_LOGIN=false",
        "-e", "ENABLE_HOSTED_RUNNER=false",
        "-e", "ENABLE_MUSE_DIRECT_RUNNER=false",
        "-e", "ENABLE_SCHEDULER=false",
        "-e", "ENABLE_QUOTA_REFRESH=false",
        "-e", "MUSE_DEFAULT_PROXY=",
        "-e", "WB2API_BASE_URL=http://127.0.0.1:9/v1",
        "-e", "WB2API_API_KEY=verify-fake-key",
        image,
    ])


def _verify(image: str, version: str, timeout: float) -> dict:
    if not shutil.which("docker"):
        raise RuntimeError("docker CLI not available")
    suffix = uuid.uuid4().hex[:12]
    name = f"muse-verify-{suffix}"
    volume = f"muse-verify-data-{suffix}"
    slug = f"verify-persist-{suffix}"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    report: dict = {"image": image, "version": version, "checks": []}
    _run(["docker", "pull", image], timeout=600)
    _run(["docker", "volume", "create", volume])
    try:
        _start_container(image, name, volume, port)
        report["health"] = _wait_health(base, version, timeout)
        report["checks"].append("health-and-version")
        report["assets"] = _check_index_assets(base)
        report["checks"].append("index-js-css")
        report["novnc"] = _check_novnc(base)
        report["checks"].append("novnc")
        token = _login(base)
        channel_id = _seed_channel(base, token, slug)
        size = _run(["docker", "exec", name, "sh", "-c",
                     "test -s /app/data/muse.db && stat -c %s /app/data/muse.db"])
        report["db_bytes"] = int(size.splitlines()[-1])
        report["checks"].append("seed-data")
        _run(["docker", "restart", name])
        report["health_after_restart"] = _wait_health(base, version, timeout)
        token_after = _login(base)
        if not _channel_exists(base, token_after, slug):
            raise RuntimeError("seeded channel missing after restart")
        report["channel_id"] = channel_id
        report["checks"].append("restart-persistence")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True, text=True, check=False)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a Muse Hub candidate image")
    parser.add_argument("--image", required=True, help="immutable image reference with digest")
    parser.add_argument("--version", required=True, help="expected VERSION")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    try:
        report = _verify(args.image, args.version, args.timeout)
    except Exception as error:  # noqa: BLE001 - CI-friendly failure report
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
