"""兴趣画像：特征、权重、衰减、打分。

口径（docs/设计-总纲.md §7）：
- **信号是账本，权重是推导物**：`recompute` 从事件流重放，任何时候都能重建；
- 衰减是读时的，历史不动；
- 权重只用于排序，不参与"要不要抓"。
"""

from __future__ import annotations

import re
from collections import defaultdict

from . import db
from .repo import Repo, decayed

#: 三个维度的贡献占比。词面提权到 0.40：它是**意图**，分类只是**领域**。
#: 只有三个旋钮，别再加——机制一多，出问题就不知道是哪一条。
#: 三维**不是同一种东西**，所以不按同一个加法处理（实测：分类 share 覆盖率 100%、
#: 均值 0.77，而作者只有 2% 命中 —— 相等的 α 在概率上根本不对等）。
#:   · 分类 = **领域先验**：抓取阶段已经按 top-N 领域筛过，再进加法就是把同一个信号算两遍；
#:   · 词面 = **具体证据**；作者 = **稀有强证据**（命中率 2%，命中就算数）。
CAT_PRIOR_FLOOR = 0.60     # 领域完全不沾画像 ⇒ 总分打 6 折
BASE = 0.15                # 只在我关注领域里、但没有任何词面/作者证据时的底分
TERM_W = 0.85
AUTHOR_W = 0.15

#: 单字词条的全库文档频率上限：超过它说明这词在几乎每篇摘要里都出现，命中等于加常数。
SINGLE_TERM_MAX_DF = 0.08

_STOP = {
    "with", "from", "that", "this", "into", "using", "based", "toward", "towards",
    "under", "over", "between", "through", "their", "these", "those", "which",
    "quantum", "via", "for", "and", "the", "are", "can", "new", "two", "one",
    "high", "low", "large", "small", "novel", "efficient", "toward", "study",
    "using", "towards", "its", "has", "have", "not", "but", "all", "any",
}

#: **泛词黑名单**：单字键里这些词在所有论文里都出现，进画像等于给全库加同一个常数。
#: 只对**单词**生效（`optical tweezer array` 这种短语一律放行）。
#: 判据是"它能不能区分两篇论文"，不是"它重不重要"。
_GENERIC = {
    "model", "models", "theory", "theories", "system", "systems", "method",
    "methods", "approach", "approaches", "result", "results", "property",
    "properties", "simulation", "simulations", "study", "studies", "analysis",
    "measurement", "measurements", "experiment", "experiments", "scheme",
    "schemes", "protocol", "protocols", "framework", "frameworks", "effect",
    "effects", "physics", "paper", "work", "data", "state", "states",
    "light", "spatial", "atom", "atoms", "array", "arrays", "field", "fields",
    "control", "design", "device", "devices", "phase", "phases", "structure",
    "structures", "interaction", "interactions", "dynamic", "dynamics",
    # 卡片散句里的口水：它们不是兴趣，是写卡时的用词（实测这些词在库里到处出现，
    # 命中一次就等于给全库加同一个常数）。清单宁短勿长，df 兜底在下面。
    "area", "community", "decade", "execution", "fact", "gate", "hardware",
    "noise", "practical", "reconfigurable", "review", "transformer",
    "chemistry", "physics",
}
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-]{3,}")


def is_generic_term(key: str) -> bool:
    """单字泛词（`model` / `light` / `quantum`…）——不进画像，也不参与短语命中。

    两张表一起查：`_STOP`（虚词与无区分力的词）与 `_GENERIC`（领域泛词）。
    分开只是为了可读，判据是同一条：**它能不能区分两篇论文**。
    """
    words = str(key or "").lower().split()
    if len(words) != 1:
        return False
    word = words[0]
    return word in _STOP or word in _GENERIC or word.rstrip("s") in _GENERIC


def title_words(title: str) -> list[str]:
    out: list[str] = []
    for word in _WORD_RE.findall(title or ""):
        low = word.lower()
        if low in _STOP:
            continue
        if low not in out:
            out.append(low)
    return out[:12]


