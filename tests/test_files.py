from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from paperpilot import files as files_lib
from paperpilot.arxiv_client import ArxivClient
from paperpilot.web import create_app


def test_file_store_is_content_addressed(tmp_path):
    store = files_lib.FileStore(tmp_path / "files")
    first = store.put(b"hello")
    second = store.put(b"hello")
    assert first["sha256"] == second["sha256"]
    assert first["bytes"] == 5
    assert store.read(first["sha256"]) == b"hello"
    assert store.path(first["sha256"]).is_file()


def test_html_to_text_and_window():
    text = files_lib.html_to_text(
        b"<html><body><h1>Title</h1><p>Hello <b>world</b>.</p>"
        b"<script>bad()</script></body></html>")
    assert "Hello world" in text
    assert "bad()" not in text
    assert files_lib.text_window("abcdef", offset=2, limit=3) == {
        "total": 6, "offset": 2, "end": 5, "text": "cde", "next_offset": 5}


def test_html_extraction_skips_page_chrome():
    raw = (b"<html><body><nav>Skip to main content</nav>"
           b"<article><h1>Title</h1><p>Real body.</p></article></body></html>")
    text = files_lib.html_to_text(raw)
    assert text.startswith("Title")
    assert "Real body" in text
    assert "Skip to main content" not in text


def fake_download(self, url):
    if "/pdf/" in url:
        return {"ok": True, "status": 200, "body": b"%PDF-1.4\n%fake\n",
                "content_type": "application/pdf", "error": ""}
    return {"ok": True, "status": 200,
            "body": b"<html><body><h1>Title</h1><p>Hello full text.</p>"
                    b"<script>bad()</script></body></html>",
            "content_type": "text/html", "error": ""}


def test_fetch_fulltext_is_opt_in_and_readable(stack, paper, monkeypatch):
    aid = paper("2610.06001")
    assert stack.repo.paper_view(aid)["files"] == []
    monkeypatch.setattr(ArxivClient, "download", fake_download)
    before = len(stack.repo.events(op_prefix="file.fetched"))
    result = stack.invoke("fetch_fulltext", {"arxiv_id": aid}, side="ai")
    assert not result["is_error"], result
    assert {item["kind"] for item in result["value"]["files"]} == {"pdf", "html", "txt"}
    assert {item["kind"] for item in stack.repo.paper_view(aid)["files"]} == {"pdf", "html", "txt"}
    assert len(stack.repo.events(op_prefix="file.fetched")) == before + 1

    read = stack.tools.execute("read_text", {"arxiv_id": aid, "limit": 5000})
    assert not read["is_error"], read
    assert "Hello full text" in read["value"]["text"]
    assert "bad()" not in read["value"]["text"]
    assert Path(read["value"]["file"]["path"]).is_file()

    view = stack.tools.execute("read_paper", {"arxiv_id": aid})["value"]["paper"]
    pdf = next(item for item in view["files"] if item["kind"] == "pdf")
    assert pdf["exists"] is True
    assert Path(pdf["path"]).is_file()
    assert Path(pdf["path"]).read_bytes()[:4] == b"%PDF"

    again = stack.invoke("fetch_fulltext",
                         {"arxiv_id": aid, "kinds": "pdf,html,txt"}, side="ai")
    assert not again["is_error"], again
    assert len(stack.repo.files_of(aid)) == 3      # 重抓覆盖，不新增行


def test_fetch_paper_does_not_touch_fulltext(stack, paper, monkeypatch):
    aid = paper("2610.06002")
    payload = {"arxiv_id": aid, "version": "1", "title": "Paper", "abstract": "A",
               "authors": ["Alice"], "categories": ["quant-ph"],
               "primary_category": "quant-ph",
               "published_at": "2026-10-01 00:00:00", "updated_at": "2026-10-01 00:00:00",
               "pdf_url": f"https://arxiv.org/pdf/{aid}",
               "abs_url": f"https://arxiv.org/abs/{aid}"}
    monkeypatch.setattr(ArxivClient, "get", lambda self, arxiv_id: payload)

    def boom(self, url):
        raise AssertionError("fetch_paper 不应下载全文")

    monkeypatch.setattr(ArxivClient, "download", boom)
    result = stack.invoke("fetch_paper", {"arxiv_id": aid}, side="ai")
    assert not result["is_error"], result
    assert stack.repo.files_of(aid) == []


