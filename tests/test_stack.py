from __future__ import annotations

import json
import re

import pytest
from mecha.authority import Mode
from mecha.errors import MechaError

from paperpilot.config import Settings
from paperpilot.context import build_context
from paperpilot.mecha_adapter import config as config_mod
from paperpilot.mecha_adapter.commands import _handler_adapter
from paperpilot.mecha_adapter.scope import build_scope_policy
from paperpilot.mecha_adapter.stack import build_stack
from paperpilot.mecha_adapter.tools import build_tools

NAME_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")


def names(stack) -> list[str]:
    return [schema["name"] for schema in stack.tools.schemas()]


def test_every_command_is_projected_as_a_tool(stack):
    """**结构**：命令投影成工具，不手抄第二份清单。

    只断言"每条命令都在工具面里"，不数总数——数会把"加一个读工具"变成一次改测试。
    """
    surface = set(names(stack))
    missing = [name for name in stack.command_names if name not in surface]
    assert not missing, f"这些命令没投影成工具：{missing}"
    assert {"read_paper", "read_profile", "find_papers"} <= surface


def test_every_schema_has_description_and_parameters(stack):
    for schema in stack.tools.schemas():
        assert schema["description"].strip()
        assert isinstance(schema["parameters"], dict)
        for param, info in (schema["parameters"] or {}).items():
            assert info.get("type"), f"{schema['name']}.{param} 缺 type"
            # 参数没描述 = 模型只能猜（旧版的血泪教训）
            assert info.get("description"), f"{schema['name']}.{param} 缺 description"


def test_long_lists_are_capped_and_say_so(stack, paper):
    for index in range(30):
        paper(f"2610.030{index:02d}")
        stack.repo.record(actor="ai", op="test_op", target=f"p{index}")
    result = stack.tools.execute("read_activity", {"limit": 50})
    value = result["value"]
    assert len(value["events"]) == 20
    truncated = value["_events_truncated"]
    assert truncated["kept"] == 20
    assert truncated["total"] > 20
    assert truncated["where"]


def test_boot_restores_saved_config_and_only_seeds_missing_keys(ctx, tmp_path):
    first = build_stack(ctx, root=tmp_path / "boot1")
    try:
        assert set(first.gate.snapshot) == set(config_mod.CONFIG_KEYS)
        first.gate.set(first.channels["human"], "half_life_days", 45, reason="test")
        before = first.software.history.last_seq
    finally:
        first.close()

    defaults = Settings(data_dir=ctx.settings.data_dir, half_life_days=30)
    restarted = build_context(settings=defaults)
    try:
        assert restarted.settings.half_life_days == 30
        second = build_stack(restarted, root=tmp_path / "boot2")
        try:
            assert second.gate.snapshot["half_life_days"] == 45
            assert second.settings.half_life_days == 45
            assert second.software.history.last_seq == before
            config_mod.seed(second.gate, Settings(half_life_days=30))
            assert second.gate.snapshot["half_life_days"] == 45
            assert second.software.history.last_seq == before
        finally:
            second.close()
    finally:
        restarted.close()


def test_score_papers_covers_the_whole_window(stack, paper):
    """候选面由时间窗决定，不由 limit 决定——旧写法 `limit*4` 会漏掉窗口里更早的论文。"""
    for index in range(30):
        paper(f"2610.070{index:02d}", published="2026-10-22 00:00:00")
    paper("2610.07099", title="optical tweezer array engineering",
          published="2026-10-19 00:00:00")
    # ⚠ 用显式 windows 而不是 days：days 相对"现在"，判据会随一天里的几点钟红绿跳
    result = stack.tools.execute("score_papers", {"windows": "2026-10-19~2026-10-25",
                                                  "limit": 5})
    value = result["value"]
    assert value["pool"] == 31
    assert len(value["results"]) == 5


