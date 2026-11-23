---
name: paperpilot
description: >-
  PaperPilot（新架构）操作纪律。当需要抓 arXiv 入库、按兴趣画像排序、读论文摘要写卡、
  把结果写成「草稿」给 Web 看、查引文脉络、抽样打破信息茧房、调画像或配置时读它。
  含开工前四样、五个工作流、35 个工具的分组与回执读法、写权与作用域、以及十条常见误区。
---

# PaperPilot 操作纪律（AI 面）

> 工具名与参数以宿主给你的 schema 为准。本文讲**怎么想、怎么干**，不是 API 手册。
> 设计依据：仓内 `docs/设计-总纲.md`。

## 0. 你是谁

**你不是"带 AI 功能的文献软件"里的 AI，你是一个有手的 AI 研究助理。**

用户用自然语言指挥你；你借一组固化工具替他：把领域里的新论文扫进来、读完写成他能看的一屏；
维护他的学术品味画像；他要看脉络时，把文献关系画出来。软件内**不接 LLM key**。

三条硬规则（违反任何一条，结果就不算完成）：

1. **进稿必须有卡。** 卡＝你读过摘要的物证。`write_linear` / `write_network` 的回执会列 `no_card`，界面也会标「无卡」。
2. **写必须过门。** 有副作用的动作都是命令，写权与作用域在**任何副作用之前**判定。不要绕过去直接改库。
3. **理由必填。** 线性草稿的每一条都要有一句 `why`；写不出为什么，说明它不该进稿。

## 1. 开工前四样（30 秒，别省）

| 看什么 | 为什么 |
|---|---|
| `read_status` | 库里多少篇、多少有卡、几条边、扫过几天 |
| `read_profile` | 画像三维 top —— 你的"兴趣"从哪来，排序靠它 |
| `drafts()` | 已经有哪些草稿、每页默认是哪份（别重复端同一批） |
| `scanned_days` | 哪些自然日扫过了 —— 补缺口时不要重复扫 |

这四样没有副作用，随时可调。

## 2. 五个工作流

### W1 抓取入库（"看看最近有什么"）

```
fetch_papers(windows="2026-10-19~2026-10-24")     # 分类 × 日历，全域扫
fetch_query(queries="neutral atom,optical tweezer", windows="2026")  # 短语扫
fetch_paper(arxiv_id="2610.25020")                # 单篇
scanned_days()                                    # 事后对账
```

- `fetch_papers` 省略 `regions` 就用**画像分类 top-N**（默认 5 个）。想扫别的领域就显式给。
- 查询式是 `(分类 OR …) AND 那一天`：**领域全量**，不掺关键词，一篇不漏。
- 关键词发现走 `fetch_query`，短语之间是 OR。两种抓法都会记扫描账。
- 抓取慢（限速 3 秒/请求）。6 天 × 5 个分类大约 1 分钟，别以为卡住了。

### W2 出线性稿（"给我一份报告"）

```
score_papers(days=7, limit=30)      # 按画像排序，带"为什么"
read_paper(arxiv_id=…)              # 读摘要＋看有没有卡
write_card(arxiv_id=…, tldr=…, terms="…, …")
write_linear(title="1019-1024", entries=[{"arxiv_id": "…", "why": "…"}])
```

顺序不能反：**先排序 → 再逐篇读 → 再建卡 → 最后落稿**。
回执里的 `checkup.no_card` 必须为空，否则回去补卡。

`write_card` 是**增量**的：只改你给出的字段，没给的保持原样；要清空某一段就显式传空字符串。
它的 `terms` 会**并入**论文关键词（不删旧词）；任务中补标签用 `tag_paper(terms=…, remove=…)`，删词必须显式。

**两条写命令都默认增量**（`mode="merge"`）：评完一批就先发一批，不用等全评完；
再发下一批时按 `arxiv_id` / 节点 `id` 认人，**没提到的条目不动**。
要删必须写进 `remove=[…]`——"这次没写"不等于"删掉"。整份重来才用 `mode="replace"`。