def paper_features(paper: dict, card: dict | None = None,
                   terms: list[str] | None = None) -> dict:
    """一篇论文的特征。

    - `category` / `primary`：精确匹配 + **主/副区分**（主分类比顺带挂的副分类重要）；
    - `term`：**只取卡里的语义关键词**，且**滤掉单字泛词**（`model`/`light`/`array`…）——
      泛词在每篇里都出现，进画像等于给全库加常数，只会稀释真信号；
    - `text` / `title`：给打分时的**短语命中**用（纯代码，零 AI 成本）——
      没写卡的论文也能被"画像里的短语"命中，不再恒为 0。
    """
    categories = [c for c in (paper.get("categories") or []) if c]
    primary = paper.get("primary_category") or ""
    if primary and primary not in categories:
        categories.append(primary)
    if terms is None:                       # 没单独给就退回卡里的快照（旧调用不变）
        terms = (card or {}).get("terms") or []
    terms = [t.get("canonical") if isinstance(t, dict) else str(t) for t in terms]
    terms = [t for t in terms if t and not is_generic_term(t)]
    title = paper.get("title") or ""
    abstract = paper.get("abstract") or ""
    return {
        "category": categories,
        "primary": primary,
        "term": list(dict.fromkeys(terms)),
        "author": [a for a in (paper.get("authors") or []) if a],
        "title": title,
        "text": _norm_text(f"{title} {abstract}"),
    }


def profile_snapshot(repo: Repo, half_life_days: float, *,
                     now_iso: str | None = None) -> dict[str, dict]:
    """{维度: {键: {w, w_raw, hits, source}}}，`w` 是衰减后读数。"""
    snap: dict[str, dict] = {"category": {}, "term": {}, "author": {}}
    rows = repo.conn.execute("SELECT * FROM profile_weights").fetchall()
    for row in rows:
        kind = row["kind"]
        if kind not in snap:
            continue
        raw = float(row["w"])
        snap[kind][row["key"]] = {
            "w": decayed(raw, row["updated_at"], half_life_days, now_iso=now_iso),
            "w_raw": raw,
            "hits": int(row["hits"]),
            "source": row["source"],
        }
    return snap


def _max_weight(snapshot_dim: dict) -> float:
    """该维的最大正权重——归一化用**最大值**而不是总和。

    为什么换：除以总和时，一篇论文命中 1~3 个键除以几十上百个键，贡献被摊薄成常数
    （实测 25 条候选的分 0.157~0.353，why 清一色"分类 quant-ph +33%"）。
    除以最大值则是"你命中的最强键有强"——命中头号兴趣就是满分，符合直觉。
    """
    positive = [v["w"] for v in snapshot_dim.values() if v["w"] > 0]
    return max(1e-9, max(positive)) if positive else 1e-9


def _phrase_factor(key: str) -> float:
    """短语越长越可信：3 词及以上算满，2 词七折，单词四折。

    没有这一步，`array`/`atom` 这类泛词在摘要里到处命中，会把词面维灌成噪音。
    """
    words = len(str(key).split())
    if words >= 3:
        return 1.0
    return 0.7 if words == 2 else 0.4


def _norm_text(text: str) -> str:
    """短语匹配用的轻规范化：小写、连字符/斜线当空格、压空白。"""
    return re.sub(r"\s+", " ", (text or "").lower().replace("-", " ").replace("/", " ")).strip()


