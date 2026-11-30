"""Web 面只测**结构**，不测"页面上该显示哪句话"。

判断标准：这条断言挂了，是**页面结构坏了**（路由不通、写绕过门），还是**文案/布局换了**？
只有前者值得留。后者是监控前端具体事务，改一次文案就要改一次测试，成本远大于收益。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from paperpilot.web import create_app

PAGES = ("/", "/network", "/profile", "/dashboard", "/settings")


@pytest.fixture
def client(stack):
    return TestClient(create_app(stack))


def make_linear(ctx, ids, title="测试稿"):
    entries = [{"arxiv_id": aid, "why": "因为对口"} for aid in ids]
    return ctx.repo.save_draft(kind="linear", title=title, note="",
                               payload={"entries": entries})


def test_every_page_renders(client):
    """五个展示/控制页都能出 200——空库也不许炸。"""
    for path in PAGES:
        assert client.get(path).status_code == 200, path


def test_page_writes_go_through_command_face(ctx, client, paper):
    """**结构**：页面上的写必须经命令面 ⇒ 一定有 `command.<name>` 审计事件。

    这是"写只有一条路"的可观测证据；比断言按钮上写了什么字稳得多。
    """
    aid = paper("2610.07002")
    make_linear(ctx, [aid])
    client.post(f"/papers/{aid}/star", data={"next_url": "/"})
    audited = [event["op"] for event in ctx.repo.events(op_prefix="command.")]
    assert "command.set_paper_state" in audited
    assert ctx.repo.paper_view(aid)["reading"]["starred"] is True


def test_outbound_and_download_leave_signals(ctx, client, paper):
    """**关键结果**：点原文/PDF 必须留下 outbound / download 信号（权最重的两个）。

    直接给 arxiv.org 超链接会绕过系统、把这两个信号永久饿死——这条断言守的就是它。
    """
    aid = paper("2610.07003")
    for path, signal in (("go", "outbound"), ("pdf", "download")):
        response = client.get(f"/papers/{aid}/{path}", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("https://arxiv.org/")
        ops = [event["op"] for event in ctx.repo.events(op_prefix="signal:")]
        assert f"signal:{signal}" in ops


def test_settings_config_writes_through_gate(ctx, client, stack):
    """**结构**：设置页的配置写必须落到 Gate 快照（而不是只改进程内变量）。"""
    client.post("/settings/config", data={"half_life_days": "20", "default_regions_n": "4",
                                          "max_pages_per_day": "3", "max_requests": "60",
                                          "recent_draft_days": "5"})
    assert stack.gate.snapshot["half_life_days"] == 20.0

def test_operation_pages_render(client, stack, paper):
    """操作中心：仪表盘列出最近操作，叶子页摊开这笔操作的事实。"""
    aid = paper("2610.08001")
    receipt = stack.invoke_human("set_paper_state", arxiv_id=aid, starred=True)
    assert not receipt["is_error"], receipt
    operation_id = receipt["operation_id"]
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert f"/operations/{operation_id}" in dashboard.text
    detail = client.get(f"/operations/{operation_id}")
    assert detail.status_code == 200
    assert "command.set_paper_state" in detail.text

    written = stack.invoke("write_linear", {
        "title": "操作页", "entries": [{"arxiv_id": aid, "why": "因为"}]}, side="ai")
    assert not written["is_error"], written
    page = client.get(f"/operations/{written['operation_id']}")
    assert page.status_code == 200
    assert "结果引用" in page.text and "gp_draft" in page.text
    assert client.get("/operations/not-a-real-operation").status_code == 200

def test_draft_rename_uses_expected_revision(client, ctx):
    """人面的改名/删除带读取时的修订；旧依据被拒，不覆盖别人已提交的改动。"""
    from urllib.parse import unquote

    draft_id = make_linear(ctx, ["2610.07010"], title="修订稿")
    draft = ctx.repo.draft(draft_id)
    assert draft["revision"] == 1
    page = client.get("/settings").text
    assert 'name="expected_revision"' in page

    ok = client.post(f"/drafts/{draft_id}/rename",
                     data={"title": "改名成功", "expected_revision": draft["revision"]},
                     follow_redirects=False)
    assert ok.status_code == 303
    assert ctx.repo.draft(draft_id)["title"] == "改名成功"

    stale = client.post(f"/drafts/{draft_id}/rename",
                        data={"title": "旧依据", "expected_revision": draft["revision"]},
                        follow_redirects=False)
    assert stale.status_code == 303
    assert "已被改动" in unquote(stale.headers["location"])
    assert ctx.repo.draft(draft_id)["title"] == "改名成功"

def test_network_nodes_carry_hover_preview(stack, ctx, paper):
    """网络页的论文节点带 data-paper，页面里嵌着只读预览数据（标题+一句话+关键词）。"""
    aid = paper("2610.09501")
    ctx.repo.write_card(aid, {"tldr": "一句话总括用于浮窗", "method": "浮窗要显示方法",
                              "terms": ["Rydberg"]})
    ctx.repo.save_draft(kind="network", title="悬停稿", note="",
                        payload={"nodes": [{"id": "a", "arxiv_id": aid, "label": "net node"}],
                                 "edges": []})

    from paperpilot.web import create_app
    from fastapi.testclient import TestClient
    client = TestClient(create_app(stack))
    page = client.get("/network")
    assert page.status_code == 200
    assert f'data-paper="{aid}"' in page.text
    assert 'id="peek"' in page.text

    # 预览数据以 tojson 嵌入（中文会被转义成 \uXXXX），所以解析后再断言
    import json as _json
    import re as _re
    match = _re.search(r"var DATA = (\{.*?\});\n", page.text, _re.S)
    assert match, "页面里没有预览数据"
    previews = _json.loads(match.group(1))
    assert aid in previews
    assert previews[aid]["tldr"] == "一句话总括用于浮窗"
    assert previews[aid]["has_card"] is True
    # 浮窗只放卡里的描述文字：不留关键词、日期、分类（它们是书目条目，不是内容）
    assert "terms" not in previews[aid]
    assert "published" not in previews[aid]
    assert "category" not in previews[aid]
