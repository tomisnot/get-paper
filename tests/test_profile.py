from __future__ import annotations

from paperpilot import db, scoring


def test_reading_profile_reports_stale_and_does_not_rebuild(ctx):
    """**读画像不重算**：只报"旧了"，重算只走显式命令。

    钉三件事：
    1. 记了信号、没手动 `recompute_profile`，读画像不改权重、不写账；
    2. 读数里带 `stale` / `new_signals`，调用方能决定要不要先重算；
    3. 重算后归零；来新信号又变 stale。
    """
    repo = ctx.repo
    paper = repo.upsert_papers([{
        "arxiv_id": "2610.00010", "title": "Neutral atom transport in optical tweezers",
        "authors": ["Alice"],
        "categories": ["quant-ph", "physics.atom-ph", "cond-mat.quant-gas"],
        "primary_category": "quant-ph"}], found_by="test")
    assert paper["new"] == 1
    repo.write_card("2610.00010", {"tldr": "t", "terms": ["neutral atom", "optical tweezer"]})
    repo.record(actor="human", op="signal:star", target="2610.00010", after={})
    repo.record(actor="human", op="signal:view", target="2610.00010", after={})

    before = len(repo.events(limit=10000))
    view = scoring.profile_view(repo, ctx.settings)
    assert view["stale"] is True
    assert view["new_signals"] == 2
    assert len(repo.events(limit=10000)) == before          # 读不写账
    assert scoring.profile_snapshot(repo, ctx.settings.half_life_days)["category"] == {}

    scoring.recompute_profile(repo, ctx.settings.signal_weights)
    view = scoring.profile_view(repo, ctx.settings)
    assert view["stale"] is False and view["new_signals"] == 0

    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    assert snapshot["category"]["quant-ph"]["w"] > 0
    assert "neutral atom" in snapshot["term"]
    assert snapshot["author"]["Alice"]["hits"] == 2

    # 2 条信号（star 0.8 + view 0.3）对分类维的总额 = 主分类 1/2.2 + 副分类各 0.6/2.2
    total = sum(v["w_raw"] for v in snapshot["category"].values())
    assert abs(total - 1.1) < 1e-6
    assert snapshot["category"]["quant-ph"]["w_raw"] > snapshot["category"]["physics.atom-ph"]["w_raw"]

    repo.record(actor="human", op="signal:download", target="2610.00010", after={})
    assert scoring.profile_view(repo, ctx.settings)["stale"] is True


def test_decay_is_read_side(ctx):
    """把时间推到半个半衰期之前，读数应该正好是一半；原始值不动。"""
    repo = ctx.repo
    scoring.set_anchor(repo, dimension="category", key="quant-ph", weight=1.0)
    half_life = ctx.settings.half_life_days
    repo.conn.execute("UPDATE profile_weights SET updated_at=? WHERE key='quant-ph'",
                      (db.days_ago_iso(half_life),))
    repo.conn.commit()
    snapshot = scoring.profile_snapshot(repo, half_life)
    assert 0.49 < snapshot["category"]["quant-ph"]["w"] < 0.51
    assert snapshot["category"]["quant-ph"]["w_raw"] == 1.0


def test_anchor_survives_recompute(ctx):
    repo = ctx.repo
    scoring.set_anchor(repo, dimension="term", key="rydberg", weight=2.0)
    scoring.recompute_profile(repo, ctx.settings.signal_weights)
    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    assert snapshot["term"]["rydberg"]["source"] == "anchor"
    assert snapshot["term"]["rydberg"]["w"] > 1.9


def test_phrase_hit_scores_paper_without_card(ctx, paper):
    """没写卡的论文也要能被"画像里的短语"命中——这是词面维从 0% 到可用的关键。"""
    repo = ctx.repo
    paper("2610.06001", title="Neutral atom transport in optical tweezer arrays")
    scoring.set_anchor(repo, dimension="term", key="optical tweezer array", weight=5.0)
    features = scoring.paper_features(repo.paper("2610.06001"), None)   # 没有卡
    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    value, why = scoring.score(features, snapshot)
    assert value > 0
    assert any("短语" in reason for reason in why)


def test_single_word_keys_are_filtered_by_library_df(ctx, paper):
    """单字词条**能参与**打分，但先在 rank 里按全库文档频率筛一遍。

    `Rydberg` 该留（稀有、有区分力），`quantum` 该走（几乎每篇都有，命中等于加常数）。
    这一条钉的是"筛选发生在 rank 这一层"，而不是原来的"一刀切不许单字"。
    """
    repo = ctx.repo
    paper("2610.06020", title="A quantum device", authors=["Nobody"])
    paper("2610.06021", title="Another quantum thing")
    scoring.set_anchor(repo, dimension="term", key="quantum", weight=9.0)
    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    assert "quantum" not in scoring.single_terms_worth_matching(repo, snapshot)
    ranked = scoring.rank(repo, [repo.paper("2610.06020")],
                          ctx.settings.half_life_days)
    assert not any("短语" in reason for reason in ranked[0]["why"])


def test_category_is_a_prior_not_a_score(ctx, paper):
    """分类**只做领域先验**：命中头号分类本身拿不到分，只是不打折。

    为什么这么改：抓取阶段已经按 top-N 领域筛过一遍，而且候选池里几乎人人命中分类
    （实测 share 覆盖 100%、均值 0.77），把它算进加权和就是给全池加常数底。
    现在"在关注领域里但没有具体证据"只拿到 BASE，"命中短语"才显著更高。
    """
    repo = ctx.repo
    paper("2610.06030", categories=["quant-ph"], title="A quantum device")
    paper("2610.06031", categories=["quant-ph"], title="Neutral atom transport in tweezers")
    scoring.set_anchor(repo, dimension="category", key="quant-ph", weight=10.0)
    for index in range(5):
        scoring.set_anchor(repo, dimension="category", key=f"other-{index}", weight=1.0)
    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    value, why = scoring.score(scoring.paper_features(repo.paper("2610.06030"), None),
                               snapshot)
    assert abs(value - scoring.BASE) < 1e-6          # 只有分类：不白送分，留底分
    assert not any("分类 quant-ph（权重" in reason for reason in why)

    scoring.set_anchor(repo, dimension="term", key="neutral atom transport", weight=5.0)
    snapshot = scoring.profile_snapshot(repo, ctx.settings.half_life_days)
    hit, why2 = scoring.score(scoring.paper_features(repo.paper("2610.06031"), None),
                              snapshot)
    assert hit > 3 * value                           # 命中短语明显高于只有领域
    assert any("短语" in reason for reason in why2)