def score(features: dict, snapshot: dict[str, dict]) -> tuple[float, list[str]]:
    """返回 (0~1 分数, 理由列表)。

    **三个维度不是同一种东西**，所以不按同一个加法处理：

    - **分类＝领域先验**（乘性折扣）。抓取阶段已经按 top-N 领域筛过一遍，再进加权和就是
      把同一个信号算两遍；而且候选池里几乎人人命中（实测 share 覆盖 100%、均值 0.77），
      那样它占掉的每一分都是常数底。这里改成：不沾边打 6 折，沾边也不白送分。
    - **词面＝具体证据**。画像里的短语去扫标题+摘要（纯代码、零 AI 成本），命中才加分；
      同一个短语出现在标题里比埋在摘要里更强。单词词条也参与，但**由调用方先按全库
      文档频率筛掉泛词**（见 `single_terms_worth_matching`）。
    - **作者＝稀有强证据**。命中率只有 2%，一旦命中就该算数。

    分数 = 领域先验 × (底分 + 词面/作者证据)。底分 `BASE` 是"只在我关注的领域里、
    但没有任何具体证据"——不是 0（同领域仍是弱证据），但远低于命中短语。
    """
    reasons: list[tuple[float, str]] = []

    # ---- 分类：先验（不直接进分） ----
    prior = CAT_PRIOR_FLOOR
    dim = snapshot.get("category") or {}
    if dim:
        # 主分类满权、副分类六折：投稿主分类才说明"这篇属于哪个领域"，
        # 顺带挂的 cross-list 分类只是"也沾一点"。
        primary = features.get("primary") or ""
        hits = [(k, dim[k]["w"] * (1.0 if k == primary else 0.6))
                for k in features.get("category") or []
                if k in dim and dim[k]["w"] > 0]
        if hits:
            hits.sort(key=lambda kv: -kv[1])
            share = min(1.0, sum(w for _, w in hits) / _max_weight(dim))
            prior += (1.0 - CAT_PRIOR_FLOOR) * share
            key, weight = hits[0]
            if prior < 0.995:
                reasons.append((0.0, f"领域先验 ×{prior:.2f}（分类 {key} 权重 {weight:.1f}）"))
    prior = min(1.0, max(CAT_PRIOR_FLOOR, prior))

    # ---- 词面：画像里的短语 × 这篇的文字 ----
    evidence = 0.0                      # 0~1，词面 + 作者，加权后
    dim = snapshot.get("term") or {}
    text = features.get("text") or ""
    title_text = _norm_text(features.get("title", ""))
    if dim and text:
        ceiling = max((v["w"] * _phrase_factor(k) for k, v in dim.items() if v["w"] > 0),
                      default=0.0)
        hits: list[tuple[str, float, int, bool]] = []
        for key, value in dim.items():
            if value["w"] <= 0:
                continue
            needle = _norm_text(key)
            if not needle or needle not in text:
                continue
            in_title = needle in title_text
            # 同一个短语，写进标题比埋在摘要里更能说明"这篇就是讲这个"
            weight = value["w"] * _phrase_factor(key) * (1.0 if in_title else 0.6)
            hits.append((key, weight, len(needle.split()), in_title))
        if hits:
            hits.sort(key=lambda item: -item[1])
            share = min(1.0, sum(weight for _, weight, _, _ in hits) / max(1e-9, ceiling))
            evidence += TERM_W * share
            key, weight, words, in_title = hits[0]
            reasons.append(((1.0 - BASE) * TERM_W * share * prior,
                            f"短语「{key}」命中{'标题' if in_title else '摘要'}"
                            f"（{words} 词，权重 {weight:.1f}）"))

    # ---- 作者 ----
    dim = snapshot.get("author") or {}
    if dim:
        hits = [(k, dim[k]["w"]) for k in features.get("author") or []
                if k in dim and dim[k]["w"] > 0]
        if hits:
            hits.sort(key=lambda kv: -kv[1])
            share = min(1.0, sum(w for _, w in hits) / _max_weight(dim))
            evidence += AUTHOR_W * share
            key, weight = hits[0]
            reasons.append(((1.0 - BASE) * AUTHOR_W * share * prior,
                            f"作者 {key}（权重 {weight:.1f}）"))

    total = prior * (BASE + (1.0 - BASE) * min(1.0, evidence))
    reasons.sort(key=lambda item: -item[0])
    return round(min(1.0, max(0.0, total)), 4), [text for _, text in reasons[:4]]


#: 全库文档频率的缓存：{(画像版本, 库大小): 可用的单字词条集合}
_SINGLE_TERM_CACHE: dict[tuple[int, int], frozenset[str]] = {}


