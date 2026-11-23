"""AI 能力面：读工具直接定义，写工具由命令投影。

**不手抄第二份清单**：写工具的 name/parameters/output 全从 `CommandSpec` 投影，
声明的 scope 若没授予，`project()` 会直接不投影（看不见，省得 AI 去试）。
"""

from __future__ import annotations

import random
from pathlib import Path

from mecha.authority import register_authority_read
from mecha.errors import MechaError
from mecha.projection import project
from mecha.tools import ToolRegistry, define_tool

from .. import drafts as draft_lib
from .. import files as files_lib
from .. import scoring
from ..context import Context
from . import config as config_mod
from .args import with_defaults
from .commands import input_basis
from .limits import KEEP, cap, with_cap
from .params import describe

#: 仓库里的完整操作纪律；MCP 没有 resources，用 read_skill() 按需取。
SKILL_PATH = (Path(__file__).resolve().parents[3]
              / ".agents" / "skills" / "paperpilot" / "SKILL.md")

INSTRUCTIONS = (
    "PaperPilot 论文台账。代码只记账（论文、兴趣画像、扫描账），结果由你写成草稿。\n"
    "第一次用先 read_skill()：完整操作纪律（开工前四样、工作流、35 个工具、写权、误区）。\n"
    "\n"
    "## 怎么干\n"
    "1. 人说要什么 → 挑能力：fetch_papers（分类×日历全量扫）/ fetch_query（短语扫）/ "
    "sample（抽样，可 far 打破茧房）/ score_papers（按画像排序）。\n"
    "2. 进稿的每篇先 read_paper 读摘要，再 write_card 写卡——卡是「读过」的物证。\n"
    "3. write_linear / write_network 落成一份草稿：linear=条目+一句 why；"
    "network=节点+边（论文/文字/便签/框混排，坐标由 Graphviz 算）。"
    "**两者都默认增量**（mode=merge）：只发这一批，按 arxiv_id / 节点 id 认人；"
    "要删必须写进 remove（没提到≠删掉）。整份重来才用 mode=replace。"
    "回执里的 checkup 会告诉你哪些还没卡、哪些近期出现过。\n"
    "4. 草稿名就是情景（「1024」「随手十篇」），人靠名字回想当时要什么。\n"
    "\n"
    "## 纪律\n"
    "- 进稿必须有卡；同一篇别连着端；每条线性条目都要写得出为什么。\n"
    "- 没有「日报/推荐流」这种预设流程——想要什么就说。\n"
    "## 常见下一步\n"
    "- 库里没货：fetch_papers 或 fetch_query；换口味：sample(mode='far')。\n"
    "- 想追脉络：sync_citations(arxiv_id, direction) 之后 citation_graph / "
    "upstream_clusters。\n"
    "- 工具报 unknown_key / bad_config_value：先 read_config 看可写键。"
)

_OBJ = {"type": "object"}


def _window_bounds(text: str) -> tuple[str, str]:
    """把 `from~to` 解析成两个日期串（`score_papers` 的窗口参数用）。"""
    first = (text or "").replace("，", ",").split(",")[0].strip()
    if "~" not in first:
        raise MechaError(f"窗口 {first!r} 缺 `~`", kind="bad_window",
                         hint="格式：2026-01-01~2026-01-31")
    lo, hi = (part.strip() for part in first.split("~", 1))
    if not lo or not hi:
        raise MechaError(f"窗口 {first!r} 两端都要写", kind="bad_window",
                         hint="格式：2026-01-01~2026-01-31")
    return lo, hi