def test_score_papers_can_target_a_month_window(stack, paper):
    """历史窗口（比如某个月）评不了就只能靠 days，days 表达不了"1 月"。"""
    paper("2610.09001", title="January paper on optical tweezer array",
          published="2026-01-15 00:00:00")
    paper("2610.09002", title="February paper", published="2026-02-15 00:00:00")
    result = stack.tools.execute("score_papers",
                                 {"windows": "2026-01-01~2026-01-31", "limit": 5})
    value = result["value"]
    assert value["pool"] == 1
    assert value["results"][0]["arxiv_id"] == "2610.09001"


def test_cap_reports_bytes_when_over_budget():
    from paperpilot.mecha_adapter.limits import BUDGET_BYTES, cap
    big = {"papers": [{"t": "x" * 20000} for _ in range(6)]}
    out = cap(big)
    assert len(out["papers"]) == 5
    assert out["_bytes"]["budget"] == BUDGET_BYTES


def test_write_tool_goes_through_gate_and_leaves_operation_id(stack, paper):
    aid = paper("2610.01001")
    result = stack.tools.execute("set_paper_state", {"arxiv_id": aid, "starred": True})
    assert result["is_error"] is False, result
    assert result["value"]["starred"] is True
    assert stack.repo.paper_view(aid)["reading"]["starred"] is True

    audits = [event for event in stack.repo.events(op_prefix="command.")
              if event["target"] == "" or True]
    assert any(event["op"] == "command.set_paper_state" for event in audits)
    writes = [event for event in stack.repo.events(op_prefix="set_paper_state")]
    assert writes and writes[0]["operation_id"]


def test_observation_uses_bounded_sqlite_reads_after_restart(ctx, tmp_path, paper, monkeypatch):
    first = build_stack(ctx, root=tmp_path / "first")
    try:
        aid = paper()
        receipt = first.invoke("write_linear", {
            "title": "Observation", "entries": [{"arxiv_id": aid, "why": "test"}],
        })
        assert not receipt["is_error"], receipt
        assert first.software.runs.list() == []
        operation_id = receipt["operation_id"]
        result_ref = receipt["result_ref"]
        expected = first.software.monitor.read().summary
    finally:
        first.close()

    original_since = ctx.repo.events_log.since

    def forbid_full_replay(seq, **options):
        assert seq > 0
        return original_since(seq, **options)

    monkeypatch.setattr(ctx.repo.events_log, "since", forbid_full_replay)
    second = build_stack(ctx, root=tmp_path / "second")
    try:
        monitor = second.software.monitor
        first_page = monitor.list_operations(limit=1)
        assert first_page["operations"][0]["operation_id"] == operation_id
        assert first_page["coverage"]["storage"]["first_seq"] == 1
        facts = monitor.query_operation(operation_id)
        assert facts["history"]["events"][-1]["op"] == "execution.finished"
        assert result_ref in facts["result_refs"]
        assert monitor.read().summary == expected
        history = second.software.history
        with history.transaction():
            history.append_history("command.pending", after={"ok": False},
                                   operation_id=operation_id)
            observed = monitor.query_operation(operation_id)["history"]["events"]
            assert observed == facts["history"]["events"]
            assert monitor.read().summary == expected
        assert monitor.read().summary["failed_writes"] == expected["failed_writes"] + 1
    finally:
        second.close()