def single_terms_worth_matching(repo: Repo, snapshot: dict[str, dict], *,
                                max_df: float = SINGLE_TERM_MAX_DF) -> frozenset[str]:
    """单字词条里**值得当证据用**的那些（多词短语一律保留，不在这里筛）。

    卡片会学出 `Rydberg`/`QCD`/`kagome`（好用），也会学出 `area`/`fact`/`decade`
    （垃圾）——命中后者等于给全库加同一个常数。判据只有一条：**全库文档频率**，
    超过 `max_df` 的单字词不用。

    用全库而不是候选池：这样同一篇论文在任何窗口里得分都一样（分数不随查询漂）。
    """
    single = [k for k, v in (snapshot.get("term") or {}).items()
              if v["w"] > 0 and len(_norm_text(k).split()) < 2]
    if not single:
        return frozenset()
    key = (repo.last_signal_seq(), repo.count_papers())
    cached = _SINGLE_TERM_CACHE.get(key)
    if cached is not None:
        return cached
    papers = repo.recent(days=3650, limit=50000)
    texts = [_norm_text(f"{p.get('title') or ''} {p.get('abstract') or ''}") for p in papers]
    total = max(1, len(texts))
    allowed = set()
    for needle_src in single:
        if is_generic_term(needle_src):          # 泛词表先拦一道（语义垃圾在这里走）
            continue
        needle = _norm_text(needle_src)
        df = sum(1 for text in texts if needle in text)
        if df <= max_df * total:                 # df 兜底（表没列到、但一样泛滥的词）
            allowed.add(needle_src)
    result = frozenset(allowed)
    _SINGLE_TERM_CACHE[key] = result
    return result


def rank(repo: Repo, papers: list[dict], half_life_days: float) -> list[dict]:
    """给一批论文打分并降序。返回 [{paper, score, why}]。"""
    snapshot = profile_snapshot(repo, half_life_days)
    allowed = single_terms_worth_matching(repo, snapshot)
    snapshot["term"] = {
        key: value for key, value in (snapshot.get("term") or {}).items()
        if len(_norm_text(key).split()) >= 2 or key in allowed}
    terms = repo.terms_map([p["arxiv_id"] for p in papers])
    out = []
    for paper in papers:
        features = paper_features(paper, terms=terms.get(paper["arxiv_id"], []))
        value, why = score(features, snapshot)
        out.append({"paper": paper, "score": value, "why": why})
    out.sort(key=lambda item: (-item["score"], item["paper"]["arxiv_id"]))
    return out


def _profile_basis(repo: Repo, signal_weights: dict[str, float]) -> str:
    """画像输入的口径指纹：权重 + 被信号命中论文的元数据/分类/**关键词**。

    关键词从 paper_terms 来（不是卡里那份快照）——否则任务中补一个词不会让画像变脏。
    """
    import hashlib
    rows = repo.conn.execute(
        "SELECT p.arxiv_id,p.title,p.authors,p.categories,p.primary_category"
        " FROM papers p WHERE p.arxiv_id IN "
        "(SELECT target FROM events WHERE op LIKE 'signal:%') ORDER BY p.arxiv_id").fetchall()
    term_rows = repo.conn.execute(
        "SELECT p.arxiv_id, t.term FROM paper_terms t JOIN papers p ON p.id=t.paper_id"
        " WHERE p.arxiv_id IN (SELECT target FROM events WHERE op LIKE 'signal:%')"
        " ORDER BY p.arxiv_id, t.term").fetchall()
    terms: dict[str, list[str]] = {}
    for row in term_rows:
        terms.setdefault(row["arxiv_id"], []).append(row["term"])
    features = [dict(row) | {"terms": terms.get(row["arxiv_id"], [])} for row in rows]
    return hashlib.sha256(db.dumps({"weights": signal_weights,
                                   "features": features}).encode()).hexdigest()


def _profile_transaction(fn):
    from functools import wraps
    @wraps(fn)
    def wrapped(repo, *args, **kwargs):
        with repo.conn.transaction():
            return fn(repo, *args, **kwargs)
    return wrapped