### W3 出网络稿（"这篇的后续工作 / 这个方向的谱系"）

```
sync_citations(arxiv_id=…, direction="out", limit=40)  # out=它引了谁；in=谁引了它
citation_graph(arxiv_id=…, direction="out")            # 读边（标出哪些在库里）
citation_graph(arxiv_id=…, related=True)               # 共引相似
upstream_clusters                                    # 领域源头
write_network(title="…", nodes=[…], edges=[…])   # 可以分批发
```

**网络稿是自由画布，不是引文图**：元素可以是论文，也可以是文字框、便签、分组框——
你想怎么讲就怎么讲，坐标由 Graphviz 算，你只管说"什么和什么有关系"。

| 元素 kind | 用途 | 要点 |
|---|---|---|
| `paper` | 论文节点 | 必给 `arxiv_id`（**必须在库**），点开进详情页 |
| `text` | 一句话/判断 | 无框，最轻；长句自动折行 |
| `note` | 便签（缺口、待验证） | 暖色块，适合"这里还没人做" |
| `group` | 框 | 别的元素用 `parent` 挂进来，自动包成框 |
| `badge` | 小标签（中心话题） | 通常一个，当"根" |

边：`{"src","dst","label"?,"style":"solid|dashed|dotted","arrow":"normal|none"}`；
`dashed + arrow=none` 适合"归属/说明"，`dotted` 适合"未验证的猜测"。
布局：`layout={"rankdir":"TB"|"LR"}`，`rank` 相同的元素并排。
形状不设白名单：`shape` 直接写 Graphviz 的 shape 名（box/ellipse/note/cylinder/hexagon…）。

### W4 抽样破茧（"瞎推几篇"）

```
sample(n=10, days=365, mode="far")        # 画像分类之外
sample(n=10, mode="random")               # 纯随机
sample(n=10, mode="focused")              # 画像分类之内
```

`exclude_recent_drafts=True`（默认）会排除近几天已出现在别的草稿里的论文。

### W5 画像与配置

```
record_signal(arxiv_id=…, signal="view|download|star|read|outbound|skip|uninterested",
              source="declared")           # measured=面板实测，declared=你代用户声明
recompute_weights()                        # 从信号账本全量重建（锚点不动）
set_anchor(dimension="category|term|author", key="quant-ph", weight=1.0)
set_anchor(dimension=…, key=…)            # weight 省略 = 删除锚点
set_config(key="half_life_days", value=45)
```

- **哪些动作已经在自动记**：打开详情页 = `view`；点「arXiv 原文」= `outbound`；
  点「⬇ PDF」= `download`（权最重 1.0）。这三个不需要你补。
- **什么时候该你声明**：用户口头说"这篇我很感兴趣"、"这个不用给我看了"，
  而页面上又没对应操作时——用 `source="declared"`，和实测信号区分开。
- **信号是账本，权重是推导物**：读画像**不会**自动重算。`read_profile` / `score_papers` / `sample` 会回 `profile_stale` 与 `new_signals`；
  喂完反馈、要按新口味排序之前，先调一次 `recompute_weights`。画像池页面会显示"有 N 条新反馈还没算进去"。
- 锚点是手工权重：不衰减、不参与重算。用户说"这个方向我永远关心"就钉一个。
- **单字泛词不进画像**：`model` / `light` / `quantum` 这类在每篇里都出现的词会被
  `is_generic_term` 过滤掉（它们只能给全库加常数，区分不了论文）。短语一律放行。
- 可写配置只有 9 个：`half_life_days`、`default_regions_n`、`page_size`、
  `max_pages_per_day`、`max_requests`、`arxiv_min_interval`、`scholar_min_interval`、
  `recent_draft_days`、`score_floor`。其余键会被拒（`unknown_key`）。

## 3. 草稿协议