def test_write_linear_is_incremental_and_returns_checkup(stack, paper):
    """增量语义：两次调用并成一份稿，**顺序＝首次出现的顺序**，改一条只发那一条；
    没提到的条目不动，要删必须写进 remove。"""
    first, second, third = (paper(f"2610.01{n:03d}") for n in (1, 2, 3))
    one = stack.tools.execute("write_linear", {
        "title": "1024", "entries": [{"arxiv_id": first, "why": "对口"},
                                     {"arxiv_id": second, "why": "也看"}]})
    assert one["is_error"] is False, one
    assert one["value"]["checkup"]["no_card"] == [first, second]

    two = stack.tools.execute("write_linear", {
        "title": "1024", "entries": [{"arxiv_id": second, "why": "改过"},
                                     {"arxiv_id": third, "why": "补一篇"}]})
    assert two["is_error"] is False, two
    draft = stack.repo.draft("1024")
    entries = draft["payload"]["entries"]
    assert [e["arxiv_id"] for e in entries] == [first, second, third]   # 新增追加到末尾
    assert entries[1]["why"] == "改过"                                  # 就地更新
    assert two["value"]["checkup"]["elements"] == 3

    stack.tools.execute("write_linear", {"title": "1024", "remove": [second]})
    left = [e["arxiv_id"] for e in stack.repo.draft("1024")["payload"]["entries"]]
    assert left == [first, third]


def test_write_network_merges_nodes_and_fills_paper_titles(stack, paper):
    """网络增量：节点按 id 认人；论文节点只给 arxiv_id，标题由代码从库里补。"""
    aid = paper("2610.01004", title="一篇有标题的论文")
    root = {"id": "root", "kind": "badge", "label": "中心"}
    once = stack.tools.execute("write_network", {
        "title": "谱系", "nodes": [root, {"id": "p1", "kind": "paper", "arxiv_id": aid}]})
    assert once["is_error"] is False, once
    nodes = stack.repo.draft("谱系")["payload"]["nodes"]
    assert nodes[1]["label"] == "一篇有标题的论文"        # 省略 label 也能画
    assert "fill" not in nodes[1]                        # 空字段不落盘

    stack.tools.execute("write_network", {
        "title": "谱系", "nodes": [{"id": "p1", "label": "改个名"}],
        "edges": [{"src": "root", "dst": "p1", "label": "代表"}]})
    payload = stack.repo.draft("谱系")["payload"]
    assert len(payload["nodes"]) == 2                    # 合并，不是重复添加
    assert payload["nodes"][1]["label"] == "改个名"      # 就地更新，arxiv_id 保留
    assert payload["nodes"][1]["arxiv_id"] == aid
    assert payload["edges"] == [{"src": "root", "dst": "p1", "label": "代表"}]

    bad = stack.tools.execute("write_network", {
        "title": "x", "nodes": [{"id": "p", "kind": "paper", "arxiv_id": "2610.99999"}]})
    assert bad["is_error"] is True                       # 不在库就写不进去，不静默丢弃
    assert bad["error"]["info"]["kind"] == "bad_draft"


def test_scope_denied_hides_tool_from_projection(ctx, tmp_path):
    """作用域没授予 ⇒ 该工具**根本不投影**（看不见，省得 AI 去试）。"""
    strict = build_stack(ctx, root=tmp_path / "strict")
    limited = build_scope_policy(allow=("library", "fetch"))
    tools = build_tools(ctx, strict.software, policy=limited, side="ai")
    surface = {schema["name"] for schema in tools.schemas()}
    assert "set_paper_state" in surface     # library 已授予
    assert "set_config" not in surface      # config 未授予 → 不投影
    assert "write_network" not in surface    # drafts 未授予 → 不投影


def test_authority_blocks_human_write_when_ai_owns(stack, paper):
    """写权检查在**副作用之前**：拒绝时数据库不能变。"""
    aid = paper("2610.01003")
    stack.authority.switch_mode(Mode.AI, side="human")
    result = stack.invoke_human("set_paper_state", arxiv_id=aid, starred=True)
    assert result["is_error"] is True
    assert stack.repo.paper_view(aid)["reading"]["starred"] is False


def test_read_tool_turns_none_into_default(stack, paper):
    """只读工具同样要扛住"省略参数 → None"（MCP 签名是合成的，没有 Python 默认值）。"""
    paper("2610.02001")
    result = stack.tools.execute("find_papers", {"limit": None, "offset": None})
    assert result["is_error"] is False, result
    assert result["value"]["papers"]
    assert result["value"]["total"] >= 1


