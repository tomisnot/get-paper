"""把 AI 写的草稿渲染成页面。

五个页面：
- `/`         线性页（默认草稿）
- `/network`  网络页（默认草稿）
- `/profile`  画像池（只读 + 锚点增删）
- `/dashboard` 仪表盘（只读）
- `/settings` 设置（草稿管理 + 系统参数）

叶子页：`/papers/{arxiv_id}`。
**所有写操作都经命令面**（`stack.invoke_human`）——面板不直写数据库，
否则就成了绕过门与审计的第二条业务路径。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import json
import re
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .. import canvas, drafts as draft_lib, files as files_lib, graphviz, scoring
from ..mecha_adapter import config as config_mod
from ..mecha_adapter.stack import Stack

HERE = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(HERE / "templates"))
LANE_LABEL = {"category": "分类", "term": "词面", "author": "作者"}


def _size(value) -> str:
    size = int(value or 0)
    if size >= 1024 * 1024:
        return f"{size / 1048576:.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


TEMPLATES.env.filters["size"] = _size


def _fmt(ts: str) -> str:
    return (ts or "")[:16]


_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE = re.compile(r"`([^`]+)`")


_SUB = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")
_SUP = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")
_TEX_MATH = re.compile(r"\$([^$]{1,80})\$")
_TEX_SCRIPT = re.compile(r"[_^]\{?([0-9+\-])\}?")
_TEX_CMD = re.compile(r"\\([a-zA-Z]+)")
#: 标题里真正会出现的几个符号（其余命令一律丢掉——标题不是正文，渲染不了也别露源码）
_TEX_SYMBOLS = {"rightarrow": "→", "to": "→", "times": "×", "pm": "±", "approx": "≈",
                "sim": "∼", "lesssim": "≲", "gtrsim": "≳", "cdot": "·", "langle": "⟨",
                "rangle": "⟩", "pi": "π", "nu": "ν", "Delta": "Δ", "mu": "μ"}


def _tex(text) -> Markup:
    """论文标题里的行内 TeX：**只做最省的一层**——去掉 `$`，把数字下标/上标换成 Unicode。

    arXiv 标题里 `Twisted MoTe$_2$` 这类写法很常见，原样印出来就是标题里挂着美元符号和
    下划线（实测日报页头条就是这样）。真正的公式渲染要 KaTeX，那是另一个量级的依赖；
    这里只解决"看起来像坏掉了"。
    """
    def one(match: re.Match) -> str:
        body = _TEX_SCRIPT.sub(
            lambda m: (m.group(1).translate(_SUB) if m.group(0)[0] == "_"
                       else m.group(1).translate(_SUP)), match.group(1))
        body = _TEX_CMD.sub(lambda m: _TEX_SYMBOLS.get(m.group(1), ""), body)
        body = re.sub(r"[{}]", "", body)                  # 兜底：别把花括号漏到标题上
        return re.sub(r"\\[,;! ]", " ", body).replace("\\", " ")
    text = _TEX_MATH.sub(one, str(text or ""))
    return Markup(escape(text.replace("$", "")))


def _md(text) -> Markup:
    """卡片与条目里的**行内标记**：只认加粗与行内码，先转义再替换。

    为什么非有这个不可：AI 写卡片天然会写 ``**关键结论**``，那些字段存的是纯文本，
    直接印出来就是满屏星号（实测日报页一片 ``**间距对输入耦合失准不敏感**``）。
    不引 markdown 渲染器——整段排版另有去处，这里只解决"看起来像坏掉了"。
    """
    html = str(escape(str(text or "")))      # 先变回普通 str：Markup 上的 re.sub 会把替换串再转义一次
    html = _BOLD.sub(r"<strong>\1</strong>", html)
    html = _CODE.sub(r"<code>\1</code>", html)
    return Markup(html)


def _asset_version() -> str:
    """静态资源的缓存戳：按 app.css 的 mtime 现算。

    以前这里是写死的字符串，于是"改了 CSS 但页面还是旧的"成了反复踩的坑
    （新加的样式整个不生效，看起来像功能没做）。版本必须跟着文件变。
    """
    path = HERE / "static" / "app.css"
    try:
        return str(path.stat().st_mtime_ns)[-8:]
    except OSError:
        return "0"


def _previews(repo, ids: list[str]) -> dict[str, dict]:
    """网络页悬停浮窗的数据：标题 + 卡里那几段 AI 写的描述。

    **只放卡的五段**（别再塞关键词、日期、分类——浮窗是"这篇在讲什么"，
    不是书目条目）。没有卡的论文也给一条，让人知道"这篇还没卡"。
    """
    if not ids:
        return {}
    papers = repo.papers_by_ids(ids)
    cards = repo.cards_of(ids)
    out: dict[str, dict] = {}
    for arxiv_id in dict.fromkeys(ids):
        paper = papers.get(arxiv_id) or {}
        card = cards.get(arxiv_id) or {}
        out[arxiv_id] = {
            "title": (paper.get("title") or arxiv_id).strip(),
            "tldr": (card.get("tldr") or "").strip(),
            "problem": (card.get("problem") or "").strip(),
            "method": (card.get("method") or "").strip(),
            "results": (card.get("results") or "").strip(),
            "novelty": (card.get("novelty") or "").strip(),
            "has_card": bool(card),
        }
    return out


def _short(value, limit: int = 160) -> str:
    """把事件里的 before/after 压成一行：表格里要看得出"改了什么"，又不吃掉版面。"""
    if value is None:
        return ""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def create_app(stack: Stack) -> FastAPI:
    app = FastAPI(title="PaperPilot")
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    TEMPLATES.env.filters["fmt"] = _fmt
    TEMPLATES.env.filters["md"] = _md
    TEMPLATES.env.filters["tex"] = _tex
    TEMPLATES.env.filters["short"] = _short
    TEMPLATES.env.globals["asset_v"] = _asset_version

    repo, settings = stack.repo, stack.settings

    def render(request: Request, name: str, **context: Any) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request, name, {"request": request, "nav": _nav(request), **context})

    def page_draft(kind: str, wanted: int | None = None) -> dict | None:
        """这一页显示哪一份：显式 `?draft=` > 设置里的默认 > 最近一份同类型的。

        草稿按 `kind` 分家（线性 / 网络各看各的），所以显式指定也必须同 kind，
        否则落回默认——跨页指定是输入错误，不是"打开一个不存在的草稿"。
        """
        if wanted:
            chosen = repo.draft(int(wanted))
            if chosen is not None and chosen["kind"] == kind:
                return chosen
        ident = repo.setting(f"page.{kind}.default", "")
        draft = repo.draft(ident) if ident else None
        if draft is None or draft["kind"] != kind:
            candidates = repo.drafts(kind=kind)
            draft = candidates[0] if candidates else None
        return draft

    def sidebar(kind: str, current: dict | None) -> dict:
        """侧边栏：本页所有存档草稿的标题，点一条就打开那一条。"""
        default_id = repo.setting(f"page.{kind}.default", "")
        items = []
        for draft in repo.drafts(kind=kind):
            described = draft_lib.describe(draft)
            items.append({"id": described["id"], "title": described["title"],
                          "count": described["count"],
                          "updated_at": described["updated_at"],
                          "is_default": str(described["id"]) == default_id})
        return {"drafts": items, "current": current["id"] if current else None,
                "base": "/" if kind == "linear" else "/network",
                "kind_label": "线性" if kind == "linear" else "网络"}

    def _target_link(target: str) -> tuple[str, str]:
        """事件目标 → (站内链接, 显示名)：论文用编号，草稿用标题；认不出就只回原文。"""
        if not target:
            return "", ""
        if repo.paper(target):
            return f"/papers/{target}", target
        draft = repo.draft(target)
        if draft:
            base_path = "/network" if draft["kind"] == "network" else "/"
            return f"{base_path}?draft={draft['id']}", draft["title"]
        return "", target

    def _target_href(target: str) -> str:
        return _target_link(target)[0]

    def recent_operations(limit: int = 30) -> dict:
        """最近操作：框架负责"有哪些操作"，项目账本负责"这句话怎么说"。

        取 operation_id 列表用 `monitor.list_operations`；每行的动作/对象/成败用
        一次 SQL 从 events 归并（`repo.operation_labels`），避免逐条查询。
        """
        try:
            page = stack.software.monitor.list_operations(
                limit=max(1, min(200, int(limit))))
        except Exception as exc:                      # noqa: BLE001 —— 读面故障要照实显示
            return {"operations": [], "coverage": {}, "next_before_seq": None,
                    "has_more": False, "error": str(exc)}
        labels = repo.operation_labels(
            [row.get("operation_id", "") for row in page["operations"]])
        operations = []
        for row in page["operations"]:
            label = labels.get(row["operation_id"], {})
            href, target_label = _target_link(
                label.get("target_label") or row.get("target", ""))
            operations.append({**row,
                               "action": label.get("action") or row.get("event", ""),
                               "target_label": target_label,
                               "href": href,
                               "ok": label.get("ok")})
        return {**page, "operations": operations}

    def card_of(kind: str, draft: dict | None) -> list[dict]:
        if draft is None or kind != "linear":
            return []
        entries = (draft["payload"] or {}).get("entries") or []
        ids = [entry["arxiv_id"] for entry in entries]
        papers = repo.papers_by_ids(ids)
        cards = repo.cards_of(ids)
        stars = repo.star_map(ids)
        out = []
        for entry in entries:
            aid = entry["arxiv_id"]
            paper = papers.get(aid) or {"arxiv_id": aid, "title": aid}
            out.append({"paper": paper, "card": cards.get(aid),
                        "starred": bool(stars.get(aid)), "why": entry.get("why", ""),
                        "group": entry.get("group", "")})
        return out

    # ---------------------------------------------------------------- 线性页
    @app.get("/", response_class=HTMLResponse)
    def linear(request: Request, draft: int | None = None):
        current = page_draft("linear", draft)
        return render(request, "linear.html", draft=current,
                      cards=card_of("linear", current),
                      sidebar=sidebar("linear", current),
                      msg=request.query_params.get("msg", ""))

    # ---------------------------------------------------------------- 网络页
    @app.get("/network", response_class=HTMLResponse)
    def network(request: Request, draft: int | None = None):
        current = page_draft("network", draft)
        graph = _layout(current, repo) if current else {"nodes": [], "edges": [],
                                                          "previews": {}, "width": 0,
                                                  "height": 0}
        return render(request, "network.html", draft=current, graph=graph,
                      sidebar=sidebar("network", current),
                      msg=request.query_params.get("msg", ""))

    # ---------------------------------------------------------------- 画像池
    @app.get("/profile", response_class=HTMLResponse)
    def profile(request: Request, top: int = 12):
        view = scoring.profile_view(repo, settings, top=int(top))
        return render(request, "profile.html", view=view, lane_label=LANE_LABEL,
                      settings=settings, mode=stack.mode,
                      msg=request.query_params.get("msg", ""))

    # ---------------------------------------------------------------- 仪表盘
    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request, op: str = "", actor: str = "", limit: int = 80,
                  recent: int = 30):
        events = repo.events(limit=int(limit), op_prefix=op, actor=actor)
        operations = recent_operations(recent)
        counts = {
            "papers": repo.count_papers(),
            "cards": repo.conn.execute("SELECT COUNT(*) c FROM cards").fetchone()["c"],
            "starred": len(repo.starred_ids()),
            "drafts": len(repo.drafts()),
            "events": repo.conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"],
            "scanned": len(repo.scanned_days()),
            "edges": repo.edge_counts()["edges"],
        }
        signals = repo.conn.execute(
            "SELECT op, COUNT(*) c FROM events WHERE op LIKE 'signal:%' GROUP BY op"
            " ORDER BY c DESC").fetchall()
        return render(request, "dashboard.html", events=events, counts=counts,
                      signals=[{"op": r["op"], "count": r["c"]} for r in signals],
                      operations=operations["operations"],
                      operations_error=operations.get("error", ""),
                      operations_coverage=operations.get("coverage") or {},
                      has_more=operations.get("has_more"),
                      op=op, actor=actor, mode=stack.mode)

    # ---------------------------------------------------------------- 操作（叶子页）
    @app.get("/operations/{operation_id}", response_class=HTMLResponse)
    def operation_detail(request: Request, operation_id: str):
        """一笔操作的全部已提交事实：谁、何时、改了什么、产出哪个对象。"""
        try:
            facts = stack.software.monitor.query_operation(operation_id)
        except Exception as exc:                      # noqa: BLE001
            facts = {"history": {"events": [], "coverage": {}},
                     "result_refs": [], "runs": [],
                     "faults": [{"source": "monitor", "error": str(exc)}]}
        events = [{"seq": event["seq"], "ts": event["ts"], "op": event["op"],
                   "actor": event["actor"], "role": event.get("role", ""),
                   "target": event["target"], "detail": _short(event.get("after")),
                   "href": _target_href(event["target"])}
                  for event in facts.get("history", {}).get("events", [])]
        return render(request, "operation.html", operation_id=operation_id,
                      operation=facts.get("operation") or {}, events=events,
                      result_refs=facts.get("result_refs") or [],
                      faults=facts.get("faults") or [],
                      coverage=facts.get("history", {}).get("coverage") or {})

    # ---------------------------------------------------------------- 设置
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        drafts = [draft_lib.describe(d) for d in repo.drafts()]
        view = stack.software.monitor.read()
        return render(request, "settings.html", drafts=drafts, settings=settings,
                      config_keys=list(config_mod.CONFIG_KEYS),
                      defaults={"linear": repo.setting("page.linear.default", ""),
                                "network": repo.setting("page.network.default", "")},
                      mode=stack.mode, monitor=view,
                      msg=request.query_params.get("msg", ""))

    # ---------------------------------------------------------------- 叶子页
    @app.get("/papers/{arxiv_id}", response_class=HTMLResponse)
    def paper_detail(request: Request, arxiv_id: str):
        view = repo.paper_view(arxiv_id)
        if view is None:
            return render(request, "missing.html", arxiv_id=arxiv_id)
        repo.record(op="signal:view", target=view["arxiv_id"], actor="human",
                    after={"weight": settings.signal_weights["view"]})
        return render(request, "paper.html", paper=view,
                      notes=repo.notes(view["arxiv_id"]),
                      msg=request.query_params.get("msg", ""))

    # ---------------------------------------------------------------- 写（经命令面）
    def run(request: Request, name: str, args: dict, *, back: str = "/") -> str:
        """调一条命令；失败把可教学错误带回页面。"""
        result = stack.invoke_human(name, **args)
        if result.get("is_error"):
            info = (result.get("error") or {}).get("info") or {}
            hint = info.get("hint") or ""
            if info.get("kind") == "revision_conflict":
                conflict = (result.get("value") or {}).get("conflict") or {}
                return (f"{name} 被拒绝：对象已被改动（当前修订 "
                        f"{conflict.get('actual_revision', '?')}），刷新页面后再决定")
            return f"{name} 被拒绝：{info.get('kind', '')} {hint}".strip()
        return ""

    def redirect(target: str, msg: str = "") -> RedirectResponse:
        from urllib.parse import quote
        url = f"{target}?msg={quote(msg)}" if msg else target
        return RedirectResponse(url, status_code=303)

    # ---------------------------------------------------------------- 出站跳转
    @app.get("/papers/{arxiv_id}/go")
    def go_arxiv(arxiv_id: str):
        """去 arXiv abs 页：**先记 outbound 信号再 302**。

        为什么要绕一站：直接给 `arxiv.org` 超链接，点击就离开了系统，
        而 `outbound`（0.5）和 `download`（1.0）是权重最重的两个正向信号——
        绕过系统就等于永远采不到。
        """
        paper = repo.paper(arxiv_id) or {}
        target = paper.get("abs_url") or f"https://arxiv.org/abs/{arxiv_id}"
        repo.record(op="signal:outbound", target=arxiv_id, actor="human",
                    after={"weight": settings.signal_weights["outbound"]})
        return RedirectResponse(target, status_code=303)

    @app.get("/papers/{arxiv_id}/pdf")
    def download_pdf(arxiv_id: str):
        """直下 PDF：**先记 download 信号再 302**（文件不落地，不本地缓存）。"""
        paper = repo.paper(arxiv_id) or {}
        target = paper.get("pdf_url") or f"https://arxiv.org/pdf/{arxiv_id}"
        repo.record(op="signal:download", target=arxiv_id, actor="human",
                    after={"weight": settings.signal_weights["download"]})
        return RedirectResponse(target, status_code=303)

    @app.post("/papers/{arxiv_id}/fulltext")
    def fetch_fulltext_page(arxiv_id: str):
        """人明确要全文时才抓；普通浏览不会走到这里。"""
        msg = run(request=None, name="fetch_fulltext",
                  args={"arxiv_id": arxiv_id, "kinds": "pdf,html,txt"})
        return redirect(f"/papers/{arxiv_id}", msg)

    @app.post("/papers/{arxiv_id}/files")
    async def upload_paper_file(arxiv_id: str, file: UploadFile = File(...)):
        inbox = Path(settings.data_dir) / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        name = f"{uuid.uuid4().hex[:10]}-{Path(file.filename or 'upload.bin').name}"
        target = inbox / name
        target.write_bytes(await file.read())
        try:
            msg = run(request=None, name="paper_file",
                      args={"action": "attach", "arxiv_id": arxiv_id, "filename": name})
        finally:
            target.unlink(missing_ok=True)
        return redirect(f"/papers/{arxiv_id}", msg)

    @app.post("/papers/{arxiv_id}/terms")
    def update_terms(arxiv_id: str, add: str = Form(""), remove: str = Form("")):
        msg = run(request=None, name="tag_paper",
                  args={"arxiv_id": arxiv_id, "terms": add.strip(),
                        "remove": remove.strip()})
        return redirect(f"/papers/{arxiv_id}", msg)

    @app.get("/papers/{arxiv_id}/file/{kind}")
    def serve_paper_file(arxiv_id: str, kind: str, seq: int = 0, download: int = 0):
        row = repo.file(arxiv_id, kind, seq)
        if row is None:
            raise HTTPException(status_code=404, detail="没有这种全文")
        path = files_lib.FileStore(Path(settings.data_dir) / "files").path(row["sha256"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="文件不在库里")
        # 存档 HTML 可能带脚本：一律当纯文本看，不在同源执行。
        media = ("text/plain; charset=utf-8" if kind == "html"
                 else row["mime"] or files_lib.MIME.get(kind, "application/octet-stream"))
        suffix = {"pdf": ".pdf", "html": ".html", "txt": ".txt", "image": ".png"}.get(kind, "")
        filename = (f"{arxiv_id}-fig{seq}{suffix}" if kind == "image"
                    else f"{arxiv_id}{suffix}")
        return FileResponse(path, media_type=media, filename=filename,
                            content_disposition_type="attachment" if download else "inline")

    @app.get("/papers/{arxiv_id}/text", response_class=HTMLResponse)
    def paper_text(request: Request, arxiv_id: str, offset: int = 0, limit: int = 20000):
        view = repo.paper_view(arxiv_id)
        if view is None:
            return render(request, "missing.html", arxiv_id=arxiv_id)
        row = repo.file(arxiv_id, "txt")
        if row is None:
            return redirect(f"/papers/{arxiv_id}", "这篇还没有 TXT 全文")
        raw = files_lib.FileStore(Path(settings.data_dir) / "files").read(row["sha256"])
        limit = max(1000, min(int(limit), 100000))
        window = files_lib.text_window(raw.decode("utf-8", "replace"), offset, limit)
        return render(request, "text.html", paper=view, file=row, limit=limit, **window)

    @app.post("/papers/{arxiv_id}/star")
    def toggle_star(arxiv_id: str, next_url: str = Form("")):
        current = repo.paper_view(arxiv_id) or {}
        starred = bool((current.get("reading") or {}).get("starred"))
        msg = run(request=None, name="set_paper_state",
                  args={"arxiv_id": arxiv_id, "starred": not starred})
        return redirect(next_url or f"/papers/{arxiv_id}", msg)

    @app.post("/papers/{arxiv_id}/skip")
    def skip(arxiv_id: str, next_url: str = Form("")):
        msg = run(request=None, name="set_paper_state",
                  args={"arxiv_id": arxiv_id, "skipped": True})
        return redirect(next_url or f"/papers/{arxiv_id}", msg)

    @app.post("/drafts/{draft_id}/delete")
    def delete_draft(draft_id: int, expected_revision: int | None = Form(None)):
        msg = run(request=None, name="draft_admin",
                  args={"action": "delete", "draft_id": draft_id,
                        "expected_revision": expected_revision})
        return redirect("/settings", msg)

    @app.post("/drafts/{draft_id}/rename")
    def rename_draft(draft_id: int, title: str = Form(...),
                     expected_revision: int | None = Form(None)):
        msg = run(request=None, name="draft_admin",
                  args={"action": "rename", "draft_id": draft_id,
                        "title": title.strip(), "expected_revision": expected_revision})
        return redirect("/settings", msg)

    @app.post("/settings/default")
    def set_default(kind: str = Form(...), draft_id: str = Form("")):
        value = int(draft_id) if draft_id.strip().isdigit() else 0
        msg = run(request=None, name="draft_admin",
                  args={"action": "default", "kind": kind, "draft_id": value})
        return redirect("/settings", msg)

    @app.post("/settings/config")
    def set_config_form(half_life_days: float = Form(30.0),
                        default_regions_n: int = Form(5),
                        max_pages_per_day: int = Form(4),
                        max_requests: int = Form(120),
                        recent_draft_days: float = Form(7.0)):
        messages = []
        for key, value in (("half_life_days", half_life_days),
                           ("default_regions_n", default_regions_n),
                           ("max_pages_per_day", max_pages_per_day),
                           ("max_requests", max_requests),
                           ("recent_draft_days", recent_draft_days)):
            msg = run(request=None, name="set_config", args={"key": key, "value": value})
            if msg:
                messages.append(msg)
        return redirect("/settings", "；".join(messages))

    @app.post("/profile/anchor")
    def add_anchor_form(dimension: str = Form(...), key: str = Form(...),
                        weight: float = Form(1.0)):
        msg = run(request=None, name="set_anchor",
                  args={"dimension": dimension, "key": key.strip(), "weight": float(weight)})
        return redirect("/profile", msg)

    @app.post("/profile/anchor/delete")
    def remove_anchor_form(dimension: str = Form(...), key: str = Form(...)):
        msg = run(request=None, name="set_anchor",
                  args={"dimension": dimension, "key": key})
        return redirect("/profile", msg)

    return app


def _nav(request: Request) -> list[dict]:
    pages = [("/", "线性"), ("/network", "网络"), ("/profile", "画像池"),
             ("/dashboard", "仪表盘"), ("/settings", "设置")]
    path = request.url.path
    return [{"href": href, "label": label, "active": path == href} for href, label in pages]


def _layout(draft: dict, repo) -> dict:
    """草稿 → 画布几何：**谁画在哪交给 dot**，页面只管样式与跳转。

    以前这里手排网格（层=列、组内按 id 排），于是"想到的关系"被压成一排排点，
    文字节点更是无处可放。现在元素表丢给 Graphviz 算坐标（``-Tplain`` 回几何），
    元素类型不受限：论文、文字框、便签、分组框都行；论文节点才带进详情页的链接。
    """
    payload = draft.get("payload") or {}
    nodes, edges = canvas.normalize(payload)
    spec = payload.get("layout") or {}
    geo = graphviz.layout(canvas.to_dot(
        nodes, edges, rankdir="LR" if spec.get("rankdir") == "LR" else "TB"))
    if not geo["ok"]:
        return {"nodes": [], "edges": [], "frames": [], "width": 0, "height": 0,
                "error": geo["error"]}
    by_id = {n.id: n for n in nodes}
    out_nodes = []
    for nid, box in geo["nodes"].items():
        node = by_id.get(nid)
        if node is None:                      # dot 生出来的点不是元素（不该发生）
            continue
        out_nodes.append({
            "id": nid, "label": node.label, "kind": node.kind,
            "arxiv_id": node.arxiv, "link": node.link, "shape": node.shape_name,
            "lines": canvas.wrap_label(node.label),
            "x": box["x"], "y": box["y"], "w": box["w"], "h": box["h"],
            "fill": canvas.fill_of(node), "color": node.color,
        })
    out_edges = [{"src": e["src"], "dst": e["dst"], "label": e["label"], "d": e["d"],
                  "lx": e["lx"], "ly": e["ly"]}
                 for e in geo["edges"] if e.get("d")]
    # 框：`-Tplain` **不给** cluster 的几何，所以自己算成员的外包框（比解析 SVG 便宜）。
    # 框画在元素之前（垫底），标题压在左上角。
    frames = []
    for group in (n for n in nodes if n.is_group):
        members = [box for nid, box in geo["nodes"].items()
                   if by_id.get(nid) is not None and by_id[nid].parent == group.id]
        if not members:
            continue
        x0 = min(b["x"] - b["w"] / 2 for b in members) - 14
        x1 = max(b["x"] + b["w"] / 2 for b in members) + 14
        y0 = min(b["y"] - b["h"] / 2 for b in members) - 26
        y1 = max(b["y"] + b["h"] / 2 for b in members) + 12
        frames.append({"id": group.id, "label": group.label,
                       "x0": round(x0), "y0": round(y0), "x1": round(x1), "y1": round(y1),
                       "fill": canvas.fill_of(group), "color": group.color})
    # 悬停预览：只给"能点的论文节点"，且只取够填一张小卡的量（别把正文塞进页面）。
    ids = [n["arxiv_id"] for n in out_nodes if n["arxiv_id"]]
    return {"nodes": out_nodes, "edges": out_edges, "frames": frames,
            "previews": _previews(repo, ids),
            "width": round(geo["width"]), "height": round(geo["height"]), "error": ""}
