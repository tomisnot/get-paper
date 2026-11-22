from __future__ import annotations

from paperpilot import scoring


def test_alias_merges_existing_and_future_terms(stack, paper):
    a = paper("2610.08001")
    b = paper("2610.08002")
    stack.invoke("tag_paper", {"arxiv_id": a, "terms": "Rydberg"}, side="ai")
    stack.invoke("tag_paper", {"arxiv_id": b, "terms": "里德堡"}, side="ai")

    result = stack.invoke("alias_term", {"canonical": "里德堡", "aliases": "Rydberg"}, side="ai")
    assert not result["is_error"], result
    assert result["value"]["moved"] == 1
    assert stack.repo.terms_of(a) == ["里德堡"]
    assert stack.repo.terms_of(b) == ["里德堡"]

    c = paper("2610.08003")
    stack.invoke("tag_paper", {"arxiv_id": c, "terms": "Rydberg"}, side="ai")
    assert stack.repo.terms_of(c) == ["里德堡"]

    page = stack.tools.execute("find_papers", {"term": "Rydberg"})["value"]
    assert page["total"] == 3

    counts = stack.tools.execute("query_terms", {"q": "里德"})["value"]
    assert counts["terms"][0]["aliases"] == ["Rydberg"]


def test_card_method_is_searchable(stack, paper):
    aid = paper("2610.08004")
    stack.invoke("write_card", {"arxiv_id": aid, "tldr": "t",
                                "method": "adiabatic rampdown quuxprotocol"}, side="ai")
    found = stack.tools.execute("find_papers", {"query": "quuxprotocol"})["value"]
    assert found["count"] == 1
    assert found["papers"][0]["arxiv_id"] == aid

    none = stack.tools.execute("find_papers",
                               {"query": "quuxprotocol", "term": "不存在"})["value"]
    assert none["count"] == 0


def test_profile_uses_canonical_not_alias(stack, paper):
    aid = paper("2610.08005")
    stack.invoke("alias_term", {"canonical": "里德堡", "aliases": "Rydberg"}, side="ai")
    stack.invoke("tag_paper", {"arxiv_id": aid, "terms": "Rydberg"}, side="ai")
    stack.invoke("record_signal", {"arxiv_id": aid, "signal": "star"}, side="ai")
    stack.invoke("recompute_weights", {}, side="ai")
    snapshot = scoring.profile_snapshot(stack.repo, 30.0)
    assert "里德堡" in snapshot["term"]
    assert "Rydberg" not in snapshot["term"]