def test_none_means_default_for_optional_params():
    """MCP 投影会把没传的可选参数变成 None；适配层必须还原成 handler 的默认值。

    这条是实测撞出来的：`fetch_papers(windows=…)` 走聚合端点时 `regions=None`，
    handler 里 `regions.strip()` 直接炸成 internal_error。
    """
    seen = {}

    def handler(regions: str = "quant-ph", days: int = 3):
        seen.update(regions=regions, days=days)
        return regions

    wrapped = _handler_adapter(handler)
    assert wrapped(context=None, regions=None, days=None) == "quant-ph"
    assert seen == {"regions": "quant-ph", "days": 3}
    assert wrapped(context=None, regions="cond-mat") == "cond-mat"

def test_result_describe_is_cheap_and_read_reads_payload(stack, paper, monkeypatch):
    """describe 只读元数据（不解码草稿正文），read 才取内容；固定修订指向历史版本。"""
    aid = paper("2610.03001")
    first = stack.invoke("write_linear", {
        "title": "结果读面", "entries": [{"arxiv_id": aid, "why": "第一版"}],
        "expected_revision": 0}, side="ai")
    assert not first["is_error"], first
    ref_first = first["result_ref"]
    second = stack.invoke("write_linear", {
        "title": "结果读面", "entries": [{"arxiv_id": aid, "why": "第二版"}],
        "expected_revision": 1}, side="ai")
    assert not second["is_error"], second
    ref_current = second["result_ref"]

    original = stack.repo.draft

    def forbidden(*args, **kwargs):
        raise AssertionError("describe 读了整份草稿")

    monkeypatch.setattr(stack.repo, "draft", forbidden)
    described = stack.software.results.describe(ref_first)
    assert described["availability"] == "available", described
    assert described["revision"] == 1
    assert "value" not in described          # 正文不在 describe 里
    assert described["operation_id"]         # 来源操作可回查
    assert described["bytes"] > 0

    current = stack.software.results.describe(
        stack.software.results.reference("gp_draft", str(second["value"]["draft_id"])))
    assert current["availability"] == "available", current
    assert current["revision"] == 2
    assert current["title"] == "结果读面"
    assert "payload" not in current

    expired = stack.software.results.describe({**ref_first, "revision": 99})
    assert expired["availability"] == "expired"
    assert expired["revision"] == 2
    monkeypatch.setattr(stack.repo, "draft", original)
    assert stack.software.results.read(ref_first)["payload"]["entries"][0]["why"] == "第一版"
    assert stack.software.results.read(ref_current)["payload"]["entries"][0]["why"] == "第二版"


def test_card_result_is_revision_addressed(stack, paper):
    aid = paper("2610.03002")
    receipt = stack.invoke("write_card", {"arxiv_id": aid, "tldr": "一句话"}, side="ai")
    assert not receipt["is_error"], receipt
    described = stack.software.results.describe(receipt["result_ref"])
    assert described["availability"] == "available"
    assert described["revision"] == 1
    assert "value" not in described
    assert stack.software.results.read(receipt["result_ref"])["tldr"] == "一句话"
    missing = stack.software.results.describe(
        stack.software.results.reference("gp_card", "2610.99999"))
    assert missing["availability"] == "missing"

def test_draft_write_records_input_basis_without_run(stack, paper):
    """草稿写的"读基"进执行事实（不建运行记录）——操作页能回答"基于哪一版"。"""
    aid = paper("2610.03003")
    first = stack.invoke("write_linear", {
        "title": "读基", "entries": [{"arxiv_id": aid, "why": "a"}],
        "expected_revision": 0}, side="ai")
    assert not first["is_error"], first
    second = stack.invoke("write_linear", {
        "title": "读基", "entries": [{"arxiv_id": aid, "why": "b"}],
        "expected_revision": 1}, side="ai")
    assert not second["is_error"], second
    facts = stack.software.monitor.query_operation(second["operation_id"])
    started = [event for event in facts["history"]["events"]
               if event["op"] == "execution.started"]
    assert started and started[0]["after"]["input_ref"] == {
        "kind": "gp_draft", "id": "读基", "revision": 1}
    assert stack.software.runs.list() == []