@_profile_transaction
def recompute_profile(repo: Repo, signal_weights: dict[str, float]) -> dict:
    """从事件流全量重建权重。锚点（source='anchor'）不动。"""
    weights: dict[tuple[str, str], float] = defaultdict(float)
    hits: dict[tuple[str, str], int] = defaultdict(int)
    last_ts: dict[tuple[str, str], str] = {}
    missing: list[str] = []
    signals = repo.signal_events()

    def _bump(slot: tuple[str, str], delta: float, ts: str) -> None:
        weights[slot] += delta
        hits[slot] += 1
        if ts > last_ts.get(slot, ""):
            last_ts[slot] = ts

    for signal in signals:
        weight = float(signal_weights.get(signal["signal"], 0.0))
        if weight == 0.0:
            continue
        paper = repo.paper(signal["target"])
        if paper is None:
            missing.append(signal["target"])
            continue
        features = paper_features(paper, terms=repo.terms_of(paper["arxiv_id"]))
        # 特征不是等价的：主分类说明"这篇属于哪个领域"，副分类只是"也沾一点"，
        # 作者是品味（噪声更大）。三档系数，与打分侧的假设保持一致。
        # ⚠ 但**一篇论文对分类维的总投放必须恒等于 weight**：挂 4 个分类的论文原来白拿
        # 1.0 + 0.6×3 = 2.8 倍（实测：一篇 Dirac spin liquid 同时把 str-el / quant-gas /
        # quant-ph / mes-hall 各抬一笔，等于"分类标得越多越占便宜"）。这里按系数归一化
        # 分摊——形状（主 > 副）不变，总量不变。
        primary = features.get("primary") or ""
        coefs = {key: (1.0 if key == primary else 0.6) for key in features["category"]}
        spread = sum(coefs.values()) or 1.0
        for key, coef in coefs.items():
            _bump(("category", key), weight * coef / spread, signal["ts"])
        for key in features["term"]:
            _bump(("term", key), weight, signal["ts"])
        for key in features["author"]:
            _bump(("author", key), weight * 0.8, signal["ts"])

    now = db.now_iso()
    repo.conn.execute("DELETE FROM profile_weights WHERE source != 'anchor'")
    for (dim, key), value in weights.items():
        repo.conn.execute(
            "INSERT INTO profile_weights (kind, key, w, source, hits, updated_at)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(kind, key) DO UPDATE SET"
            " w=excluded.w, hits=excluded.hits, updated_at=excluded.updated_at"
            " WHERE profile_weights.source != 'anchor'",
            (dim, key, value, "behavior", hits[(dim, key)], last_ts.get((dim, key), now)))
    repo.conn.commit()
    # 记下"这本账已经重放到第几条"：读侧据此判断新旧（见 profile_freshness）
    repo.set_setting("profile.built_seq", str(signals[-1]["seq"] if signals else 0))
    basis = _profile_basis(repo, signal_weights)
    repo.set_setting("profile.input_basis", basis)
    repo.record(op="profile.rebuilt", actor="software:profile", role="derived",
                after={"built_seq": signals[-1]["seq"] if signals else 0,
                       "first_signal_seq": signals[0]["seq"] if signals else 0,
                       "signal_count": len(signals), "signal_weights": dict(signal_weights),
                       "input_basis": basis, "keys": len(weights)})
    return {"signals": len(signals), "keys": len(weights),
            "missing_papers": sorted(set(missing))}


def profile_freshness(repo: Repo, signal_weights: dict[str, float]) -> dict:
    """画像缓存是否落后于账本——**只读，不重算**。

    读面（画像池、排序、采样）用这份读数告诉调用方"现在这些数是不是最新"：
    `new_signals` 是上次重建之后新增的信号条数，`basis_matches` 是特征/权重口径是否
    变过（换权重、重写被信号命中的卡都会让它变）。要新数就显式调 `recompute_weights`。
    """
    built = int(repo.setting("profile.built_seq", "0") or 0)
    latest = repo.last_signal_seq()
    new_signals = int(repo.conn.execute(
        "SELECT COUNT(*) AS c FROM events WHERE op LIKE 'signal:%' AND seq > ?",
        (built,)).fetchone()["c"])
    basis_matches = repo.setting("profile.input_basis", "") == _profile_basis(
        repo, signal_weights)
    stale = new_signals > 0 or (built > 0 and not basis_matches)
    return {"built_seq": built, "latest_signal_seq": latest,
            "new_signals": new_signals, "basis_matches": basis_matches, "stale": stale}


