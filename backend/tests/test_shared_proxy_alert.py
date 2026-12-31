"""共享代理告警：多个直连账号共用默认出口 IP 时提示 Meta 风控风险。

生产根因：所有 muse_direct 账号的 muse_proxy_url 为空时，全部回退到
MUSE_DEFAULT_PROXY 的同一出口 IP，Meta 对同 IP 多账号有风控，导致部分
账号登录态被踢失效（auth_expired）。
"""


def test_overview_warns_shared_proxy_for_multiple_direct_accounts(client, admin_headers, agent_factory):
    """多个未配独立代理的直连账号触发 shared_proxy 告警。"""
    agent_factory(transport="muse_direct", muse_cookie="hatch_sess=proxy-a")
    agent_factory(transport="muse_direct", muse_cookie="hatch_sess=proxy-b")
    response = client.get("/api/overview", headers=admin_headers)
    assert response.status_code == 200, response.text
    alerts = response.json()["data"]["alerts"]
    shared = [item for item in alerts if item["kind"] == "shared_proxy"]
    assert shared, "多个未配独立代理的账号应触发 shared_proxy 告警"
    assert "Muse 账号共享" in shared[0]["title"]
    assert "风控" in shared[0]["detail"] or "Meta" in shared[0]["detail"]


def test_overview_shared_proxy_alert_is_medium_severity(client, admin_headers, agent_factory):
    """shared_proxy 是风险提示（medium），不是已发生的故障（high）。"""
    agent_factory(transport="muse_direct", muse_cookie="hatch_sess=proxy-sev")
    response = client.get("/api/overview", headers=admin_headers)
    alerts = response.json()["data"]["alerts"]
    shared = [item for item in alerts if item["kind"] == "shared_proxy"]
    if shared:
        assert shared[0]["severity"] == "medium"