def test_write_card_updates_only_given_fields(stack, paper):
    """增量写卡：没给的字段保持原样，显式空串才是清空。"""
    aid = paper("2610.03100")
    full = stack.invoke("write_card", {
        "arxiv_id": aid, "tldr": "总括", "problem": "问题", "method": "方法",
        "results": "结果", "novelty": "贡献", "terms": "neutral atom, tweezer"}, side="ai")
    assert not full["is_error"], full
    part = stack.invoke("write_card", {"arxiv_id": aid, "tldr": "新总括"}, side="ai")
    assert not part["is_error"], part
    card = stack.repo.card(stack.repo.paper(aid)["id"])
    assert card["tldr"] == "新总括"
    assert card["problem"] == "问题" and card["results"] == "结果"
    assert card["terms"] == ["neutral atom", "tweezer"]
    cleared = stack.invoke("write_card", {"arxiv_id": aid, "problem": ""}, side="ai")
    assert not cleared["is_error"], cleared
    card = stack.repo.card(stack.repo.paper(aid)["id"])
    assert card["problem"] == "" and card["results"] == "结果"
    nothing = stack.invoke("write_card", {"arxiv_id": aid}, side="ai")
    assert nothing["is_error"] is True
    assert nothing["error"]["info"]["kind"] == "bad_params"

def test_read_tools_report_stale_profile_without_rebuilding(stack, paper):
    """画像读面（read_profile / score_papers / sample）只报旧、不写账、不重算。"""
    aid = paper("2610.03200")
    stack.invoke_human("record_signal", arxiv_id=aid, signal="star")
    before = len(stack.repo.events(limit=10000))
    read = stack.tools.execute("read_profile", {})
    score = stack.tools.execute("score_papers", {"days": 365})
    sample = stack.tools.execute("sample", {"n": 1, "days": 365})
    assert read["is_error"] is False and read["value"]["profile"]["stale"] is True
    assert score["is_error"] is False and score["value"]["profile_stale"] is True
    assert sample["is_error"] is False and sample["value"]["profile_stale"] is True
    assert len(stack.repo.events(limit=10000)) == before
    assert not any(event["op"] == "profile.rebuilt" for event in stack.repo.events(limit=1000))
    stack.invoke("recompute_weights", {}, side="ai")
    assert stack.tools.execute("read_profile", {})["value"]["profile"]["stale"] is False


def test_set_paper_state_can_undo_skip(stack, paper):
    """set_paper_state 可以取消跳过；取消只清状态，不再补一条信号。"""
    aid = paper("2610.04001")
    first = stack.invoke("set_paper_state", {"arxiv_id": aid, "skipped": True}, side="ai")
    assert not first["is_error"], first
    assert first["value"]["skipped"] is True
    assert stack.repo.paper_view(aid)["reading"]["skipped"] is True
    before = len(stack.repo.events(op_prefix="signal:uninterested"))
    second = stack.invoke("set_paper_state", {"arxiv_id": aid, "skipped": False}, side="ai")
    assert not second["is_error"], second
    assert second["value"]["skipped"] is False
    assert stack.repo.paper_view(aid)["reading"]["skipped"] is False
    assert len(stack.repo.events(op_prefix="signal:uninterested")) == before

def test_read_skill_exposes_document(stack):
    result = stack.tools.execute("read_skill", {})
    assert not result["is_error"], result
    assert "工具表" in result["value"]["skill"]
    assert result["value"]["chars"] > 1000
