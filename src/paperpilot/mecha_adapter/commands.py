"""有副作用的动作：每条一个 `CommandSpec`，经 CommandRegistry 统一执行。

为什么写在这里而不是工具里：命令是**受治理的动作**（写权、作用域、参数校验、
operation_id、审计），工具只是它的投影。写权检查发生在任何副作用之前，
所以域写（SQLite）根本不会在无权时发生。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from mecha.commands import CommandResult, define_command
from mecha.errors import MechaError
from mecha.operations import current_operation

from .. import drafts as draft_lib
from .. import files as files_lib
from .. import scoring
from ..arxiv_client import ArxivClient, ArxivError
from ..context import Context
from ..ids import base_id
from ..repo import RevisionConflict
from . import config as config_mod
from .args import command_handler as _handler_adapter
from .params import describe


def _actor() -> str:
    """这次调用的操作者（来自框架的操作范围，不靠参数、不靠猜）。"""
    op = current_operation()
    return op.actor if op is not None and op.actor else "ai"


def _ok(**values) -> CommandResult:
    return CommandResult(ok=True, values=values)


def _out(props: dict, required: list[str]) -> dict:
    """回执 schema：只声明形状，不做参数描述兜底。"""
    return {"type": "object", "properties": props, "required": list(required)}


def _schema(props: dict, required: list[str], *, owner: str = "") -> dict:
    """入参 schema：参数描述兜底（手写优先，没写从常用表补，补不出来构建期就炸）。"""
    return {"type": "object", "properties": describe(props, owner=owner),
            "required": list(required)}


_ID = {"type": "string", "description": "arXiv 编号，如 2610.25020"}
_DAYS = {"type": "integer", "description": "回溯天数"}
_WINDOWS = {"type": "string", "description": "日期段，如 2026-03-01~2026-03-07"}


def _network_errors(fn):
    """把"外部服务连不上"翻译成可教学错误。

    否则 `ArxivError` 会穿透到工具层被归一成 `internal_error`——模型看到"内部错误"
    只会重试，而真正该说的是"arXiv 连不上，稍后再试或先用库里的数据"。
    """

    def wrapper(**kwargs):
        try:
            return fn(**kwargs)
        except ArxivError as exc:
            raise MechaError(f"arXiv 连不上：{exc}", kind="arxiv_unavailable",
                             hint="网络或限速问题：过一会儿重试；"
                                  "也可以先用库里已经抓到的论文出稿") from exc

    wrapper.__name__ = getattr(fn, "__name__", "command")
    return wrapper


#: 会带"读基"（草稿修订依据）的写命令。
DRAFT_WRITE_COMMANDS = ("write_linear", "write_network", "draft_admin")

#: 先做网络请求、再单独提交一个数据库批次的命令。
#: 它们不套命令级事务：网络等待不能占着数据库事务（框架的同一纪律）。
NETWORK_COMMANDS = ("fetch_paper", "fetch_papers", "fetch_query", "fetch_fulltext",
                    "fetch_figures", "sync_citations")


def input_basis(name: str, args: dict) -> dict | None:
    """草稿类写命令的 InputRef：调用方带了 `expected_revision` 才记。

    不建运行记录也会落进 `execution.started` 的事实里，于是"这次写基于哪一版"
    在操作页上看得见。没有依据就不编一个。
    """
    if name not in DRAFT_WRITE_COMMANDS:
        return None
    revision = args.get("expected_revision")
    if revision is None:
        return None
    try:
        revision = int(revision)
    except (TypeError, ValueError):        # 由命令层给出可教学的参数错误，这里不抢答
        return None
    identity = args.get("draft_id") or args.get("title") or ""
    return {"kind": "gp_draft", "id": str(identity), "revision": revision}


def _declare_defaults(spec, handler):
    """把 handler 上**非 None** 的默认值写进参数声明。

    为什么要有这一层：mecha 的"显式 null ⇒ 丢键、让真默认生效"只认**声明里的
    `default`**（包装器会遮死 handler 签名，框架不允许从签名反推）。声明与实际
    默认值本是同一份知识，这里从 handler 就地派生，免得手抄两份、日后漂移。

    ⚠ 默认值是 `None` 的参数**不声明**：`None` 在声明里既不表示"清空"也不表示
    "用默认"，写进去只会改变显式 null 的语义（与 mecha 的三分规则一致）。
    """
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):        # 内建/被彻底包装的 handler：不猜
        return spec
    properties = dict(spec.parameters.get("properties") or {})
    required = {str(name) for name in (spec.parameters.get("required") or ())}
    changed = False
    for name, parameter in signature.parameters.items():
        if name in ("context", "channel") or parameter.default is inspect.Parameter.empty:
            continue
        if name in required:                # 必填项不写默认值：两者同时成立是自相矛盾
            continue
        if parameter.default is None or name not in properties:
            continue
        declaration = properties[name]
        if not isinstance(declaration, dict) or "default" in declaration:
            continue
        properties[name] = {**declaration, "default": parameter.default}
        changed = True
    if not changed:
        return spec
    parameters = dict(spec.parameters)
    parameters["properties"] = properties
    return replace(spec, parameters=parameters)


def build_commands(ctx: Context, software) -> list[str]:
    repo, settings = ctx.repo, ctx.settings
    names: list[str] = []

    def register(spec, handler) -> None:
        spec = _declare_defaults(spec, handler)
        adapted = _network_errors(_handler_adapter(handler))
        if spec.name not in NETWORK_COMMANDS:
            def transactional(**kwargs):
                try:
                    # History.transaction 委托给同一个 sink 的事务（GP 的 sink 就是
                    # repo.conn）⇒ 这里不再另开连接事务：一个事务只有一个主人。
                    with software.history.transaction():
                        return adapted(**kwargs)
                except RevisionConflict as exc:
                    return CommandResult(ok=False, values={
                        "conflict": {"identity": exc.identity, "expected_revision": exc.expected,
                                     "actual_revision": exc.actual}},
                        error=MechaError(str(exc), kind="revision_conflict",
                                         hint="drafts(ident=…) 读取当前修订后再合并修改"))
            registered = transactional
        else:
            registered = adapted
        software.commands.register(spec, registered)
        names.append(spec.name)

    # ------------------------------------------------------------------ 抓取
    def _window(days: int, windows: str) -> tuple[datetime, datetime]:
        text = (windows or "").strip()
        if not text:
            until = datetime.utcnow()
            return until - timedelta(days=max(1, int(days))), until
        lo = hi = None
        for segment in text.replace("，", ",").split(","):
            segment = segment.strip()
            if not segment:
                continue
            if "~" not in segment:
                raise MechaError(f"窗口 {segment!r} 缺 `~`", kind="bad_window",
                                 hint="格式：2026-03-01~2026-03-07（to 含当天整天）")
            left, right = (part.strip() for part in segment.split("~", 1))
            try:
                start = datetime.fromisoformat(left) if left else datetime.utcnow()
                end = datetime.fromisoformat(right) if right else datetime.utcnow()
            except ValueError as exc:
                raise MechaError(f"窗口 {segment!r} 不是合法日期", kind="bad_window",
                                 hint="用 YYYY-MM-DD") from exc
            if end.hour == 0 and end.minute == 0:
                end = end + timedelta(days=1) - timedelta(microseconds=1)
            lo = start if lo is None else min(lo, start)
            hi = end if hi is None else max(hi, end)
        return lo, hi

    def _regions(explicit: str) -> list[str]:
        if explicit.strip():
            return [part.strip() for part in explicit.replace("，", ",").split(",")
                    if part.strip()]
        # 选领域只读当前画像；不在这里重算（重算归显式命令，见 recompute_weights）
        snapshot = scoring.profile_snapshot(repo, settings.half_life_days)
        ranked = sorted(((k, v["w"]) for k, v in snapshot["category"].items() if v["w"] > 0),
                        key=lambda kv: -kv[1])
        return [k for k, _ in ranked[:max(1, settings.default_regions_n)]]

    def fetch_papers(days: int = 3, windows: str = "", regions: str = "") -> CommandResult:
        since, until = _window(days, windows)
        group = _regions(regions)
        if not group:
            raise MechaError("画像里没有正权重分类，也没有显式给 regions",
                             kind="empty_regions",
                             hint="传 regions=quant-ph,physics.atom-ph；或先 record_signal 喂兴趣，"
                                  "再 recompute_weights 刷新画像（读画像不会自动重算）")
        client = ctx.client()
        try:
            papers, stats = client.fetch_regions(
                group, since, until, max_pages_per_day=settings.max_pages_per_day,
                max_requests=settings.max_requests)
        finally:
            client.close()
        found_by = f"region:{','.join(group)}@{since.date().isoformat()}"
        with software.history.transaction():
            result = repo.upsert_papers(papers, found_by=found_by)
            repo.log_scan(actor=_actor(), payload={
            "source": "region", "regions": group, "days": stats["days"],
            "requests": stats["requests"], "hits": len(papers), "new": result["new"],
            "committed_ids": result["new_ids"] + result["updated_ids"],
            "commit_policy": "fetched_batch_atomic"})
        return _ok(new=result["new"], updated=result["updated"], regions=group,
                   range=f"{since.date()}~{until.date()}", stats=stats)

    register(define_command(
        name="fetch_papers", scope=("fetch",), side_effect=True,
        description="按分类 × 日历扫 arXiv 并落库；regions 省略时用画像分类 top-N。",
        parameters=_schema({"days": _DAYS, "windows": _WINDOWS,
                            "regions": {"type": "string",
                                        "description": "分类，逗号分隔；省略=画像 top-N"}},
                           ["days"]),
        output_schema=_out({"new": {"type": "integer"},
                               "updated": {"type": "integer"},
                               "regions": {"type": "array"},
                               "range": {"type": "string"},
                               "stats": {"type": "object"}},
                              ["new", "updated", "regions", "range", "stats"]),
    ), fetch_papers)

    def fetch_query(queries: str, days: int = 30, windows: str = "",
                    limit: int = 200) -> CommandResult:
        phrases = [part.strip().strip('"')
                   for part in (queries or "").replace("，", ",").split(",") if part.strip()]
        if not phrases:
            raise MechaError("queries 不能为空", kind="bad_params",
                             hint="例：queries=neutral atom,optical tweezer")
        since, until = _window(days, windows)
        client = ctx.client()
        try:
            papers, stats = client.fetch_phrases(phrases, since, until, limit=int(limit))
        finally:
            client.close()
        with software.history.transaction():
            result = repo.upsert_papers(
                papers, found_by=f'query:"{phrases[0]}"@{since.date().isoformat()}')
            repo.log_scan(actor=_actor(), payload={
            "source": "query", "queries": phrases, "requests": stats["requests"],
            "hits": len(papers), "new": result["new"],
            "range": f"{since.date()}~{until.date()}",
            "committed_ids": result["new_ids"] + result["updated_ids"],
            "commit_policy": "fetched_batch_atomic"})
        return _ok(new=result["new"], updated=result["updated"], queries=phrases,
                   range=f"{since.date()}~{until.date()}", stats=stats)

    register(define_command(
        name="fetch_query", scope=("fetch",), side_effect=True,
        description="按检索式短语扫 arXiv 并落库（短语之间是 OR）。",
        parameters=_schema({"queries": {"type": "string", "description": "短语，逗号分隔"},
                            "days": _DAYS, "windows": _WINDOWS,
                            "limit": {"type": "integer", "description": "最多落多少篇"}},
                           ["queries"]),
        output_schema=_out({"new": {"type": "integer"}, "updated": {"type": "integer"},
                               "queries": {"type": "array"}, "range": {"type": "string"},
                               "stats": {"type": "object"}},
                              ["new", "updated", "queries", "range", "stats"]),
    ), fetch_query)

    def fetch_paper(arxiv_id: str) -> CommandResult:
        aid = base_id(arxiv_id)
        if not aid:
            raise MechaError("arxiv_id 为空", kind="bad_params", hint="形如 2610.25020")
        client = ctx.client()
        try:
            paper = client.get(aid)
        finally:
            client.close()
        if paper is None:
            raise MechaError(f"arXiv 上找不到 {aid}", kind="not_found",
                             hint="检查编号；带版本号也可以")
        with software.history.transaction():
            result = repo.upsert_papers([paper], found_by=f"id:{aid}")
            repo.record(op="fetch_paper", target=aid, actor=_actor(),
                        after={"version": paper.get("version"), "new": result["new"]})
        return _ok(arxiv_id=aid, new=result["new"], title=paper["title"],
                       hint="下一步 read_paper 看摘要，再 write_card 建卡")

    register(define_command(
        name="fetch_paper", scope=("fetch",), side_effect=True,
        description="按 arXiv 编号把单篇拉进库（幂等）。",
        parameters=_schema({"arxiv_id": _ID}, ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "new": {"type": "integer"},
                               "title": {"type": "string"}},
                              ["arxiv_id", "new", "title"]),
    ), fetch_paper)


    # ------------------------------------------------------------------ 全文（按需）
    def _file_store() -> files_lib.FileStore:
        return files_lib.FileStore(Path(settings.data_dir) / "files")

    def _export_pdf_url(paper: dict, aid: str) -> str:
        """PDF 走 export 主机：本机实测 arxiv.org/pdf 会 TLS 失败，export 路径一致。"""
        url = paper.get("pdf_url") or f"https://arxiv.org/pdf/{aid}"
        return url.replace("https://arxiv.org/pdf/", "https://export.arxiv.org/pdf/", 1)



    def _save_pdf_pages(aid: str, version: str, pdf_body: bytes) -> list[dict]:
        """HTML 没有位图（例如全是 SVG）时，把带 Figure 的 PDF 页渲染成 PNG。"""
        pages = files_lib.pdf_figure_pages(pdf_body)
        if not pages:
            return []
        store = _file_store()
        staged = []
        for index, item in enumerate(pages):
            try:
                png = files_lib.render_pdf_page(pdf_body, item["page"])
            except Exception:
                continue
            staged.append((index, item, store.put(png)))
        if not staged:
            return []
        repo.clear_files(aid, "image")
        saved = []
        for index, item, blob in staged:
            row = repo.put_file(aid, kind="image", seq=index, version=version,
                                sha256=blob["sha256"], size=blob["bytes"],
                                mime="image/png", origin="pdf-page",
                                meta={"caption": item["caption"],
                                      "figure": item["figure"], "page": item["page"],
                                      "alt": f"PDF page {item['page']}"})
            if row:
                saved.append(row)
        return saved

    def _save_figures(aid: str, version: str, html_body: bytes,
                      pdf_body: bytes = b"") -> list[dict]:
        """从已存 HTML 抽图并下载；HTML 没位图就用 PDF 图页兜底。"""
        figures = files_lib.html_figures(html_body)
        if not figures:
            return _save_pdf_pages(aid, version, pdf_body) if pdf_body else []
        store = _file_store()
        client = ArxivClient(min_interval=0.4, timeout=settings.arxiv_timeout, retries=2)
        staged: list[tuple[int, dict, dict]] = []
        try:
            for index, fig in enumerate(figures):
                result = client.download(fig["url"])
                if not result["ok"]:          # 主站偶发 TLS 失败，退 export
                    alt = fig["url"].replace("https://arxiv.org/",
                                             "https://export.arxiv.org/", 1)
                    if alt != fig["url"]:
                        result = client.download(alt)
                if not result["ok"] or len(result["body"]) < 2048:
                    continue
                staged.append((index, fig, store.put(result["body"])))
        finally:
            client.close()
        if not staged:
            return []
        repo.clear_files(aid, "image")
        saved = []
        for index, fig, blob in staged:
            row = repo.put_file(aid, kind="image", seq=index, version=version,
                                sha256=blob["sha256"], size=blob["bytes"],
                                mime=fig["mime"], source_url=fig["url"], origin="arxiv",
                                meta={"caption": fig["caption"],
                                      "figure": fig["figure"], "alt": fig["alt"]})
            if row:
                saved.append(row)
        return saved

    def fetch_fulltext(arxiv_id: str, kinds: str = "pdf,html,txt") -> CommandResult:
        """按需抓全文。**正常流程不会调它**：只有用户明确说要全文时才用。"""
        aid = base_id(arxiv_id)
        paper = repo.paper(aid)
        if paper is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        wanted = [part.strip().lower() for part in (kinds or "pdf").replace("，", ",").split(",")
                  if part.strip()]
        bad = [kind for kind in wanted if kind not in files_lib.KINDS]
        if bad:
            raise MechaError(f"不支持的全文类型：{', '.join(bad)}", kind="bad_params",
                             hint="kinds 用 pdf/html/txt，逗号分隔")
        wanted = list(dict.fromkeys(wanted))
        if "txt" in wanted and not ({"pdf", "html"} & set(wanted)):
            raise MechaError("要 txt 就得同时要 pdf 或 html（txt 从它们抽）",
                             kind="bad_params", hint="kinds=pdf,html,txt")
        store = _file_store()
        client = ctx.client()
        statuses: dict[str, str] = {}
        stored: list[dict] = []
        pdf_body = b""
        html_body = b""
        html_text = ""
        version = paper.get("version") or ""
        try:
            if "pdf" in wanted:
                url = _export_pdf_url(paper, aid)
                result = client.download(url)
                if result["ok"] and result["body"][:4] == b"%PDF":
                    pdf_body = result["body"]
                    blob = store.put(pdf_body)
                    row = repo.put_file(aid, kind="pdf", version=version,
                                        sha256=blob["sha256"], size=blob["bytes"],
                                        mime=files_lib.MIME["pdf"], source_url=url,
                                        origin="arxiv",
                                        meta={"content_type": result["content_type"]})
                    if row:
                        stored.append(row)
                    statuses["pdf"] = f"ok ({blob['bytes']} bytes)"
                else:
                    statuses["pdf"] = result["error"] or "返回的不是 PDF"
            if "html" in wanted:
                url = f"https://arxiv.org/html/{aid}" + (f"v{version}" if version else "")
                result = client.download(url)
                if not result["ok"]:          # 主站偶发 TLS 失败，退 export 主机
                    alt = url.replace("https://arxiv.org/html/",
                                      "https://export.arxiv.org/html/", 1)
                    fallback = client.download(alt)
                    if fallback["ok"]:
                        result, url = fallback, alt
                body = result["body"]
                if result["ok"] and b"<html" in body[:4000].lower():
                    blob = store.put(body)
                    row = repo.put_file(aid, kind="html", version=version,
                                        sha256=blob["sha256"], size=blob["bytes"],
                                        mime=files_lib.MIME["html"], source_url=url,
                                        origin="arxiv",
                                        meta={"content_type": result["content_type"]})
                    if row:
                        stored.append(row)
                    html_body = body
                    html_text = files_lib.html_to_text(body)
                    statuses["html"] = f"ok ({blob['bytes']} bytes)"
                else:
                    statuses["html"] = result["error"] or "没有 HTML 版"
            if "txt" in wanted:
                text = html_text
                if not text and pdf_body:
                    try:
                        text = files_lib.pdf_to_text(pdf_body)
                    except Exception as exc:      # 扫描版/坏 PDF：保留 PDF，txt 报失败
                        statuses["txt"] = f"PDF 抽文失败：{type(exc).__name__}"
                if text:
                    blob = store.put(text.encode("utf-8"))
                    row = repo.put_file(aid, kind="txt", version=version,
                                        sha256=blob["sha256"], size=blob["bytes"],
                                        mime=files_lib.MIME["txt"], origin="arxiv",
                                        meta={"extracted_from": "html" if html_text else "pdf"})
                    if row:
                        stored.append(row)
                    statuses["txt"] = f"ok ({len(text)} 字)"
                elif "txt" not in statuses:
                    statuses["txt"] = "没有可抽的源"
            if html_body or pdf_body:
                figures = _save_figures(aid, version, html_body, pdf_body)
                if figures:
                    stored.extend(figures)
                    statuses["figures"] = f"ok ({len(figures)})"
                else:
                    statuses["figures"] = "none"
            else:
                statuses["figures"] = "skipped（没有 HTML）"
        finally:
            client.close()
        if not stored:
            raise MechaError(f"{aid} 的全文没有抓到", kind="fetch_failed",
                             hint="检查网络或稍后重试；也可以把文件放进 data/inbox 后用 paper_file(action='attach')")
        repo.record(op="file.fetched", target=aid, actor=_actor(),
                    after={"statuses": statuses,
                           "files": [{"kind": row["kind"], "bytes": row["bytes"],
                                      "sha256": row["sha256"]} for row in stored]})
        return _ok(arxiv_id=aid, statuses=statuses, files=stored,
                   hint="read_text 可直接读 txt；页面「全文」卡可打开/下载")

    register(define_command(
        name="fetch_fulltext", scope=("fetch",), side_effect=True,
        description="按需抓一篇的全文（PDF/HTML/TXT，并从 HTML 顺带抽图）。"
                    "普通搜论文、看摘要**不需要**它；只有用户明确要全文时才调。",
        parameters=_schema({"arxiv_id": _ID,
                            "kinds": {"type": "string",
                                      "description": "pdf,html,txt 的逗号组合，默认三者都要"}},
                           ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"},
                               "statuses": {"type": "object"},
                               "files": {"type": "array"}},
                              ["arxiv_id", "statuses", "files"]),
    ), fetch_fulltext)


    def fetch_figures(arxiv_id: str) -> CommandResult:
        """从已存 HTML 重新抽图（已有图会被这次结果替换）。"""
        aid = base_id(arxiv_id)
        paper = repo.paper(aid)
        if paper is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        store = _file_store()
        html_row = repo.file(aid, "html")
        pdf_row = repo.file(aid, "pdf")
        if html_row is None and pdf_row is None:
            raise MechaError(f"{aid} 还没有 HTML/PDF", kind="no_html",
                             hint="先 fetch_fulltext(kinds='html,pdf') 再抽图")
        html_body = store.read(html_row["sha256"]) if html_row else b""
        pdf_body = store.read(pdf_row["sha256"]) if pdf_row else b""
        figures = _save_figures(aid, paper.get("version") or "", html_body, pdf_body)
        if not figures:
            raise MechaError(f"{aid} 的 HTML/PDF 里没有可用的图", kind="no_figures",
                             hint="HTML 可能只有 SVG；PDF 页里也没找到 Figure 标记")
        repo.record(op="file.figures", target=aid, actor=_actor(),
                    after={"count": len(figures),
                           "files": [{"kind": item["kind"], "seq": item["seq"],
                                      "bytes": item["bytes"]} for item in figures]})
        return _ok(arxiv_id=aid, count=len(figures), figures=figures,
                   hint="read_paper.files 里 kind=image 的项带 path，可直接读")

    register(define_command(
        name="fetch_figures", scope=("fetch",), side_effect=True,
        description="从已存 HTML 抽图并下载（带 caption/图号）；HTML 只有 SVG 时"
                    "用 PDF 图页渲染兜底。给已有全文补图时用；fetch_fulltext 默认也会顺带抽。",
        parameters=_schema({"arxiv_id": _ID}, ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "count": {"type": "integer"},
                               "figures": {"type": "array"}},
                              ["arxiv_id", "count", "figures"]),
    ), fetch_figures)

    def attach_file(arxiv_id: str, filename: str, kind: str = "") -> CommandResult:
        """把 data/inbox 里的文件挂到论文上；PDF/HTML 顺带抽一份 txt。"""
        aid = base_id(arxiv_id)
        paper = repo.paper(aid)
        if paper is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        inbox = (Path(settings.data_dir) / "inbox").resolve()
        candidate = (inbox / filename).resolve()
        if inbox not in candidate.parents:
            raise MechaError("只能从 data/inbox 里取文件", kind="bad_path",
                             hint="把文件放到 data/inbox/ 下，再传文件名（可带子目录）")
        if not candidate.is_file():
            raise MechaError(f"data/inbox 里没有 {filename}", kind="not_found",
                             hint="先上传或拷贝到 data/inbox/")
        chosen = (kind or files_lib.kind_of(filename)).lower().strip()
        if chosen not in files_lib.KINDS:
            raise MechaError(f"不认识的全文类型 {chosen!r}", kind="bad_params",
                             hint="kind 用 pdf/html/txt/image")
        data = candidate.read_bytes()
        store = _file_store()
        blob = store.put(data)
        row = repo.put_file(aid, kind=chosen, version=paper.get("version") or "",
                            sha256=blob["sha256"], size=blob["bytes"],
                            mime=files_lib.MIME.get(chosen, ""), origin="inbox",
                            meta={"filename": filename})
        stored = [row] if row else []
        statuses = {chosen: f"ok ({blob['bytes']} bytes)"}
        if chosen in ("pdf", "html"):
            try:
                text = (files_lib.pdf_to_text(data) if chosen == "pdf"
                        else files_lib.html_to_text(data))
            except Exception:
                text = ""
            if text:
                t = store.put(text.encode("utf-8"))
                trow = repo.put_file(aid, kind="txt", version=paper.get("version") or "",
                                     sha256=t["sha256"], size=t["bytes"],
                                     mime=files_lib.MIME["txt"], origin="inbox",
                                     meta={"extracted_from": chosen, "filename": filename})
                if trow:
                    stored.append(trow)
                    statuses["txt"] = f"ok ({len(text)} 字)"
        repo.record(op="file.attached", target=aid, actor=_actor(),
                    after={"filename": filename, "statuses": statuses,
                           "files": [{"kind": item["kind"], "bytes": item["bytes"],
                                      "sha256": item["sha256"]} for item in stored]})
        return _ok(arxiv_id=aid, statuses=statuses, files=stored,
                   hint="页面「全文」卡可打开/下载；read_text 读 txt")

    def delete_file(arxiv_id: str, kind: str, seq: int = 0) -> CommandResult:
        aid = base_id(arxiv_id)
        row = repo.file(aid, kind, int(seq))
        if row is None:
            raise MechaError(f"{aid} 没有 {kind} 全文", kind="not_found",
                             hint="先看 read_paper 的 files")
        repo.delete_file(aid, kind, int(seq))
        repo.record(op="file.removed", target=aid, actor=_actor(),
                    before={"kind": kind, "seq": int(seq), "sha256": row["sha256"]})
        return _ok(arxiv_id=aid, kind=kind, seq=int(seq), removed=True)

    def paper_file(action: str, arxiv_id: str, filename: str = "",
                   kind: str = "", seq: int = 0) -> CommandResult:
        """用户自己放进来的全文：attach / delete。抓 arXiv 全文另用 fetch_fulltext。"""
        action = (action or "").strip().lower()
        if action == "attach":
            if not filename:
                raise MechaError("attach 要 filename", kind="bad_params",
                                 hint="先把文件放进 data/inbox/，再传文件名")
            return attach_file(arxiv_id, filename, kind)
        if action == "delete":
            if not kind:
                raise MechaError("delete 要 kind", kind="bad_params",
                                 hint="kind 用 pdf/html/txt/image")
            return delete_file(arxiv_id, kind, seq)
        raise MechaError(f"action 只能是 attach / delete，收到 {action!r}",
                         kind="bad_params",
                         hint="抓 arXiv 全文用 fetch_fulltext；本地文件用 attach/delete")

    register(define_command(
        name="paper_file", scope=("library",), side_effect=True,
        description="管理用户自己放进来的全文文件：attach（从 data/inbox 挂一个）/ "
                    "delete（移除登记）。抓 arXiv 全文另用 fetch_fulltext。",
        parameters=_schema({"action": {"type": "string", "description": "attach / delete"},
                            "arxiv_id": _ID,
                            "filename": {"type": "string",
                                         "description": "attach 用：data/inbox 下的文件名"},
                            "kind": {"type": "string",
                                     "description": "attach：pdf/html/txt/image；delete：要删的类型"},
                            "seq": {"type": "integer", "description": "delete 用：序号，默认 0"}},
                           ["action", "arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "statuses": {"type": "object"},
                               "files": {"type": "array"}, "kind": {"type": "string"},
                               "removed": {"type": "boolean"}},
                              ["arxiv_id"]),
    ), paper_file)

    # ------------------------------------------------------------------ 关键词（同一套标签）
    def _split_terms(text: str) -> list[str]:
        return [part.strip() for part in (text or "").replace("，", ",").split(",")
                if part.strip()]

    def tag_paper(arxiv_id: str, terms: str = "", remove: str = "") -> CommandResult:
        """加/删论文关键词。**加法语义**：没提的不会丢；删必须显式 remove。"""
        aid = base_id(arxiv_id)
        paper = repo.paper(aid)
        if paper is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        add = _split_terms(terms)
        drop = _split_terms(remove)
        if not add and not drop:
            raise MechaError("没有要加或删的关键词", kind="bad_params",
                             hint="terms='里德堡, XY模型' 或 remove='旧词'")
        before = repo.terms_of(aid)
        added = repo.add_terms(aid, add, source="tag")
        removed = repo.remove_terms(aid, drop)
        after = repo.terms_of(aid)
        repo.record(op="tags.update", target=aid, actor=_actor(),
                    before={"terms": before},
                    after={"terms": after, "added": added, "removed": removed})
        return _ok(arxiv_id=aid, terms=after, added=added, removed=removed,
                   count=len(after), hint="关键词是检索/画像的参考特征，不覆盖 arXiv 分类")

    def alias_term(canonical: str, aliases: str) -> CommandResult:
        """显式声明同义词/别名：把 aliases 合并到 canonical（不自动猜）。"""
        names = _split_terms(aliases)
        if not names:
            raise MechaError("没有要给的同义词", kind="bad_params",
                             hint="aliases='Rydberg, rydberg atoms'")
        result = repo.add_term_aliases(canonical, names)
        if not result["canonical"]:
            raise MechaError("canonical 不能为空", kind="bad_params",
                             hint="canonical='里德堡'")
        repo.record(op="terms.alias", target=result["canonical"], actor=_actor(),
                    after=result)
        return _ok(**result,
                   hint="旧词已并入 canonical；画像要 recompute_weights 才更新")

    register(define_command(
        name="alias_term", scope=("library",), side_effect=True,
        description="声明同义词/别名：把 aliases 合并到 canonical。会先搬已有论文关键词，"
                    "再登记；之后写卡/打标签遇到 alias 自动落到 canonical。",
        parameters=_schema({"canonical": {"type": "string",
                                          "description": "保留的规范词，如 里德堡"},
                            "aliases": {"type": "string",
                                        "description": "要并进来的别名，逗号分隔"}},
                           ["canonical", "aliases"]),
        output_schema=_out({"canonical": {"type": "string"},
                               "aliases": {"type": "array"},
                               "moved": {"type": "integer"}},
                              ["canonical", "aliases", "moved"]),
    ), alias_term)

    register(define_command(
        name="tag_paper", scope=("library",), side_effect=True,
        description="给论文加/删关键词（也就是标签）。入库时和任务中是**同一套**；"
                    "加法语义，删必须显式 remove。",
        parameters=_schema({"arxiv_id": _ID,
                            "terms": {"type": "string",
                                      "description": "要加的词，逗号分隔（可中文逗号）"},
                            "remove": {"type": "string",
                                       "description": "要删的词，逗号分隔"}},
                           ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"},
                               "terms": {"type": "array"},
                               "added": {"type": "array"},
                               "removed": {"type": "array"}},
                              ["arxiv_id", "terms", "added", "removed"]),
    ), tag_paper)

    # ------------------------------------------------------------------ 读过的凭证
    def write_card(arxiv_id: str, tldr: str | None = None, problem: str | None = None,
                   method: str | None = None, results: str | None = None,
                   novelty: str | None = None, terms: str | None = None) -> CommandResult:
        """**增量写卡**：`None` = 这一段不动；空串 = 清空。

        为什么不是"整卡替换"：实际用法绝大多数是"只改一句 TL;DR / 补一段结果"，
        要求每次重发五段既啰嗦，又会在模型漏字段时**静默清空**其余段落。
        """
        aid = base_id(arxiv_id)
        paper = repo.paper(aid)
        previous = repo.card(paper["id"]) if paper else None
        changes: dict = {}
        for key, value in (("tldr", tldr), ("problem", problem), ("method", method),
                           ("results", results), ("novelty", novelty)):
            if value is not None:
                changes[key] = value
        if terms is not None:
            changes["terms"] = [t.strip() for t in terms.replace("，", ",").split(",")
                                if t.strip()]
        if not changes:
            raise MechaError("没有要写的内容", kind="bad_params",
                             hint="至少给 tldr/problem/method/results/novelty/terms 之一；"
                                  "要清空某一段就显式传空字符串")
        if not repo.write_card(aid, changes, model="dsh", partial=True):
            raise MechaError(f"库里没有 {aid}", kind="not_found",
                             hint="先 fetch_paper 再写卡")
        card = repo.card(paper["id"])
        reference = software.results.reference("gp_card", aid, revision=card["revision"])
        repo.record(op="write_card", target=aid, actor=_actor(),
                    before={"revision": previous["revision"] if previous else 0},
                    after={"revision": card["revision"], "changed": sorted(changes),
                           "result_ref": reference}, role="mutation")
        return CommandResult(ok=True, values=dict(arxiv_id=aid,
                   terms=list(card["terms"]), has_card=True, revision=card["revision"],
                   changed=sorted(changes),
                   hint="只改给出的字段；有卡就能进稿：write_linear(title=…, "
                        "entries=[{'arxiv_id': …, 'why': …}])"), result_ref=reference)

    register(define_command(
        name="write_card", scope=("library",), side_effect=True,
        description="给一篇论文写卡：五段摘要 + 关键词。**只改给出的字段**，"
                    "没给的保持原样；要清空某一段就显式传空字符串。卡是「读过摘要」的物证。"
                    "terms 会**并入**论文关键词（不删旧词）；要删词用 tag_paper(remove=…)。",
        parameters=_schema({"arxiv_id": _ID,
                            "tldr": {"type": "string", "description": "一句话总括"},
                            "problem": {"type": "string"}, "method": {"type": "string"},
                            "results": {"type": "string"}, "novelty": {"type": "string"},
                            "terms": {"type": "string",
                                      "description": "语义关键词，逗号分隔"}},
                           ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "terms": {"type": "array"},
                               "has_card": {"type": "boolean"}},
                              ["arxiv_id", "terms", "has_card"]),
    ), write_card)

    # ------------------------------------------------------------------ 人的动作
    def record_signal(arxiv_id: str, signal: str, source: str = "measured") -> CommandResult:
        """`source` 区分**实测**（面板埋点）与**声明**（AI 转述"用户喜欢这篇"）。

        两者同表同权参与画像，但审计里要分得清——"用户真点了"和"AI 说用户喜欢"
        可信度不同，将来要分档加权时这是唯一的依据。
        """
        aid = base_id(arxiv_id)
        if signal not in settings.signal_weights:
            raise MechaError(f"未知信号 {signal!r}", kind="bad_signal",
                             hint="可写：/".join(settings.signal_weights))
        if source not in ("measured", "declared"):
            raise MechaError(f"source 只能是 measured / declared，收到 {source!r}",
                             kind="bad_params")
        if repo.paper(aid) is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        repo.record(op=f"signal:{signal}", target=aid, actor=_actor(),
                    after={"weight": settings.signal_weights[signal], "source": source})
        return _ok(arxiv_id=aid, signal=signal, source=source,
                   hint="信号已记账；权重在下次 recompute_weights 或读画像时体现")

    register(define_command(
        name="record_signal", scope=("library",), side_effect=True,
        description="记一个兴趣信号（view/outbound/download/read/star/skip/uninterested）。"
                    "source=measured 表示面板实测，declared 表示你代用户声明。",
        parameters=_schema({"arxiv_id": _ID,
                            "signal": {"type": "string", "description": "信号名"},
                            "source": {"type": "string",
                                       "description": "measured（实测）/ declared（声明）"}},
                           ["arxiv_id", "signal"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "signal": {"type": "string"},
                            "source": {"type": "string"}},
                           ["arxiv_id", "signal", "source"]),
    ), record_signal)

    def _state(arxiv_id: str, field: str, value: bool, op: str) -> CommandResult:
        aid = base_id(arxiv_id)
        previous = repo.paper_view(aid)
        if repo.set_state(aid, field, value) is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        repo.record(op=op, target=aid, actor=_actor(), after={field: value},
                    before={field: previous["reading"][field]}, role="mutation")
        return _ok(arxiv_id=aid, **{field: value})

    def set_paper_state(arxiv_id: str, starred: bool | None = None,
                        read: bool | None = None,
                        skipped: bool | None = None) -> CommandResult:
        """一次改一个/多个人的状态。

        只有 skipped=True 记一条负向信号；取消只清状态、不补信号——账本只追加，
        多出来的「补一条正向」是编数据。要抵消那一下，用 star / download 等真实行为。
        """
        aid = base_id(arxiv_id)
        if starred is None and read is None and skipped is None:
            raise MechaError("没有要改的状态", kind="bad_params",
                             hint="至少给 starred / read / skipped 之一")
        if repo.paper(aid) is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        if starred is not None:
            _state(aid, "starred", starred, "set_paper_state")
        if read is not None:
            _state(aid, "read", read, "set_paper_state")
        if skipped is not None:
            _state(aid, "skipped", skipped, "set_paper_state")
            if skipped:
                repo.record(op="signal:uninterested", target=aid, actor=_actor(),
                            after={"weight": settings.signal_weights["uninterested"]})
        state = repo.paper_view(aid)["reading"]
        return _ok(arxiv_id=aid, **state)

    register(define_command(
        name="set_paper_state", scope=("library",), side_effect=True,
        description="改论文的人的状态：收藏 / 已读 / 跳过。给哪个改哪个；"
                    "skipped=True 才记负向信号，取消只清状态。",
        parameters=_schema({"arxiv_id": _ID,
                            "starred": {"type": "boolean", "description": "收藏 / 取消收藏"},
                            "read": {"type": "boolean", "description": "已读 / 未读"},
                            "skipped": {"type": "boolean", "description": "不感兴趣 / 取消"}},
                           ["arxiv_id"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "starred": {"type": "boolean"},
                               "read": {"type": "boolean"}, "skipped": {"type": "boolean"}},
                              ["arxiv_id", "starred", "read", "skipped"]),
    ), set_paper_state)

    def add_note(arxiv_id: str, content: str) -> CommandResult:
        aid = base_id(arxiv_id)
        note_id = repo.add_note(aid, content)
        if note_id is None:
            raise MechaError(f"库里没有 {aid}", kind="not_found", hint="先 fetch_paper")
        repo.record(op="add_note", target=aid, actor=_actor(), after={"note_id": note_id})
        return _ok(arxiv_id=aid, note_id=note_id)

    register(define_command(
        name="add_note", scope=("library",), side_effect=True,
        description="给论文加一条笔记。",
        parameters=_schema({"arxiv_id": _ID, "content": {"type": "string"}},
                           ["arxiv_id", "content"]),
        output_schema=_out({"arxiv_id": {"type": "string"}, "note_id": {"type": "integer"}},
                              ["arxiv_id", "note_id"]),
    ), add_note)

    # ------------------------------------------------------------------ 兴趣
    def recompute_weights() -> CommandResult:
        stats = scoring.recompute_profile(repo, settings.signal_weights)
        repo.record(op="recompute_weights", actor=_actor(), after=stats)
        return _ok(**stats)

    register(define_command(
        name="recompute_weights", scope=("profile",), side_effect=True,
        description="从信号账本全量重建画像权重（锚点不动）。",
        parameters=_schema({}, []),
        output_schema=_out({"signals": {"type": "integer"}, "keys": {"type": "integer"},
                               "missing_papers": {"type": "array"}},
                              ["signals", "keys"]),
    ), recompute_weights)

    def add_anchor(dimension: str, key: str, weight: float = 1.0) -> CommandResult:
        old = repo.conn.execute("SELECT w,source FROM profile_weights WHERE kind=? AND key=?",
                                (dimension, key)).fetchone()
        try:
            scoring.set_anchor(repo, dimension=dimension, key=key, weight=float(weight))
        except ValueError as exc:
            raise MechaError(str(exc), kind="bad_dimension",
                             hint="dimension 只能是 category / term / author") from exc
        repo.record(op="add_anchor", actor=_actor(),
                    before=dict(old) if old else None,
                    after={"dimension": dimension, "key": key, "weight": float(weight)})
        return _ok(dimension=dimension, key=key, weight=float(weight))



    def remove_anchor(dimension: str, key: str) -> CommandResult:
        old = repo.conn.execute("SELECT w,source FROM profile_weights WHERE kind=? AND key=?",
                                (dimension, key)).fetchone()
        removed = scoring.remove_anchor(repo, dimension=dimension, key=key)
        repo.record(op="remove_anchor", actor=_actor(),
                    before=dict(old) if old else None,
                    after={"dimension": dimension, "key": key, "removed": removed})
        return _ok(dimension=dimension, key=key, removed=removed)

    def set_anchor(dimension: str, key: str,
                   weight: float | None = None) -> CommandResult:
        """weight 省略/None = 删除锚点；给数字 = 钉住/更新。"""
        if weight is None:
            return remove_anchor(dimension, key)
        return add_anchor(dimension, key, weight)

    register(define_command(
        name="set_anchor", scope=("profile",), side_effect=True,
        description="钉住/更新人工权重（不衰减、不参与重算）；weight 省略即删除。",
        parameters=_schema({"dimension": {"type": "string",
                                          "description": "category / term / author"},
                            "key": {"type": "string"},
                            "weight": {"type": "number",
                                       "description": "省略=删除；给数字=钉住/更新"}},
                           ["dimension", "key"]),
        output_schema=_out({"dimension": {"type": "string"}, "key": {"type": "string"},
                               "weight": {"type": "number"}, "removed": {"type": "boolean"}},
                              ["dimension", "key"]),
    ), set_anchor)

    # ------------------------------------------------------------------ 草稿
    #
    # 为什么拆成两条命令（而不是一条 `write_draft(kind=…, payload=…)`）：
    # `payload` 是个"按 kind 变形的袋子"，schema 管不了，AI 只能靠描述猜键名。
    # 拆开后每条命令的参数就是真 schema：数组、对象各归各位，校验与教学都在位。
    # 又为什么都要 `mode`：整份替换意味着**改一个字也要把整张图重说一遍**，
    # 而且几十个元素一次生成、中途截断就整份失败。增量只发这一批，断了丢一批。
    def _save_draft(kind: str, title: str, incoming: dict, note: str, draft_id: int,
                    mode: str, remove: list, op: str, expected_revision=None) -> CommandResult:
        title = (title or "").strip()
        if not title:
            raise MechaError("title 不能为空", kind="bad_params",
                             hint="草稿名就是情景，如「光镊搬运近三个月」")
        mode = (mode or "merge").strip().lower()
        if mode not in ("merge", "replace"):
            raise MechaError(f"mode 只能是 merge / replace，收到 {mode!r}",
                             kind="bad_params",
                             hint="merge=只发这一批（默认）；replace=整份替换")
        if isinstance(incoming, str):                 # 另一侧可能把 JSON 当字符串送来
            try:
                incoming = json.loads(incoming) if incoming.strip() else {}
            except ValueError as exc:
                raise MechaError(f"载荷不是合法 JSON：{exc}", kind="bad_params") from exc
        incoming = incoming if isinstance(incoming, dict) else {}
        ident = int(draft_id or 0)
        # 按 id 就只按 id；不给 id 就只按标题找——**纯数字标题（「1024」）不能被当成 id**
        found = repo.draft(ident) if ident else repo.draft_by_title(title)
        repo.check_revision(ident or title, found, expected_revision)
        if mode == "replace" and remove:
            raise MechaError("replace 与 remove 不能同时使用", kind="bad_params",
                             hint="replace 提交完整内容，merge 通过 remove 删除指定元素")
        if found is not None and found["kind"] != kind:
            raise MechaError(f"「{found['title']}」是 {found['kind']} 草稿，不能写成 {kind}",
                             kind="bad_params",
                             hint="换个 title，或先 draft_admin(action='rename') 腾出这个名字")
        existing = (found["payload"] or {}) if (mode == "merge" and found) else None
        ident = ident or (int(found["id"]) if found else 0)
        merged = (draft_lib.apply_merge(kind, existing, incoming, remove)
                  if mode == "merge" else incoming)
        try:
            clean = draft_lib.normalize(kind, merged, repo)
        except draft_lib.DraftError as exc:
            hint = ("merge 时只发新增/改动的；要删必须写进 remove（没提到≠删掉）"
                    if mode == "merge" else "先 drafts(ident=…) 看已有形状，按回执改")
            raise MechaError(str(exc), kind="bad_draft", hint=hint) from exc
        checks = draft_lib.checkup(repo, kind, clean,
                                   recent_days=settings.recent_draft_days,
                                   exclude_draft_id=ident or None)
        ident = repo.save_draft(kind=kind, title=title, note=note or "", payload=clean,
                                author=_actor(), draft_id=ident or None,
                                expected_revision=expected_revision)
        saved = repo.draft(ident)
        reference = software.results.reference("gp_draft", str(ident), revision=saved["revision"])
        repo.record(op=op, target=str(ident), actor=_actor(),
                    before={"revision": found["revision"] if found else 0},
                    after={"kind": kind, "title": title, "mode": mode,
                           "count": checks["total"], "elements": checks["elements"],
                           "removed": len(remove or []), "revision": saved["revision"],
                           "result_ref": reference}, role="mutation")
        return CommandResult(ok=True, values={"draft_id": ident, "kind": kind,
            "title": title, "mode": mode, "checkup": checks, "revision": saved["revision"],
            "revision_policy": "checked" if expected_revision is not None else "serialized_legacy"},
            result_ref=reference)

    def write_linear(title: str = "", entries: list | None = None, note: str = "",
                     draft_id: int = 0, mode: str = "merge",
                     remove: list | None = None, expected_revision: int | None = None) -> CommandResult:
        return _save_draft("linear", title, {"entries": entries or []}, note,
                           draft_id, mode, list(remove or []), "write_linear", expected_revision)

    register(define_command(
        name="write_linear", scope=("drafts",), side_effect=True,
        description="写线性草稿（条目 + 一句 why）。**支持增量**：默认 mode=merge，"
                    "只发新增或改动的条目，按 arxiv_id 认人（重复=就地更新，新的追加到末尾，"
                    "数组顺序就是页面顺序）；要删必须写进 remove。mode=replace 才整份替换。",
        parameters=_schema({"title": {"type": "string", "description": "草稿名=情景"},
                            "entries": {"type": "array",
                                        "description": "[{arxiv_id, why, group?}]；"
                                                       "merge 时只发这一批"},
                            "note": {"type": "string"},
                            "draft_id": {"type": "integer",
                                         "description": "指定那一份；省略=按 title 找同名"},
                            "mode": {"type": "string",
                                     "description": "merge（默认，增量）/ replace（整份替换）"},
                            "expected_revision": {"type": "integer", "description": "读取所得修订，0 表示预期新建；省略时串行兼容旧调用"},
                            "remove": {"type": "array",
                                       "description": "要删掉的 arxiv_id 列表"}},
                           ["title"]),
        output_schema=_out({"draft_id": {"type": "integer"}, "kind": {"type": "string"},
                               "title": {"type": "string"}, "mode": {"type": "string"},
                               "checkup": {"type": "object"}},
                              ["draft_id", "kind", "title", "mode", "checkup"]),
    ), write_linear)

    def write_network(title: str = "", nodes: list | None = None, edges: list | None = None,
                      layout: dict | None = None, note: str = "", draft_id: int = 0,
                      mode: str = "merge", remove: list | None = None,
                      expected_revision: int | None = None) -> CommandResult:
        return _save_draft("network", title,
                           {"nodes": nodes or [], "edges": edges or [],
                            "layout": layout or {}},
                           note, draft_id, mode, list(remove or []), "write_network", expected_revision)

    register(define_command(
        name="write_network", scope=("drafts",), side_effect=True,
        description="写网络草稿（自由画布：论文/文字/便签/框混排，坐标由 Graphviz 算）。"
                    "**支持增量**：默认 mode=merge，只发新增或改动的节点与边，节点按 id、"
                    "边按 (src,dst) 认人；要删必须写进 remove。论文节点只写 {id, arxiv_id} "
                    "即可，label 省略时从库里补标题（必须在库，点开进详情页）。"
                    "kind 只决定缺省样式：paper / text / note / group（用 parent 框住别人）/ badge，"
                    "形状可另给 shape（Graphviz 任意 shape 名）。",
        parameters=_schema({"title": {"type": "string", "description": "草稿名=情景"},
                            "nodes": {"type": "array",
                                      "description": "[{id, kind, label?, arxiv_id?, parent?, "
                                                     "shape?, rank?}]；merge 时只发这一批"},
                            "edges": {"type": "array",
                                      "description": "[{src, dst, label?, style?, arrow?}]；"
                                                     "style: solid|dashed|dotted，arrow: normal|none"},
                            "layout": {"type": "object",
                                       "description": "{rankdir: 'TB'|'LR'}"},
                            "note": {"type": "string"},
                            "draft_id": {"type": "integer",
                                         "description": "指定那一份；省略=按 title 找同名"},
                            "mode": {"type": "string",
                                     "description": "merge（默认，增量）/ replace（整份替换）"},
                            "expected_revision": {"type": "integer", "description": "读取所得修订；省略时串行兼容旧调用"},
                            "remove": {"type": "array",
                                       "description": "要删掉的节点 id 列表"}},
                           ["title"]),
        output_schema=_out({"draft_id": {"type": "integer"}, "kind": {"type": "string"},
                               "title": {"type": "string"}, "mode": {"type": "string"},
                               "checkup": {"type": "object"}},
                              ["draft_id", "kind", "title", "mode", "checkup"]),
    ), write_network)

    def draft_admin(action: str, draft_id: int | None = None, title: str = "",
                    expected_revision: int | None = None, kind: str = "") -> CommandResult:
        """草稿管理：rename / delete / default。"""
        action = (action or "").strip().lower()
        if action == "rename":
            if draft_id is None or not (title or "").strip():
                raise MechaError("rename 要 draft_id 和 title", kind="bad_params",
                                 hint="先 drafts(ident=…) 看当前修订")
            previous = repo.draft(int(draft_id))
            if previous is None:
                raise MechaError(f"没有草稿 {draft_id}", kind="not_found")
            try:
                renamed = repo.rename_draft(int(draft_id), title.strip(),
                                            expected_revision=expected_revision)
            except RevisionConflict:
                raise
            except ValueError as exc:
                raise MechaError(str(exc), kind="bad_params") from exc
            if not renamed:
                raise MechaError("改名失败：可能已有同名草稿", kind="bad_params",
                                 hint="先 drafts() 看现有名字")
            repo.record(op="rename_draft", actor=_actor(),
                        before={"title": previous["title"], "revision": previous["revision"]},
                        after={"id": int(draft_id), "title": title,
                               "revision": repo.draft(int(draft_id))["revision"]})
            return _ok(action="rename", draft_id=int(draft_id), title=title.strip(),
                       revision=repo.draft(int(draft_id))["revision"])
        if action == "delete":
            if draft_id is None:
                raise MechaError("delete 要 draft_id", kind="bad_params")
            previous = repo.draft(int(draft_id))
            if previous is None:
                raise MechaError(f"没有草稿 {draft_id}", kind="not_found")
            removed = repo.delete_draft(int(draft_id), expected_revision=expected_revision)
            repo.record(op="delete_draft", actor=_actor(), before=previous,
                        after={"id": int(draft_id), "removed": removed})
            return _ok(action="delete", draft_id=int(draft_id), removed=removed)
        if action == "default":
            if kind not in ("linear", "network"):
                raise MechaError(f"kind 只能是 linear / network，收到 {kind!r}",
                                 kind="bad_params")
            setting_key = f"page.{kind}.default"
            previous = repo.setting(setting_key)
            target = int(draft_id or 0)
            repo.set_setting(setting_key, str(target) if target else "")
            repo.record(op="set_default_draft", actor=_actor(),
                        before={"kind": kind, "draft_id": int(previous or 0)},
                        after={"kind": kind, "draft_id": target})
            return _ok(action="default", kind=kind, draft_id=target)
        raise MechaError(f"action 只能是 rename / delete / default，收到 {action!r}",
                         kind="bad_params",
                         hint="rename 要 draft_id+title；delete 要 draft_id；default 要 kind")

    register(define_command(
        name="draft_admin", scope=("drafts",), side_effect=True,
        description="草稿管理：rename（改名，要 draft_id+title）、delete（删除，要 draft_id）、"
                    "default（设某页默认，要 kind）。",
        parameters=_schema({"action": {"type": "string",
                                       "description": "rename / delete / default"},
                            "draft_id": {"type": "integer", "description": "草稿 id"},
                            "title": {"type": "string", "description": "rename 的新名字"},
                            "expected_revision": {"type": "integer",
                                                  "description": "读取所得修订（防覆盖）"},
                            "kind": {"type": "string",
                                     "description": "default 用：linear / network"}},
                           ["action"]),
        output_schema=_out({"action": {"type": "string"},
                               "draft_id": {"type": "integer"}, "title": {"type": "string"},
                               "revision": {"type": "integer"}, "removed": {"type": "boolean"},
                               "kind": {"type": "string"}},
                              ["draft_id"]),
    ), draft_admin)

    # ------------------------------------------------------------------ 引文
    def _sync(arxiv_id: str, limit: int, *, incoming: bool) -> CommandResult:
        from ..scholar import ScholarError
        aid = base_id(arxiv_id)
        client = ctx.scholar()
        try:
            rows = (client.citations(aid, limit=int(limit)) if incoming
                    else client.references(aid, limit=int(limit)))
        except ScholarError as exc:
            raise MechaError(str(exc), kind="scholar_unavailable",
                             hint="Semantic Scholar 限速或没这篇；稍后重试或调小 limit") from exc
        finally:
            client.close()
        with software.history.transaction():
            stats = (repo.merge_incoming(aid, rows) if incoming
                     else repo.replace_edges(aid, rows))
            repo.record(op="sync_citations", target=aid, actor=_actor(),
                        after={**stats, "direction": "in" if incoming else "out",
                               "fetched": len(rows), "requested_limit": int(limit),
                               "commit_policy": "fetched_batch_atomic"})
        return _ok(**stats)

    def sync_citations(arxiv_id: str, direction: str = "out",
                       limit: int = 40) -> CommandResult:
        direction = (direction or "out").strip().lower()
        if direction in ("out", "references", "cites"):
            incoming = False
        elif direction in ("in", "citations", "cited_by"):
            incoming = True
        else:
            raise MechaError(f"direction 只能是 out / in，收到 {direction!r}",
                             kind="bad_params",
                             hint="out=参考文献；in=谁引用了它")
        return _sync(arxiv_id, limit, incoming=incoming)

    register(define_command(
        name="sync_citations", scope=("citations",), side_effect=True,
        description="同步引文边：direction=out 拉参考文献（幂等覆盖），in 拉引用它的论文（增量）。",
        parameters=_schema({"arxiv_id": _ID,
                            "direction": {"type": "string", "default": "out",
                                          "description": "out=参考文献 / in=被引用"},
                            "limit": {"type": "integer", "description": "最多拉几条"}},
                           ["arxiv_id"]),
        output_schema=_out({"src": {"type": "string"}, "dst": {"type": "string"},
                               "kind": {"type": "string"}, "removed": {"type": "integer"},
                               "added": {"type": "integer"}},
                              ["kind", "added"]),
    ), sync_citations)

    # ------------------------------------------------------------------ 配置
    def set_config(key: str, value: float, channel=None) -> CommandResult:
        """配置也要过 Gate：先校验、再落史、再装回进程。"""
        if key not in config_mod.CONFIG_SCHEMA:
            raise MechaError(f"{key!r} 不是可写配置", kind="unknown_key",
                             hint="可写键见 read_config")
        cast = config_mod.coerce(key, value)
        software.gate.set(channel, key, cast, reason="set_config")
        repo.conn.after_commit(lambda: config_mod.apply_snapshot(settings, {key: cast}))
        return _ok(key=key, value=cast, hint="立即生效；read_config 可回读")

    register(define_command(
        name="set_config", scope=("config",), side_effect=True, wants_channel=True,
        description="改一个标量配置（立即生效，并作为域状态留史）。",
        parameters=_schema({"key": {"type": "string", "description": "配置键"},
                            "value": {"type": "number", "description": "新值"}},
                           ["key", "value"]),
        output_schema=_out({"key": {"type": "string"}, "value": {"type": "number"}},
                              ["key", "value"]),
    ), set_config)

    return names
