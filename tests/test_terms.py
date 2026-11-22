from __future__ import annotations

from fastapi.testclient import TestClient

from paperpilot import db, scoring
from paperpilot.web import create_app


def test_write_card_merges_terms_but_keeps_card_snapshot(stack, paper):
    aid = paper("2610.07001")
    first = stack.invoke("write_card",
                         {"arxiv_id": aid, "tldr": "t", "terms": "里德堡, XY模型"}, side="ai")
    assert not first["is_error"], first
    assert stack.repo.terms_of(aid) == ["XY模型", "里德堡"]

    second = stack.invoke("write_card", {"arxiv_id": aid, "terms": "绝热退场"}, side="ai")
    assert not second["is_error"], second
    assert stack.repo.terms_of(aid) == ["XY模型", "绝热退场", "里德堡"]
    card = stack.repo.card(stack.repo.paper(aid)["id"])
    assert card["terms"] == ["绝热退场"]          # 卡里保留"这次写的快照"
    view = stack.tools.execute("read_paper", {"arxiv_id": aid})["value"]["paper"]
    assert view["terms"] == ["XY模型", "绝热退场", "里德堡"]


def test_tag_paper_adds_and_removes_without_card(stack, paper):
    aid = paper("2610.07002")
    result = stack.invoke("tag_paper", {"arxiv_id": aid, "terms": "里德堡, XY模型"}, side="ai")
    assert not result["is_error"], result
    assert result["value"]["count"] == 2
    assert stack.repo.card(stack.repo.paper(aid)["id"]) is None
    assert stack.repo.terms_of(aid) == ["XY模型", "里德堡"]

    removed = stack.invoke("tag_paper", {"arxiv_id": aid, "remove": "XY模型"}, side="ai")
    assert not removed["is_error"], removed
    assert removed["value"]["removed"] == ["XY模型"]
    assert stack.repo.terms_of(aid) == ["里德堡"]


def test_query_search_and_terms_counts(stack, paper):
    a = paper("2610.07003")
    paper("2610.07004")
    stack.invoke("tag_paper", {"arxiv_id": a, "terms": "里德堡"}, side="ai")

    page = stack.tools.execute("find_papers", {"term": "里德堡"})["value"]
    assert page["total"] == 1
    assert page["papers"][0]["arxiv_id"] == a
    assert "里德堡" in page["papers"][0]["terms"]

    found = stack.tools.execute("find_papers", {"query": "里德堡"})["value"]
    assert any(item["arxiv_id"] == a for item in found["papers"])

    counts = stack.tools.execute("query_terms", {"q": "里德"})["value"]
    assert counts["terms"][0]["term"] == "里德堡"
    assert counts["terms"][0]["papers"] == 1


def test_tagging_makes_profile_stale_and_recompute_uses_terms(stack, paper):
    aid = paper("2610.07005")
    stack.invoke("write_card", {"arxiv_id": aid, "tldr": "t", "terms": "里德堡"}, side="ai")
    stack.invoke("record_signal", {"arxiv_id": aid, "signal": "star"}, side="ai")
    stack.invoke("recompute_weights", {}, side="ai")
    assert "里德堡" in scoring.profile_snapshot(stack.repo, 30.0)["term"]

    stack.invoke("tag_paper", {"arxiv_id": aid, "terms": "XY模型"}, side="ai")
    freshness = scoring.profile_freshness(stack.repo, stack.ctx.settings.signal_weights)
    assert freshness["stale"] is True

    stack.invoke("recompute_weights", {}, side="ai")
    snapshot = scoring.profile_snapshot(stack.repo, 30.0)
    assert "里德堡" in snapshot["term"] and "XY模型" in snapshot["term"]


def test_seed_terms_from_existing_cards(ctx, paper):
    aid = paper("2610.07006")
    ctx.repo.write_card(aid, {"tldr": "t", "terms": ["里德堡", "XY模型"]})
    ctx.repo.conn.execute("DELETE FROM paper_terms")
    ctx.repo.conn.execute("DELETE FROM app_settings WHERE key='terms.seeded'")
    db._seed_terms(ctx.repo.conn)
    ctx.repo.conn.commit()
    assert ctx.repo.terms_of(aid) == ["XY模型", "里德堡"]


def test_web_terms_update(stack, paper):
    aid = paper("2610.07007")
    client = TestClient(create_app(stack))
    posted = client.post(f"/papers/{aid}/terms",
                         data={"add": "里德堡, XY模型", "remove": ""},
                         follow_redirects=False)
    assert posted.status_code == 303
    page = client.get(f"/papers/{aid}")
    assert "里德堡" in page.text and "XY模型" in page.text

    client.post(f"/papers/{aid}/terms", data={"add": "", "remove": "XY模型"},
                follow_redirects=False)
    assert stack.repo.terms_of(aid) == ["里德堡"]
