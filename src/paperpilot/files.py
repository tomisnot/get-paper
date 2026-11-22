"""论文全文：内容寻址的文件库 + 文本抽取。

全文是**可选属性**：抓取/入库默认都不碰它，只有用户明确要求（MCP 的
fetch_fulltext、页面上的「抓取全文」）或自己把文件放进 data/inbox/ 时才落库。
字节放 data/files/<sha[:2]>/<sha>，SQLite 只存指针（paper_files），
同一份 PDF 被多篇论文引用时只占一份。
"""

from __future__ import annotations

import hashlib
import io
import mimetypes
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

#: 允许的全文类型。image 先留位（P2），暂不自动生成。
KINDS = ("pdf", "html", "txt", "image")

MIME = {
    "pdf": "application/pdf",
    "html": "text/html; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "image": "application/octet-stream",
}


class FileStore:
    """按内容哈希落盘；写一次、之后只读。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def path(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256

    def exists(self, sha256: str) -> bool:
        return self.path(sha256).is_file()

    def put(self, data: bytes) -> dict:
        digest = hashlib.sha256(data).hexdigest()
        target = self.path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            tmp = target.with_name(f".{digest[:12]}.tmp")
            tmp.write_bytes(data)
            tmp.replace(target)          # 同卷原子替换：不会留下半个文件
        return {"sha256": digest, "bytes": len(data), "path": str(target)}

    def read(self, sha256: str) -> bytes:
        return self.path(sha256).read_bytes()


def kind_of(filename: str) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in (".html", ".htm"):
        return "html"
    if suffix in (".txt", ".md"):
        return "txt"
    if suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        return "image"
    return ""


class _TextReader(HTMLParser):
    """够用的 HTML→文本：跳过脚本/样式/公式，块级标签换行。"""

    SKIP = {"script", "style", "noscript", "svg", "math", "nav", "footer", "header"}
    BLOCK = {"p", "div", "section", "article", "main", "h1", "h2", "h3", "h4",
             "h5", "h6", "li", "tr", "br", "pre", "blockquote", "table",
             "figure", "figcaption", "dt", "dd"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        text = " ".join(data.split())
        if text:
            self.parts.append(text + " ")

    def text(self) -> str:
        return normalize_text("".join(self.parts))


def html_to_text(raw: bytes) -> str:
    """只抽正文 article（arXiv HTML 的页面导航/工具栏不进 txt）。"""
    source = raw.decode("utf-8", "replace")
    match = re.search(r"<article\b[^>]*>(.*?)</article>", source, re.S | re.I)
    if match:
        source = match.group(1)
    parser = _TextReader()
    try:
        parser.feed(source)
    except Exception:                     # 坏 HTML 不该让整次抓取失败
        return ""
    return parser.text()


def pdf_to_text(raw: bytes) -> str:
    """抽 PDF 正文。pypdf 是纯 Python，慢一点但不用装原生库。"""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:                 # 单页坏了不影响其余页
            pages.append("")
    return normalize_text("\n\n".join(pages))




class _FigureReader(HTMLParser):
    """收集 <figure><img><figcaption>；没有 figure 包裹的 img 进 loose。"""

    SKIP = ("/static/", "data:", "logo", "favicon", "smileybones", "funders")
    IMAGE_SUFFIX = (".png", ".jpg", ".jpeg", ".webp", ".gif")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.figures: list[dict] = []
        self.loose: list[dict] = []
        self._current: dict | None = None
        self._caption = False

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs = dict(attrs)
        if tag == "figure":
            self._current = {"src": "", "alt": "", "caption": ""}
        elif tag == "img":
            src = (attrs.get("src") or "").strip()
            if not src:
                return
            if self._current is not None and not self._current["src"]:
                self._current["src"] = src
                self._current["alt"] = (attrs.get("alt") or "").strip()
            elif self._current is None:
                self.loose.append({"src": src, "alt": (attrs.get("alt") or "").strip(),
                                   "caption": ""})
        elif tag == "figcaption" and self._current is not None:
            self._caption = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "figcaption":
            self._caption = False
        elif tag == "figure" and self._current is not None:
            if self._current["src"]:
                self.figures.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._caption and self._current is not None:
            self._current["caption"] += " " + data


def _figure_url(src: str) -> str:
    src = (src or "").strip()
    if src.startswith(("http://", "https://")):
        return src
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return "https://arxiv.org" + src
    return "https://arxiv.org/html/" + src.lstrip("./")


def html_figures(raw: bytes, *, limit: int = 20) -> list[dict]:
    """从 arXiv HTML 抽图：返回 urls + caption + 图号，已过滤 logo/图标/内联 base64。"""
    reader = _FigureReader()
    try:
        reader.feed(raw.decode("utf-8", "replace"))
    except Exception:
        return []
    items = reader.figures or reader.loose
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        src = item.get("src", "")
        low = src.lower()
        if any(skip in low for skip in _FigureReader.SKIP):
            continue
        suffix = Path(urlparse(src).path).suffix.lower()
        if suffix not in _FigureReader.IMAGE_SUFFIX:
            continue
        url = _figure_url(src)
        if url in seen:
            continue
        seen.add(url)
        caption = normalize_text(item.get("caption", ""))[:1000]
        match = re.search(r"figure\s*(\d+)", caption, re.I)
        number = int(match.group(1)) if match else len(out) + 1
        mime = mimetypes.guess_type(url)[0] or "image/png"
        out.append({"url": url, "caption": caption,
                    "alt": (item.get("alt") or "").strip()[:200],
                    "figure": number, "mime": mime})
        if len(out) >= limit:
            break
    return out




def pdf_figure_pages(raw: bytes, *, max_pages: int = 10) -> list[dict]:
    """PDF 里带 Figure/FIG. 的页（用于 HTML 只有 SVG、没有位图时兜底）。"""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = list(reader.pages)
    except Exception:
        return []
    out: list[dict] = []
    for index, page in enumerate(pages):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        match = re.search(r"(?:FIG\.|Figure)\s*(\d+)", text, re.I)
        if not match:
            continue
        caption = normalize_text(text[match.start():match.start() + 700])
        out.append({"page": index + 1, "figure": int(match.group(1)),
                    "caption": caption})
        if len(out) >= max_pages:
            break
    return out


def render_pdf_page(pdf: bytes, page: int, *, dpi: int = 110) -> bytes:
    """用 pdftoppm 把一页渲染成 PNG（TeX Live 自带）。"""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="gpfig_") as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(pdf)
        prefix = Path(tmp) / "page"
        result = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), "-f", str(page), "-l", str(page),
             "-singlefile", str(src), str(prefix)],
            capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode("utf-8", "replace")[:200])
        out = prefix.with_suffix(".png")
        if not out.is_file():
            raise RuntimeError("pdftoppm 没生成 PNG")
        return out.read_bytes()


def normalize_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def text_window(text: str, offset: int = 0, limit: int = 20000) -> dict:
    """按字符切片；不用行号，是因为不同抽取器的换行不可靠。"""
    total = len(text)
    start = max(0, min(int(offset), total))
    limit = max(1, int(limit))
    end = min(total, start + limit)
    return {"total": total, "offset": start, "end": end,
            "text": text[start:end],
            "next_offset": end if end < total else None}