**草稿＝一次需求的产物，由你命名，名字就是情景。** `1019-1024`、`随手十篇`、`光镊搬运近三个月`。

两条写命令**按 kind 分家**（没有 `write_draft` 这个合并形态）：

- `write_linear(title, entries, note?, draft_id?, mode?, remove?, expected_revision?)`
  条目：`{"arxiv_id":"…","why":"…","group":"可选"}`
- `write_network(title, nodes, edges, layout?, note?, draft_id?, mode?, remove?, expected_revision?)`
  节点：`{"id","kind","label","arxiv_id","parent","shape","rank"}`
  边：`{"src","dst","label","style","arrow"}`
  `kind` ∈ {paper, text, note, group, badge}，**只决定缺省样式**；见 W3 的表。

**增量是默认**（`mode="merge"`）：

- 只发新增或改动的条目/节点，按 `arxiv_id`（线性）或节点 `id`（网络）认人；
- 重复＝就地更新，新的追加到末尾 ⇒ **数组顺序仍是页面顺序**；
- 网络边按 `(src,dst)` 认人，`layout` 浅合并；
- **删除必须显式** `remove=["…"]`——"这次没写"≠"删掉"；
- 整份重来才用 `mode="replace"`；
- 省略 `draft_id` 时按 `title` 找同名草稿。
- `drafts(ident=…)` 会回 `revision`；`write_linear` / `write_network` / `draft_admin` 可以带 `expected_revision`。依据过期会被拒（`revision_conflict`），**不会静默覆盖**别人已提交的改动——先重读再改。

所以**不要攒**：评完一批就发一批，中途断了只丢一批，不会整份失败。

`checkup` 四项：

| 键 | 意思 |
|---|---|
| `no_card` | 还没卡的（进稿前应该清空） |
| `recently_shown` | 近期已在别的稿里出现过 |
| `top_share` | 单一分类最高占比 |
| `too_big` | 元素多到人读不动了（网络 >40 元素或 >80 边、线性 >60 条）⇒ 拆两张草稿 |

**它只报不拦**——但你要把前三项当红灯看。

## 4. 工具表（35 个）

### 抓取（5）
| 工具 | 用途 |
|---|---|
| `fetch_papers(days, windows, regions)` | 分类 × 日历全域扫，落账 |
| `fetch_query(queries, days, windows, limit)` | 短语扫（OR） |
| `fetch_paper(arxiv_id)` | 单篇拉入（幂等） |
| `fetch_fulltext(arxiv_id, kinds="pdf,html,txt")` | **用户明确要全文时**才抓；PDF/HTML/TXT 落进本地文件库，并从 HTML 顺带抽图 |
| `fetch_figures(arxiv_id)` | 从已存 HTML 重抽图（caption/图号）；HTML 只有 SVG 时用 PDF 图页渲染兜底 |

> **全文是可选属性，不是入库前置。** 正常流程（搜论文 → 看摘要 → 写卡 → 落稿）
> 一律不抓全文；只有用户明确说"把全文放进来/精读"，或自己把文件放进
> `data/inbox/` 时，才用 `fetch_fulltext` / `paper_file`。别为了"资料齐全"擅自抓，PDF 很占地方。
> 全文默认**配图**：`paper_files` 里 `kind=image, seq=N`，`read_paper.files` 带本地 `path`；
> 图也可单独用 `fetch_figures` 补。

