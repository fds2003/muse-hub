"""账号级节点切换路由：muse_node 字段 + 建连前切 Mihomo 节点。

目标：每个 muse_direct 账号绑定独立出口节点，建连前把 Mihomo selector
切到该节点，隔离出口 IP，避免同 IP 多账号触发 Meta 风控。

覆盖两层：
- transport._switch_node 的纯逻辑（是否切换、参数、失败降级）
- _open_gateway 的调用顺序（切节点必须在创建 Gateway 之前）
- API 端到端（muse_node 字段创建/更新/读回）
"""

import sys
import types

from app.core.config import settings
from app.services import mihomo_service
from app.services.muse_direct import transport


def _configure_mihomo(monkeypatch, url="http://127.0.0.1:9090"):
    monkeypatch.setattr(settings, "mihomo_controller_url", url)
    monkeypatch.setattr(settings, "mihomo_controller_secret", "test-secret")
    monkeypatch.setattr(settings, "mihomo_proxy_group", "🚀节点选择")


def test_switch_node_called_for_bound_agent(monkeypatch):
    """账号绑定了节点且配置了 Controller 时，按组名切换该节点。"""
    _configure_mihomo(monkeypatch)
    calls = {}

    class FakeClient:
        def __init__(self, base_url, secret="", transport=None, timeout=8.0):
            calls["base_url"] = base_url
            calls["secret"] = secret

        def switch_node(self, group, name):
            calls["switch"] = (group, name)

    monkeypatch.setattr(mihomo_service, "MihomoClient", FakeClient)

    transport._switch_node("🇸🇬新加坡01")

    assert calls["base_url"] == "http://127.0.0.1:9090"
    assert calls["secret"] == "test-secret"
    assert calls["switch"] == ("🚀节点选择", "🇸🇬新加坡01")


def test_switch_node_skipped_when_node_empty(monkeypatch):
    """账号未绑定节点时不应创建 Mihomo 客户端。"""
    _configure_mihomo(monkeypatch)

    def boom(*_a, **_k):
        raise AssertionError("无节点时不应创建 MihomoClient")

    monkeypatch.setattr(mihomo_service, "MihomoClient", boom)
    transport._switch_node("")
    transport._switch_node(None)


def test_switch_node_skipped_when_controller_empty(monkeypatch):
    """未配置 MIHOMO_CONTROLLER_URL 时静默跳过（不切节点）。"""
    _configure_mihomo(monkeypatch, url="")

    def boom(*_a, **_k):
        raise AssertionError("无 controller 时不应创建 MihomoClient")

    monkeypatch.setattr(mihomo_service, "MihomoClient", boom)
    transport._switch_node("🇸🇬新加坡01")


def test_switch_node_failure_degrades(monkeypatch):
    """切节点失败是 best-effort：降级为当前出口，不阻塞建连。"""
    _configure_mihomo(monkeypatch)

    class BoomClient:
        def __init__(self, *_a, **_k):
            pass

        def switch_node(self, group, name):
            raise mihomo_service.MihomoError("controller down")

    monkeypatch.setattr(mihomo_service, "MihomoClient", BoomClient)
    transport._switch_node("🇸🇬新加坡01")  # 不应抛异常


def test_open_gateway_switches_node_before_connect(monkeypatch):
    """切节点必须发生在创建 Gateway 之前。"""
    _configure_mihomo(monkeypatch)
    order = []

    monkeypatch.setattr(transport, "_switch_node", lambda node: order.append(("switch", node)))

    class FakeGateway:
        def __init__(self, cookies):
            order.append(("gateway", cookies))

    pkg = types.ModuleType("muse_cli")
    sub = types.ModuleType("muse_cli.gateway")
    sub.Gateway = FakeGateway
    pkg.gateway = sub
    monkeypatch.setitem(sys.modules, "muse_cli", pkg)
    monkeypatch.setitem(sys.modules, "muse_cli.gateway", sub)

    transport._open_gateway("cookies", "proxy", "node-x")

    assert order == [("switch", "node-x"), ("gateway", "cookies")]


def test_agent_api_roundtrips_muse_node(client, admin_headers):
    """muse_node 字段经 API 创建/更新/读回全链路持久化。"""
    created = client.post(
        "/api/agents",
        json={
            "handle": "node-agent",
            "display_name": "Node Agent",
            "transport": "muse_direct",
            "muse_cookie": "hatch_sess=node",
            "muse_node": "🇸🇬新加坡01",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["muse_node"] == "🇸🇬新加坡01"

    updated = client.patch(
        f"/api/agents/{data['id']}",
        json={"muse_node": "🇯🇵日本01"},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["muse_node"] == "🇯🇵日本01"

    fetched = client.get(f"/api/agents/{data['id']}", headers=admin_headers)
    assert fetched.json()["data"]["muse_node"] == "🇯🇵日本01"


def test_mihomo_nodes_endpoint_returns_nodes(client, admin_headers, monkeypatch):
    """节点列表端点返回 Controller 当前可选的节点清单。"""
    monkeypatch.setattr(settings, "mihomo_controller_url", "http://127.0.0.1:9090")
    monkeypatch.setattr(settings, "mihomo_controller_secret", "test-secret")
    monkeypatch.setattr(settings, "mihomo_proxy_group", "🚀节点选择")

    class FakeClient:
        def __init__(self, base_url, secret="", transport=None, timeout=8.0):
            pass

        def list_nodes(self, group):
            return (
                {"type": "Selector", "now": "🇸🇬新加坡01"},
                ["♻️自动选择", "🇸🇬新加坡01", "🇯🇵日本01"],
            )

    monkeypatch.setattr(mihomo_service, "MihomoClient", FakeClient)

    response = client.get("/api/settings/mihomo-nodes", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["configured"] is True
    assert data["group"] == "🚀节点选择"
    assert data["current"] == "🇸🇬新加坡01"
    assert "🇯🇵日本01" in data["nodes"]


def test_mihomo_nodes_endpoint_empty_when_unconfigured(client, admin_headers, monkeypatch):
    """未配置 MIHOMO_CONTROLLER_URL 时返回空节点 + configured=False。"""
    monkeypatch.setattr(settings, "mihomo_controller_url", "")
    response = client.get("/api/settings/mihomo-nodes", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["configured"] is False
    assert data["nodes"] == []


def test_mihomo_nodes_endpoint_degrades_on_error(client, admin_headers, monkeypatch):
    """Controller 不可达时降级为空节点 + error，不抛 500。"""
    monkeypatch.setattr(settings, "mihomo_controller_url", "http://127.0.0.1:9090")

    class BoomClient:
        def __init__(self, *_a, **_k):
            pass

        def list_nodes(self, group):
            raise mihomo_service.MihomoError("controller down")

    monkeypatch.setattr(mihomo_service, "MihomoClient", BoomClient)

    response = client.get("/api/settings/mihomo-nodes", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["configured"] is True
    assert data["nodes"] == []
    assert data["error"]