def test_attach_from_inbox_and_delete(stack, ctx, paper):
    aid = paper("2610.06003")
    inbox = Path(ctx.settings.data_dir) / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "note.txt").write_text("本地全文 hello", encoding="utf-8")

    result = stack.invoke("paper_file", {"action": "attach", "arxiv_id": aid,
                                         "filename": "note.txt"}, side="ai")
    assert not result["is_error"], result
    assert stack.repo.file(aid, "txt")["bytes"] > 0
    read = stack.tools.execute("read_text", {"arxiv_id": aid})
    assert "本地全文" in read["value"]["text"]

    bad = stack.invoke("paper_file", {"action": "attach", "arxiv_id": aid,
                                       "filename": "../escape.txt"}, side="ai")
    assert bad["is_error"]
    assert bad["error"]["info"]["kind"] == "bad_path"

    removed = stack.invoke("paper_file", {"action": "delete", "arxiv_id": aid,
                                           "kind": "txt"}, side="ai")
    assert not removed["is_error"], removed
    assert stack.repo.file(aid, "txt") is None


def test_web_upload_serve_and_read(stack, ctx, paper):
    aid = paper("2610.06004")
    client = TestClient(create_app(stack))
    page = client.get(f"/papers/{aid}")
    assert page.status_code == 200
    assert "全文" in page.text

    upload = client.post(f"/papers/{aid}/files",
                         files={"file": ("upload.txt", b"hello upload", "text/plain")},
                         follow_redirects=False)
    assert upload.status_code == 303
    assert ctx.repo.file(aid, "txt")

    served = client.get(f"/papers/{aid}/file/txt")
    assert served.status_code == 200
    assert b"hello upload" in served.content

    reader = client.get(f"/papers/{aid}/text")
    assert reader.status_code == 200
    assert "hello upload" in reader.text

def test_html_figures_resolve_and_filter():
    raw = (b'<figure><img src="2207.12930v2/fig1.png" alt="a">'
           b'<figcaption>Figure 1: Test caption</figcaption></figure>'
           b'<img src="/static/base/logo.svg">')
    figs = files_lib.html_figures(raw)
    assert len(figs) == 1
    assert figs[0]["url"] == "https://arxiv.org/html/2207.12930v2/fig1.png"
    assert figs[0]["figure"] == 1
    assert "Test caption" in figs[0]["caption"]


def test_fetch_fulltext_stores_figures(stack, paper, monkeypatch):
    aid = paper("2610.06005")

    def download(self, url):
        if "/pdf/" in url:
            return {"ok": True, "status": 200, "body": b"%PDF-1.4\n%fake\n",
                    "content_type": "application/pdf", "error": ""}
        if url.endswith(".png"):
            return {"ok": True, "status": 200,
                    "body": b"\x89PNG\r\n\x1a\n" + b"0" * 4096,
                    "content_type": "image/png", "error": ""}
        return {"ok": True, "status": 200,
                "body": b"<html><body><p>text</p><figure>"
                        b'<img src="2610.06005v1/fig1.png" alt="demo">'
                        b"<figcaption>Figure 1: demo caption</figcaption></figure></body></html>",
                "content_type": "text/html", "error": ""}

    monkeypatch.setattr(ArxivClient, "download", download)
    result = stack.invoke("fetch_fulltext", {"arxiv_id": aid}, side="ai")
    assert not result["is_error"], result
    assert result["value"]["statuses"]["figures"].startswith("ok")
    images = [f for f in stack.repo.files_of(aid) if f["kind"] == "image"]
    assert len(images) == 1 and images[0]["seq"] == 0
    assert "demo caption" in images[0]["meta"]["caption"]

    view = stack.tools.execute("read_paper", {"arxiv_id": aid})["value"]["paper"]
    image = next(f for f in view["files"] if f["kind"] == "image")
    assert image["exists"] is True
    assert Path(image["path"]).read_bytes()[:4] == b"\x89PNG"

    from paperpilot.web import create_app
    client = TestClient(create_app(stack))
    served = client.get(f"/papers/{aid}/file/image?seq=0")
    assert served.status_code == 200
    assert served.content[:4] == b"\x89PNG"