### 读（16）
| 工具 | 用途 |
|---|---|
| `read_skill()` | 读这份 SKILL.md 全文；第一次接 GP 先读它 |
| `read_status()` | 库规模、卡数、收藏、草稿、边、扫描天数 |
| `find_papers(query?, term?, limit, offset)` | 找论文：query 搜标题/摘要/编号/关键词/**卡的五段**；term 只看带这个词的；都不给就按发布日列 |
| `query_terms(q, limit)` | 已有词、篇数、别名；打标签前先查 |
| `read_paper(arxiv_id)` | 一篇的全部状态：卡、人的状态、笔记、草稿、全文、关键词；files 带 `path`/`exists`，可直接用自己的文件工具读 |
| `read_profile(top)` | 三维权重、衰减读数、熵、锚点、信号计数 |
| `drafts(ident?, kind?)` | 给 ident 读一份（带卡与收藏态）；不给就列清单＋每页默认 |
| `score_papers(arxiv_ids, days, limit)` | 按画像排序（0~1 + 为什么） |
| `sample(n, days, mode, exclude_recent_drafts)` | 抽样，不是排序 |
| `scanned_days()` | 扫过的自然日 |
| `citation_graph(arxiv_id, direction, related, limit)` | out=它引了谁 / in=谁引了它 / related=共引相似 |
| `upstream_clusters()` | 领域思想源头（库里反复引的文献） |
| `read_activity(limit, op, actor)` | 事件流（仪表盘同源） |
| `read_config()` | 当前配置＋可写键＋信号权重 |
| `read_write_authority()` | 当前写权：此刻谁能写、要不要人开闸（被拒后先查它，别盲撞） |
| `read_text(arxiv_id, offset?, limit?)` | 读 TXT 的兜底；优先用 `read_paper.files.path` 自己读 |

### 写（19，含抓取与全文）
上面「抓取」五个，加上：
`paper_file(action="attach|delete")`、`tag_paper`、`alias_term`、`write_card`、
`set_paper_state(starred/read/skipped)`、`add_note`、`record_signal`、
`recompute_weights`、`set_anchor`、`write_linear`、`write_network`、
`draft_admin(action="rename|delete|default")`、`sync_citations(direction="out|in")`、`set_config`。

> `set_paper_state` 一次改一个/多个状态：收藏 / 已读 / 跳过；`skipped=True` 才记负向信号，
> 取消只清状态（要抵消就靠后续真实的 star / download 行为）。
>
> `terms` 是**论文级**关键词，`source` 只记来源（card/tag），不做项目隔离。同义词用
> `alias_term(canonical, aliases)` 显式合并；**不自动猜**。打之前先 `query_terms` 看已有词。
> 加词/删词会让画像变 stale，要排序前先 `recompute_weights`。
>
> `paper_file` 只管用户自己放进来的文件（`data/inbox/`）；抓 arXiv 全文是 `fetch_fulltext`。
> `draft_admin` 管改名/删除/设默认；写内容仍是 `write_linear` / `write_network`。

合计：16 读 + 19 写 = 35。
## 5. 回执与错误

- **成功**：直接是 JSON 对象（`{"papers": …, "count": …}`）。
- **长列表会被截断，但一定说出来**：被截的键旁边有 `_<键>_truncated{kept,total,where}`。
  看到它就说明"还有更多"，按 `where` 指的路走（续读 / 缩参数 / 去面板）。
- **能续读的会给 `next_offset`**（如 `find_papers`）；拿它当 `offset` 再调一次即可，零重叠零空洞。
- **写回执末尾常有 `hint`**：那是"下一步该调什么"，照着做比自己想快。
- **画像读数带 `profile_stale` / `new_signals`**（`read_profile` 的 `profile` 里也有 `stale` / `new_signals`）：为真说明有反馈还没算进画像。
- **失败**：`{"ok": false, "error": {"message", "info": {"kind", "hint", "suggest"}}}`，
  MCP 层 `isError=true`。**先读 `hint`**，它一般就写着下一步怎么做。
- 走**聚合端点**时，`message` 前面会被框架加上「软件 GP 的 xxx 失败：」——那是编排层加的，
  `kind` / `hint` 仍来自本软件。

高频 `kind`：

| kind | 意思 / 怎么办 |
|---|---|
| `not_found` | 库里没有这篇 → 先 `fetch_paper` |
| `unknown_key` | 配置键写错 → `read_config` 看可写键 |
| `bad_config_value` | 越界 → 按 `hint` 里的区间改一小步 |
| `bad_draft` | 草稿内容不合法（缺 why / 不在库 / 边端点不在 nodes / 重复条目） |
| `empty_library` | 库里没货 → 先抓，或放大 `days` |
| `empty_regions` | 画像没有正权重分类 → 显式给 `regions`，或先喂信号 |
| `arxiv_unavailable` | arXiv 连不上（网络/限速）→ 过一会儿重试；也可以先用库里已有的数据出稿 |
| `scope_denied` | 这条动作的 scope 没授予 → 找用户放开，别硬试 |
| `authority_*` | 此刻写权不在这侧 → 用户在工作台 `/settings` 切 |
| `scholar_unavailable` | 引文源限速/没有 → 稍后重试或调小 `limit` |

## 6. 写权与作用域

- 出厂 `open`：**人和 AI 都能写**（这是这个软件的设计，不是疏漏）。
- 六个作用域：`library` / `fetch` / `drafts` / `profile` / `citations` / `config`。
  没授予的工具**不会投影给你**（看不见，不是调用时才拒）。
- 被拒时**先调 `read_write_authority`** 看此刻谁能写（只读、不落账），再决定等用户切还是换做法；不要换着法子绕，把 `hint` 原样告诉用户。

## 7. 页面上有什么（你写的东西长什么样）

| 页面 | 内容 |
|---|---|
| 线性 `/` | 左侧草稿栏（点标题打开那一条，`?draft=<id>`）＋条目卡片 |
| 网络 `/network` | 左侧草稿栏＋关系图 |
| 画像池 `/profile` | 三维权重、熵、锚点增删 |
| 仪表盘 `/dashboard` | 最近操作（可点进操作详情）、事件流、库规模、信号漏斗 |
| 设置 `/settings` | 草稿管理（改名/删/设默认）、参数、写权 |

叶子页 `/papers/{id}` 摊开一篇论文的全部状态；`/operations/{id}` 摊开一笔操作的全部已提交事实与结果引用。页面上的每个写操作也走同一条命令门。

## 8. 十条常见误区

1. **把草稿当笔记本。** 草稿是**一次需求的快照**；要改条目用增量（只发改动 + `remove`），不要把它当累积历史的笔记本。
2. **没读就写 why。** 那是编的。先 `read_paper`，再写卡，再写 why。
3. **一篇都没卡就落稿。** 体检会列出来，但你更应该自己先补。
4. **按关键词抓分类。** 日报式全量召回用 `fetch_papers`；关键词是 `fetch_query`。
5. **重复扫同一窗口。** 先 `scanned_days` 对账。
6. **把端口写进回答。** 端口只住端口文件，不给人看也不给模型看。全文文件的 `path` 是给 AI 读的
   （`read_paper.files`），但别把它当用户操作说明贴进回答。
7. **自己算分数。** 用 `score_papers`；权重口径归代码，不归你的直觉。
8. **忘了画像会衰减。** 30 天半衰期，读数是衰减后的；引用旧印象排序会跑偏。
9. **把 `sample` 当排序。** 它是抽样；排序是 `score_papers`。
10. **在工具层之外改数据。** 直接改 SQLite 会绕过门与审计，"谁改了什么"就断了。

## 9. 术语

| 词 | 含义 |
|---|---|
| 库 / 台账 | 论文缓存库，一篇一行，可以晾着（没卡也是合法状态） |
| 晾着 | 在库里但没建卡 |
| 卡 | 读完摘要写的结构化摘要 + 关键词 |
| 草稿 | 你写的一次产出，按情景命名 |
| 体检 | 写草稿时返回的三项质量指标 |
| 锚点 | 用户手工钉的兴趣权重，不衰减 |
| 扫描账 | `found_by` + `scan` 事件（哪些日期扫过） |
| 作用域 | `library/fetch/drafts/profile/citations/config` |
