"""Mihomo (Clash Meta) Controller API client for per-account exit-node routing.

OpenClash for fnOS 暴露标准 Mihomo external-controller（127.0.0.1:9090，带
secret）。本模块封装最小所需的两个端点，让每个 Muse 账号可以绑定独立节点，
建连前切换到该节点以隔离出口 IP（避免同 IP 多账号触发 Meta 风控）。
"""

import logging
from urllib.parse import quote

import httpx

logger = logging.getLogger("muse.mihomo")


class MihomoError(RuntimeError):
    """Controller API request or parse failure."""


class MihomoClient:
    """Thin synchronous client for the Mihomo REST API."""

    def __init__(self, base_url: str, secret: str = "", transport=None, timeout: float = 8.0):
        self._base_url = base_url.rstrip("/")
        self._secret = secret
        self._transport = transport
        self._timeout = timeout

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self._base_url}{path}"
        headers = {"Authorization": f"Bearer {self._secret}"} if self._secret else {}
        try:
            with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                return client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise MihomoError(f"Mihomo Controller 请求失败：{error}") from error

    def list_nodes(self, group: str):
        """Return ``(group_dict, all_node_names)`` for a selector group."""
        response = self._request("GET", "/proxies")
        if response.status_code >= 400:
            raise MihomoError(f"Mihomo Controller 返回 {response.status_code}: {response.text[:200]}")
        proxies = (response.json() or {}).get("proxies") or {}
        if group not in proxies:
            raise MihomoError(f"策略组不存在：{group}")
        entry = proxies[group]
        return entry, list(entry.get("all") or [])

    def switch_node(self, group: str, name: str) -> None:
        """Switch a selector group's current node."""
        path = f"/proxies/{quote(group, safe='')}"
        response = self._request("PUT", path, json={"name": name})
        if response.status_code >= 400:
            raise MihomoError(f"Mihomo Controller 返回 {response.status_code}: {response.text[:200]}")