def build_tools(ctx: Context, software, *, policy=None, side: str = "ai") -> ToolRegistry:
    repo, settings = ctx.repo, ctx.settings
    registry = ToolRegistry()

    def read_tool(*, name: str, description: str, parameters: dict, required: list[str],
                  inputs: list[str] | None = None, execute) -> None:
        """注册一个只读工具。

        `required` 是**回执**必填键；`inputs` 是**入参**必填项，要单独给药
        （mecha 的线上 `required` 取自工具声明，不从包装器签名反推）。
        """
        registry.register(define_tool(name=name, description=description,
                                      parameters=describe(parameters, owner=name),
                                      output_schema={"type": "object", "required": required},
                                      required=list(inputs or ()),
                                      # 省略的可选参数会以 None 到达（MCP 签名是合成的）；
                                      # 长列表过体积闸，截断时说清截了多少、去哪看全量。
                                      execute=with_cap(with_defaults(execute),
                                                       where=f"{name} 的结果")))

    def _require_paper(arxiv_id: str) -> dict:
        view = repo.paper_view(arxiv_id)
        if view is None:
            raise MechaError(f"库里没有 {arxiv_id}", kind="not_found",
                             hint="先 fetch_paper(arxiv_id=…)")
        return view

    # ------------------------------------------------------------------ 读
    def _find(query: str = "", term: str = "", limit: int = 20, offset: int = 0) -> dict:
        # 页大小就锁在体积闸的 KEEP 上：这样 `next_offset` 与真正返回的条数**永远一致**。
        limit = max(1, min(KEEP, int(limit)))
        offset = max(0, int(offset))
        query = (query or "").strip()
        term = (term or "").strip()
        if query:
            rows = repo.search(query, term=term, limit=limit)
            total = len(rows)            # 检索是 LIKE 窗口，不做深分页
        else:
            rows = repo.list_papers(limit=limit, offset=offset, term=term)
            total = repo.count_papers(term=term)
        terms = repo.terms_map([p["arxiv_id"] for p in rows])
        papers = [{**_brief(p), "terms": terms.get(p["arxiv_id"], [])} for p in rows]
        out = {"count": len(papers), "papers": papers, "total": total, "offset": offset}
        if not query and offset + len(rows) < total:
            out["next_offset"] = offset + len(rows)
            out["where"] = f"还有 {total - offset - len(rows)} 篇没回；再调 offset=… 续读"
        return out

    read_tool(
        name="find_papers",
        description="找论文：给 query 就搜标题/摘要/编号/关键词/卡的五段；给 term 就只看带这个"
                    "关键词的；都不给就按发布日倒序列出（每页最多 20，续读用 next_offset）。",
        parameters={"query": {"type": "string", "description": "自由检索词；省略=不搜"},
                    "term": {"type": "string", "description": "只看带这个关键词的论文"},
                    "limit": {"type": "integer", "description": "每页条数（默认 20，上限 20）",
                              "default": 20},
                    "offset": {"type": "integer", "description": "从第几条开始（续读用 next_offset）",
                               "default": 0}},
        required=["papers", "count"], execute=_find)

    def _query_terms(q: str = "", limit: int = 50) -> dict:
        limit = max(1, min(int(limit), 200))
        terms = repo.terms_counts(q, limit=limit)
        return {"count": len(terms), "terms": terms}

    read_tool(
        name="query_terms", description="列出库里已有的关键词、篇数和别名。**先查再打**；"
                                        "确属同义词就用 alias_term 合并，别硬造新词。",
        parameters={"q": {"type": "string", "description": "按子串过滤；省略列全部"},
                    "limit": {"type": "integer", "description": "最多几条（默认 50，上限 200）",
                              "default": 50}},
        required=["terms", "count"], execute=_query_terms)


    def _read_skill() -> dict:
        if not SKILL_PATH.is_file():
            raise MechaError("SKILL.md 不在仓库里", kind="not_found",
                             hint=f"预期路径：{SKILL_PATH}")
        text = SKILL_PATH.read_text(encoding="utf-8")
        return {"skill": text, "chars": len(text), "path": str(SKILL_PATH)}

    read_tool(
        name="read_skill",
        description="读 PaperPilot 的完整操作纪律（SKILL.md 全文）：开工前四样、五个工作流、"
                    "35 个工具的分组、写权与作用域、十条误区。第一次用 GP 先读它。",
        parameters={}, required=["skill"], execute=_read_skill)

    def _read_paper(arxiv_id: str) -> dict:
        view = _require_paper(arxiv_id)
        view["notes"] = repo.notes(view["arxiv_id"])
        # 全文文件的绝对路径交给 AI：它有自己的文件工具，读什么、怎么读由它决定。
        # 端口仍然只住端口文件，不在这里暴露。
        store = files_lib.FileStore(Path(settings.data_dir).resolve() / "files")
        for item in view.get("files", []):
            path = store.path(item["sha256"])
            item["path"] = str(path)
            item["exists"] = path.is_file()
        return {"paper": view}

    read_tool(
        name="read_paper", description="一篇论文的全部状态：元数据、卡、人的状态、笔记、进过哪些草稿、"
                                      "已保存的全文文件。files 里带**本地绝对 path**（AI 可直接用自己的"
                                      "文件工具读）与 exists。",
        parameters={"arxiv_id": {"type": "string"}}, required=["paper"],
        inputs=["arxiv_id"], execute=_read_paper)

    def _read_text(arxiv_id: str, offset: int = 0, limit: int = 20000) -> dict:
        view = _require_paper(arxiv_id)
        row = repo.file(view["arxiv_id"], "txt")
        if row is None:
            raise MechaError(f"{view['arxiv_id']} 还没有可读的 TXT 全文", kind="no_fulltext",
                             hint="用户明确要全文时再 fetch_fulltext(arxiv_id=…, kinds='pdf,html,txt')；"
                                  "或把文件放进 data/inbox 后用 paper_file(action='attach')")
        store = files_lib.FileStore(Path(settings.data_dir).resolve() / "files")
        raw = store.read(row["sha256"])
        window = files_lib.text_window(raw.decode("utf-8", "replace"), offset, limit)
        return {"arxiv_id": view["arxiv_id"], **window,
                "file": {"version": row["version"], "bytes": row["bytes"],
                         "stale": row["stale"], "path": str(store.path(row["sha256"]))}}

    read_tool(
        name="read_text", description="按字符窗口读 TXT 的兜底接口。优先用 read_paper.files 的"
                                      "path 自己读；这里只适合想少读一点、或工具打不开文件时。",
        parameters={"arxiv_id": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 20000}},
        required=["arxiv_id", "text", "total"], inputs=["arxiv_id"], execute=_read_text)

    read_tool(
        name="read_profile", description="读兴趣画像：三维 top、衰减后读数、熵、锚点、信号计数。",
        parameters={"top": {"type": "integer", "default": 12}}, required=["profile"],
        execute=lambda top=12: {"profile": scoring.profile_view(repo, settings,
                                                                top=int(top))})

    def _read_draft(ident: str = "") -> dict:
        draft = repo.draft(ident.strip() or None)
        if draft is None:
            raise MechaError(f"没有草稿 {ident!r}", kind="not_found",
                             hint="先 drafts() 看有哪些")
        ids = draft_lib.entry_ids(draft["kind"], draft["payload"])
        papers = repo.papers_by_ids(ids)
        cards = repo.cards_of(ids)
        stars = repo.star_map(ids)
        entries = []
        for aid in ids:
            brief = _brief(papers.get(aid) or {"arxiv_id": aid})
            brief["card"] = cards.get(aid)
            brief["starred"] = bool(stars.get(aid))
            entries.append(brief)
        return {"count": 1, "entry_count": len(entries),
                "draft": {"id": draft["id"], "kind": draft["kind"], "title": draft["title"],
                          "revision": draft["revision"], "payload": draft["payload"],
                          "note": draft["note"], "created_at": draft["created_at"],
                          "updated_at": draft["updated_at"]},
                "entries": entries}

    def _drafts(ident: str = "", kind: str = "") -> dict:
        if (ident or "").strip():
            return _read_draft(ident)
        drafts = repo.drafts(kind=kind)
        return {"count": len(drafts),
                "drafts": [draft_lib.describe(d) for d in drafts],
                "defaults": {"linear": repo.setting("page.linear.default", ""),
                             "network": repo.setting("page.network.default", "")}}

    read_tool(
        name="drafts",
        description="给 ident 就读那一份（省略取最近修改，带卡与收藏态）；不给就列出草稿清单和"
                    "每页默认。",
        parameters={"ident": {"type": "string", "default": "",
                              "description": "草稿 id 或标题；省略=列清单"},
                    "kind": {"type": "string", "default": "",
                             "description": "列清单时按 linear/network 过滤"}},
        required=["count"], execute=_drafts)

    #: 窗口内最多评多少篇。**与 limit 无关**：候选面由时间窗决定，不由"要几条"决定。
    #: 旧写法用 `limit*4` 取最新的一小撮 ⇒ `days=6, limit=10` 只看 40 篇、
    #: 全是最后一天的，窗口里更早的好论文根本没进候选（静默截断，实测踩到）。
    _SCORE_POOL_CAP = 2000

    def _score(arxiv_ids: str = "", days: int = 7, limit: int = 50,
               windows: str = "", offset: int = 0) -> dict:
        freshness = scoring.profile_freshness(repo, settings.signal_weights)
        if arxiv_ids.strip():
            ids = [part.strip() for part in arxiv_ids.replace("，", ",").split(",")
                   if part.strip()]
            papers = list(repo.papers_by_ids(ids).values())
        elif (windows or "").strip():
            lo, hi = _window_bounds(windows)
            papers = repo.between(lo, hi, limit=_SCORE_POOL_CAP)
        else:
            papers = repo.recent(days=max(1, int(days)), limit=_SCORE_POOL_CAP)
        ranked = scoring.rank(repo, papers, settings.half_life_days)
        start = max(0, int(offset))
        page = ranked[start:start + int(limit)]
        return {"count": len(page), "pool": len(papers), "offset": start,
                "profile_stale": freshness["stale"],
                "new_signals": freshness["new_signals"],
                "results": [{"arxiv_id": item["paper"]["arxiv_id"],
                             "title": item["paper"]["title"],
                             "published": (item["paper"].get("published_at") or "")[:10],
                             "score": item["score"], "why": item["why"]} for item in page]}

    read_tool(
        name="score_papers",
        description="按画像给一个时间窗内的**全部**论文打分并排序（0~1 + 为什么）；"
                    "候选面由 windows/days 决定，不由 limit 决定。分页用 offset。",
        parameters={"arxiv_ids": {"type": "string", "description": "逗号分隔（给了就只评这些）",
                                   "default": ""},
                    "days": {"type": "integer", "description": "回溯天数（windows 省略时生效）",
                             "default": 7},
                    "windows": {"type": "string",
                                "description": "日期段 from~to，如 2026-01-01~2026-01-31",
                                "default": ""},
                    "limit": {"type": "integer", "description": "本页多少条（默认 50，上限 20）",
                              "default": 50},
                    "offset": {"type": "integer", "description": "从第几条开始（续读用）",
                               "default": 0}},
        required=["count", "results"], execute=_score)

    def _sample(n: int = 10, days: int = 365, mode: str = "random",
                exclude_recent_drafts: bool = True) -> dict:
        papers = repo.recent(days=max(1, int(days)), limit=5000)
        if not papers:
            raise MechaError(f"近 {days} 天库里没有论文", kind="empty_library",
                             hint="先 fetch_papers，或把 days 放大")
        if exclude_recent_drafts:
            seen = repo.recent_draft_ids(days=settings.recent_draft_days)
            papers = [p for p in papers if p["arxiv_id"] not in seen]
        freshness = scoring.profile_freshness(repo, settings.signal_weights)
        snapshot = scoring.profile_snapshot(repo, settings.half_life_days)
        top = set(sorted(((k, v["w"]) for k, v in snapshot["category"].items() if v["w"] > 0),
                         key=lambda kv: -kv[1])[:max(3, settings.default_regions_n)])
        if mode == "recent":
            picked = papers[:int(n)]
        elif mode == "focused":
            pool = [p for p in papers if p["primary_category"] in top]
            picked = random.sample(pool, min(int(n), len(pool)))
        elif mode == "far":
            pool = [p for p in papers if p["primary_category"] not in top]
            picked = random.sample(pool, min(int(n), len(pool)))
        else:
            picked = random.sample(papers, min(int(n), len(papers)))
        return {"mode": mode, "count": len(picked), "pool": len(papers),
                "profile_stale": freshness["stale"],
                "new_signals": freshness["new_signals"],
                "papers": [_brief(p) for p in picked]}

    read_tool(
        name="sample",
        description="抽样（不是排序）：random / recent / focused（画像分类内）/ far（画像分类外）。",
        parameters={"n": {"type": "integer", "default": 10},
                    "days": {"type": "integer", "default": 365},
                    "mode": {"type": "string", "default": "random"},
                    "exclude_recent_drafts": {"type": "boolean", "default": True}},
        required=["count", "papers"], execute=_sample)

    read_tool(
        name="scanned_days", description="已经扫过的自然日清单（扫描账）。",
        parameters={}, required=["days", "count"],
        execute=lambda: {"days": sorted(repo.scanned_days()),
                         "count": len(repo.scanned_days())})

    def _citation_graph(arxiv_id: str, direction: str = "out",
                        related: bool = False, limit: int = 10) -> dict:
        aid = (arxiv_id or "").strip()
        if related:
            items = repo.related(aid, limit=int(limit))
            kind = "related"
        else:
            direction = (direction or "out").strip().lower()
            if direction in ("out", "references", "cites"):
                items = repo.edges_from(aid)
                kind = "references"
            elif direction in ("in", "citations", "cited_by"):
                items = repo.edges_to(aid)
                kind = "citations"
            else:
                raise MechaError(f"direction 只能是 out / in，收到 {direction!r}",
                                 kind="bad_params",
                                 hint="out=它引了谁；in=谁引了它；related=true 看共引")
        return {"arxiv_id": aid, "kind": kind, "count": len(items), "items": items}

    read_tool(
        name="citation_graph",
        description="引文脉络：direction=out 看它引了谁，in 看谁引了它，related=true 看共引相似。",
        parameters={"arxiv_id": {"type": "string"},
                    "direction": {"type": "string", "default": "out",
                                  "description": "out=参考文献 / in=被引用"},
                    "related": {"type": "boolean", "default": False,
                                "description": "true=共引相似，忽略 direction"},
                    "limit": {"type": "integer", "default": 10,
                              "description": "related 时最多几条"}},
        required=["items", "count"], inputs=["arxiv_id"], execute=_citation_graph)

    read_tool(
        name="upstream_clusters",
        description="关键上游簇：库里多篇反复引的同一文献——领域思想源头。",
        parameters={"min_count": {"type": "integer", "default": 2},
                    "limit": {"type": "integer", "default": 20}},
        required=["clusters", "count"],
        execute=lambda min_count=2, limit=20: {
            "count": len(repo.upstream_clusters(min_count=int(min_count), limit=int(limit))),
            "clusters": repo.upstream_clusters(min_count=int(min_count), limit=int(limit))})

    read_tool(
        name="read_activity", description="读事件流（仪表盘同源，可按 op 前缀与操作者过滤）。",
        parameters={"limit": {"type": "integer", "default": 50},
                    "op": {"type": "string", "default": ""},
                    "actor": {"type": "string", "default": ""}},
        required=["events", "count"],
        execute=lambda limit=50, op="", actor="": {
            "count": len(repo.events(limit=int(limit), op_prefix=op, actor=actor)),
            "events": repo.events(limit=int(limit), op_prefix=op, actor=actor)})

    read_tool(
        name="read_config", description="读当前生效的标量配置、可写键与信号权重。",
        parameters={}, required=["config", "writable"],
        execute=lambda: {"config": {key: getattr(settings, key)
                                    for key in config_mod.CONFIG_KEYS},
                         "writable": {key: {"type": spec.kind, "lo": spec.lo, "hi": spec.hi}
                                      for key, spec in config_mod.CONFIG_SCHEMA.items()},
                         "signal_weights": dict(settings.signal_weights)})

    read_tool(
        name="read_status", description="库规模、卡数、收藏数、草稿数、事件数、扫过天数、引文边。",
        parameters={}, required=["papers", "cards", "drafts"],
        execute=lambda: _status(repo))

    # ------------------------------------------------------------------ 写权自省
    # 只读：被拒之后能自查"此刻谁能写"，不必猜或重试。
    # 与控制端点各自注册一份（控制面给人，这里给 AI），不冲突、也不扩权。
    register_authority_read(
        registry, software.authority,
        how_to_open="在 Web 工作台 /settings 的「写权」卡切换；AI 拿不到那个地址。")

    # ------------------------------------------------------------------ 写（投影）
    if policy is not None:
        software.commands.bind_scope_policy(policy)
    for spec in software.commands.specs():
        tool = project(spec, execute=_bridge(software, spec.name), policy=policy, side=side)
        if tool is not None:
            registry.register(tool)
    return registry


