"""Mihomo (Clash Meta) Controller API 客户端的单元测试。

生产环境是 fnOS 上的 OpenClash for fnOS，external-controller 127.0.0.1:9090，
带 secret 鉴权。这里用 httpx 的 MockTransport 验证请求构造与响应解析，不访问
真实 Controller。
"""

import httpx
import pytest

from app.services import mihomo_service


def _client(handler):
    return mihomo_service.MihomoClient(
        base_url="http://127.0.0.1:9090",
        secret="test-secret",
        transport=httpx.MockTransport(handler),
    )


def test_list_nodes_parses_selector_group():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-secret"
        assert request.url.path == "/proxies"
        return httpx.Response(200, json={
            "proxies": {
                "🚀节点选择": {
                    "type": "Selector",
                    "now": "🇺🇸美国节点",
                    "all": ["♻️自动选择", "🇯🇵日本节点", "🇸🇬新加坡01", "🇺🇸美国01"],
                },
            },
        })

    client = _client(handler)
    group, nodes = client.list_nodes("🚀节点选择")
    assert group["type"] == "Selector"
    assert group["now"] == "🇺🇸美国节点"
    assert "🇸🇬新加坡01" in nodes


def test_switch_node_puts_group_name():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = request.read()
        return httpx.Response(204)

    client = _client(handler)
    client.switch_node("🚀节点选择", "🇸🇬新加坡01")
    assert captured["method"] == "PUT"
    # httpx 的 url.path 是解码后的；发送时由 httpx 自动做 UTF-8 百分号编码。
    assert captured["path"] == "/proxies/🚀节点选择"
    import json
    assert json.loads(captured["body"]) == {"name": "🇸🇬新加坡01"}


def test_switch_node_raises_on_error_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Unauthorized"})

    client = _client(handler)
    with pytest.raises(mihomo_service.MihomoError):
        client.switch_node("🚀节点选择", "🇸🇬新加坡01")


def test_list_nodes_raises_when_group_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"proxies": {}})

    client = _client(handler)
    with pytest.raises(mihomo_service.MihomoError):
        client.list_nodes("🚀节点选择")