def set_anchor(repo: Repo, *, dimension: str, key: str, weight: float) -> None:
    if dimension not in ("category", "term", "author"):
        raise ValueError(f"未知维度 {dimension!r}")
    repo.conn.execute(
        "INSERT INTO profile_weights (kind, key, w, source, hits, updated_at)"
        " VALUES (?,?,?,?,0,?) ON CONFLICT(kind, key) DO UPDATE SET"
        " w=excluded.w, source='anchor', updated_at=excluded.updated_at",
        (dimension, key, float(weight), "anchor", db.now_iso()))
    repo.conn.commit()


def remove_anchor(repo: Repo, *, dimension: str, key: str) -> bool:
    cur = repo.conn.execute(
        "DELETE FROM profile_weights WHERE kind=? AND key=? AND source='anchor'",
        (dimension, key))
    repo.conn.commit()
    return cur.rowcount > 0


def profile_view(repo: Repo, settings, *, top: int = 12) -> dict:
    """画像池页要的东西：三维 top（带条形图百分比）、锚点、来源计数、熵。

    `pct` 是**该维内相对最大值**的百分比（不是占全部权重的比例）——条形图要看的是
    "这一维里谁比谁强多少"，跨维比长度没有意义（作者维的总量天然比分类维大得多）。
    """
    snap = profile_snapshot(repo, settings.half_life_days)
    view: dict = {"dimensions": {}, "entropy": {}, "anchors": [],
                  "keys_total": {}, "half_life_days": settings.half_life_days,
                  **profile_freshness(repo, settings.signal_weights)}
    for dim, entries in snap.items():
        positive = [(k, v) for k, v in entries.items() if v["w"] > 0]
        positive.sort(key=lambda kv: -kv[1]["w"])
        ceiling = positive[0][1]["w"] if positive else 0.0
        rows = []
        for key, value in positive[:top]:
            rows.append({"key": key, "w": round(value["w"], 4),
                         "w_raw": round(value["w_raw"], 4), "hits": value["hits"],
                         "source": value["source"],
                         "pct": round(100.0 * value["w"] / ceiling, 1) if ceiling else 0.0})
        view["dimensions"][dim] = rows
        view["keys_total"][dim] = len(positive)
        total = sum(value["w"] for _, value in positive)
        if total > 0:
            import math
            entropy = -sum((v["w"] / total) * math.log(v["w"] / total)
                           for _, v in positive)
            view["entropy"][dim] = round(entropy, 3)
        else:
            view["entropy"][dim] = 0.0
    view["keys_sum"] = sum(view["keys_total"].values())
    rows = repo.conn.execute(
        "SELECT kind, key, w FROM profile_weights WHERE source='anchor'"
        " ORDER BY kind, key").fetchall()
    view["anchors"] = [{"dimension": r["kind"], "key": r["key"], "w": round(float(r["w"]), 4)}
                       for r in rows]
    counts = repo.conn.execute(
        "SELECT source, COUNT(*) c FROM profile_weights GROUP BY source").fetchall()
    # ⚠ 这数的是**权重键按来源分组**，不是信号条数（信号条数看 signal_counts）。
    # 原来叫 signals，读起来像"有 495 条信号"，实测把人骗过一次。
    view["key_sources"] = {r["source"]: r["c"] for r in counts}
    view["signal_counts"] = {
        r["op"].split(":", 1)[1]: r["c"] for r in repo.conn.execute(
            "SELECT op, COUNT(*) c FROM events WHERE op LIKE 'signal:%' GROUP BY op").fetchall()}
    return view