def _bridge(software, name: str):
    """命令 → 工具的执行桥：回执解包成 `value`，失败重新抛成 MechaError。

    刻意**不让工具层再判一次写权**：门在命令面，这里只转发。
    """
    def execute(**kwargs):
        from mecha.surface import ExecutionContext

        result = software.commands.invoke(
            name, kwargs, context=ExecutionContext(), gate=software.gate,
            channel=software.channels["ai"], approval=software.approval,
            input_ref=input_basis(name, kwargs))
        if result.get("is_error"):
            error = result.get("error") or {}
            info = error.get("info") or {}
            raise MechaError(str(error.get("message") or f"命令 {name} 失败"),
                             kind=str(info.get("kind") or "command_failed"),
                             hint=str(info.get("hint") or ""),
                             suggest=str(info.get("suggest") or ""))
        return cap(dict(result.get("value") or {}), where=f"{name} 的结果")

    execute.__name__ = name
    return execute


def _brief(paper: dict) -> dict:
    return {"arxiv_id": paper.get("arxiv_id", ""), "title": paper.get("title", ""),
            "published": (paper.get("published_at") or "")[:10],
            "primary_category": paper.get("primary_category", ""),
            "authors": (paper.get("authors") or [])[:4]}


def _status(repo) -> dict:
    return {"papers": repo.count_papers(),
            "cards": repo.conn.execute("SELECT COUNT(*) c FROM cards").fetchone()["c"],
            "starred": len(repo.starred_ids()),
            "drafts": repo.conn.execute("SELECT COUNT(*) c FROM drafts").fetchone()["c"],
            "events": repo.conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"],
            "scanned_days": len(repo.scanned_days()),
            "edges": repo.edge_counts()}
