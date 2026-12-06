# Design

## Context

动机见 proposal.md，这里只列塑造方案的现状与约束。P0 的编排、证据簿、引用闸门与纪律闸门、P1 的路由与 SQL 腿是本 change 的底座，其设计见 `openspec/changes/p0-traceable-qa/design.md`（D 编号指该文）与 `openspec/changes/p1-hybrid-qa/design.md`（P1 design）。

- **单文档假设是写进代码的**：`agent/routing.py:resolve_company` 取最长命中，两家发行人同等显著时返回 `None`（即拒答）；`agent/pipeline.py:1013` 把证据包的 span 简写为 `page:block`，注释写明前提是"只有一份文档在场"，`agent/gate.py:_resolve_span` 用 `key.endswith(f":{bare}")` 回映射。多文档下这个简写会跨文档撞车（两份文档都可能有 `31:4`）。
- **工具天然按文档隔离**：`SpecialistDeps(kb, doc_id)` 把五个阅读工具全部限定在一份文档内，所以"一家公司的证据不串用"可以是构造保证，不需要靠提示词。
- **fan-out 的现成单位**：专员循环每次调用都新建一个证据簿（`held["deps"] = SpecialistDeps(...)`），按公司重复这一段即可；`_draft_answer(evidence_pack=…, deps=…)` 已经接受一个合并后的证据包。
- **定位引用所需的数据全都已存**：`storage/kb.py` 的 `blocks` 带 `bbox_x0/top/x1/bottom`（归一化到显示方向）与 `ranges`（规范页文本的字符区间），`pages` 带 `text`、`printed_label` 与 `scanned`；`ingest/page_text.py` 的 `extract_pages(pdf_path, page_numbers)` 可按页取 `RawPage(text, boxes)`，`boxes` 是逐字符的点位框、`_display_box` 已处理旋转。`agent/gate.py:find_similar_fragment` 已经把引文映射回**原始页文本的字符窗口**（"from the first to the last matched character"）。
- **依赖与产物**：pypdfium2 已是直接依赖（`pyproject.toml`），无新增第三方依赖；`/results/` 与 `artifacts/` 都已在 `.gitignore` 里，页面快照不会进版本库。运行目录约定是 `results/<profile>/<variant>/`（questions/answers/answers.run.json/report.json）与 `artifacts/traces/<profile>/<variant>/`（Makefile 的 `RUN_DIR`/`TRACES_DIR`）。
- **评估侧的接入点**：`eval/gold.py` 的 `Category` 是 Literal、`_check_category` 按类别校验形状；`eval/metrics.py` 已有 `number_correct`（含货币单位归一与 0.5% 相对误差）、`list_counts`、`citation_correct` 与按（子集×类别）分片的 `Report`；子集名来自 gold 文件名，`python -m prospectus_qa questions` 自动导出全部子集。
- **归档顺序约束**：`openspec/specs/` 目前为空（P0、P1 都未归档），本 change 对 `traceable-qa` 与 `qa-evaluation` 的 MODIFIED 增量以 **P1 的规格文本**为目标，归档顺序必须是 P0 → P1 → 本 change（`openspec validate --strict` 已就这一点给出 INFO）。评估增量还依赖 P1 第 6 组（gold 的路由类别、SQL 溯源重放）已落地。
- **一个已定决策（用户，2026-12-05）**：P2 取"跨公司比较"与"证据可视化"两项；跨文档能力**只做指名 2–4 家的比较**，全语料聚合与筛选（需要入库期派生发行人事实表）另开 change。

## Goals / Non-Goals

**Goals:**

- 单文档题的行为与成本逐字节不变：比较分支只在"≥2 家语料发行人被指名"时进入，既有八题自测与 gold 的 doc/sql/hybrid 路径不受影响。
- 比较题的每个事实都能追到它自己那家公司的文档；缺一家即整题拒答，绝不输出不完整的比较。
- 证据页的高亮位置可被机器自证：画框之前先回读校验，定位不到就不画并如实标注。
- gold 复核与冒烟诊断不再需要手工跑 pypdfium2：读一个证据页即可完成 AGENTS.md 里 `reviewed` 纪律要求的核对。
- 渲染零模型调用、只读，可对任意 answers+traces 组合重复运行。

**Non-Goals:**

- 不做全语料聚合与筛选（"哪几家上科创板"、"募资额最高的前五家"）；不派生发行人事实表。
- 不把抽取出的招股书表格纳入只读 SQL 面（候选 C，押后）。
- 不做成本与延迟优化（候选 D，押后）；比较题的成本按现有计量如实入账。
- 不改作业第 4 节的输出 schema：`route` 仍取 doc/sql/hybrid/none，多文档是 doc 路由的内部形态。
- 不做交互式证据浏览服务（不起 web server）：产物是静态自包含 HTML。
- 不引入向量检索（P0 4.11 仍押后）。

## Decisions

### D1 比较路径的入口：集合解析 + 复用同一次路由调用

- **选择**：`agent/routing.py` 增加 `resolve_companies(registry, question) -> list[CompanyHit]`：沿用既有的规范化与"全称/简称/去后缀派生名"的出现匹配，**逐发行人取最长命中**并按命中长度排序，**不再因平局返回 None**。`resolve_company` 保持 P0 语义（唯一命中放行、平局拒答），改为在 `resolve_companies` 之上表达，既有行为与测试不动。
  `agent/router.py:decide_route` 拿到命中列表后，判定表增加两行：

  | 结构信号 | 判定 | 路由模型 |
  |---|---|---|
  | 指名的语料内发行人数量 > 比较上限（默认 4） | none 拒答，说明超出可比较的公司数上限 | 0 次 |
  | 指名 2–4 家语料内发行人 | 一次路由调用裁决 compare / single（并指明是哪一家）/ sql / hybrid / none | 1 次 |
  | 0 或 1 家语料内发行人 | P1 既有判定表逐行不变 | 同 P1 |

  `RouteVerdict` 增加 `compare` 取值与 `companies` 字段——**扩同一次调用的输出枚举，不加第二次调用**：路由这一次调用本来就要裁决来源，形状（单文档/比较）与来源是同一个判断的两个面，拆成两次会在最贵的题上把路由成本翻倍。
- **消融与回退**：`comparison` 进 `roles.py` 的 `VARIANT_NAMES` 与 `BOOLEAN_VARIANTS`（默认 on），`run.py --variant comparison=off` 关掉后 `resolve_companies` 的多命中一律按 P1 的平局规则处理，即恢复今天的单文档行为。上限写在 `config/settings.yaml` 的 `comparison.max_companies`。
- **理由**：确定性门只断言结构上不可能的事（超过上限则 fan-out 不可负担），"是否真的在比较"是语义判断，交给既有的那一次路由调用；误判的代价是一次小调用加留痕可诊断，回退路径就是今天的行为。
- **备选**：关键词判定比较意图（"和/与/相比/哪个更"）——被否，与"不用文本模式匹配修补模型输出"的约定冲突，且"东微和它的保荐机构"这类题会误触发；≥2 家就一律 fan-out——被否，"顺带提及另一家"的题会被做成两倍成本的比较且答案形状错。

### D2 fan-out：每家公司一次既有专员循环，串行，任一公司无证据即停

- **选择**：比较腿按公司顺序串行运行既有的专员循环，每家公司一个 `SpecialistDeps(kb, doc_id=该公司文档)`、一个独立证据簿、沿用既有预算（10 次请求 / 5 万输入 token）与最低检索努力规则（≥3 次不同表述的检索）。**fail-fast**：某家公司的专员回报无可用证据时立即停止 fan-out 并整题拒答，不再为其余公司付费、也不进作答步骤。每家的结论（是否采到、步数、检索数）按公司分组写入留痕。
- **理由**：串行为 P1 D10 的复现纪律；fail-fast 的依据是"不完整的比较即拒答"这条规格——既然结果必然是拒答，剩下的采集就是纯浪费。工具按 `doc_id` 隔离使"证据不串用"成为构造保证。
- **备选**：并行 fan-out——被否，破坏串行复现纪律，且并行会成倍放大知识库的并发连接数；用一次专员循环读多份文档——被否，`SpecialistDeps` 的文档限定是引用可归属的根，合并读取会让"这条证据属于哪家"重新变成语义判断。

### D3 全限定 span 与闸门回映射

- **选择**：证据包出示给作答员的 span 标识按在场文档数切换——单文档沿用 `page:block`（P0/P1 不变），多文档改为全限定 `doc_id:page:block`（`doc_id` 取前 8 位，与语料里的文件名一致）。`gate._resolve_span` 增加"要求全限定"的模式：多文档下只接受完整键的精确命中，模型写了裸 `page:block` 时按歧义丢弃并给出原因（走既有的返工路径），**不猜**。证据包的每一条另带公司名，供作答员把事实归属到正确的公司。
- **理由**：`endswith(":31:4")` 在两份文档里可能同时命中，猜错就是把甲公司的原文当成乙公司的引用——这正是本 change 最不能出错的失败模式。丢弃并返工与既有的引用闸门失败处理同构。
- **备选**：给每份文档分配短别名（A/B/C）——被否，别名与 doc_id 的映射要额外进留痕与提示，而 doc_id 前 8 位本来就是语料里的标识。

### D4 比较作答：复用作答员与校验员，只加提示与一条确定性检查

- **选择**：**不新增 agent 角色**。`Draft` 已经能承载比较答案（answer/value/items/citations），合并后的证据包只是更大的证据包，`_draft_answer` 复用。`Roles` 不加字段。
  - 提示增量：逐公司陈述、每家公司的数值必须在该公司自己的引用原文里、跨公司的差值/倍数/排序一律调用 `calc`（沿用既有规则 4"只有必须计算时才调用"）。
  - 校验员提示增量：同一条归属规则；结论与逐公司数值不一致即不支持。
  - 新增确定性检查 `_comparison_failure`：**每家被比较的公司各有一条"保留下来"的引用，且其 `doc_id` 是该公司自己的文档**。这是纯结构判定（引用的 doc_id 覆盖），不解析答案文本，与既有的多口径检查、列表完整性检查同形；不满足则返工一次（提示写明缺哪家），仍不满足则整题拒答。
  - 输出形状：结论是定性的（"甲高于乙"）用 `answer_type: text`；问题主问差值/倍数时用 `number`，`value` 取主问数值（沿用 P1 hybrid 的取值规则）。
- **理由**：新增角色要新建提示、预算、留痕与契约测试，而比较与单文档的差别只在证据包的归属维度；把差异压在提示与确定性检查上，表面最小。
- **备选**：新增 `comparer` 角色——被否，`answerer` 的输入输出契约完全够用；把归属判定交给校验员——被否，校验员是模型，归属错了会产出张冠李戴的引用，必须有确定性兜底。

### D5 高亮定位：字符窗口 → 逐行矩形 → SVG 叠加，画框前回读校验

- **选择**：新增 `src/prospectus_qa/evidence/`。
  1. **定位**：用与引用闸门**同一套规范化**（`text.is_verbatim` / `gate._normalized`）把引用片段定位到该页原始文本的字符窗口；留痕里有闸门算好的窗口时直接用，没有（留痕缺失）时重算。
  2. **取框**：`page_text.extract_pages(pdf_path, [被引页])` 按页取 `RawPage`，窗口的逐字符 `boxes` 按行聚合成若干矩形（跨行的引用得到多个矩形），坐标归一化到显示方向（旋转已由 `_display_box` 处理）。
  3. **渲染**：pypdfium2 以固定 DPI 渲染该页为灰度 PNG、以 data URI 内联；高亮是同一归一化坐标系上的 SVG 叠加层，不改位图、缩放到任意倍率都不糊。
  4. **回读校验**：画框前断言 `is_verbatim(quote, page_text[start:end])`；不成立就不画框，改为在该条引用上标注"无法定位"。
  5. **不可高亮**：`pages.scanned` 为真的页（签名页、声明页）没有规范页文本，渲染快照并标注"无文本层、不可高亮"，不以近似位置代替。
- **理由**：回读校验把"高亮画错"从静默错误变成显式标注——画在错处比不画更坏，因为它会让人相信一条其实定位不到的引用。用块级 bbox 高亮更省事，但一个块可能覆盖整张表，看起来对而实际没有证明引用片段在那里，所以不用（也不用它作兜底）。
- **备选**：改位图（在 PNG 上画半透明矩形）——被否，需要图像处理且缩放后失真；用存储的块 bbox——见上，被否；前端框架渲染——被否，交付物要能离线双击打开。

### D6 产物位置、幂等与命令

- **选择**：
  - `uv run python -m prospectus_qa evidence build --answers A.jsonl [--traces DIR] [--out DIR]`，`--out` 默认取答案文件同目录下的 `evidence/`，于是 `make reproduce` 的产物自动落在 `results/<profile>/<variant>/evidence/`，与该次的答案、运行元信息、指标报告并列。`--traces` 默认按既有约定推 `artifacts/traces/<profile>/<variant>/`。
  - `uv run python -m prospectus_qa evidence review --gold-dir questions/gold [--subset official] [--out DIR]`：同一套渲染器，输入换成 gold 行（标准数值、标准条目、标准引用页与核对状态），默认输出 `artifacts/evidence/gold/<subset>/`；标准引用页上找不到标准数值对应文本时视图明确标出不一致。
  - `make evidence [PROFILE=] [VARIANT=]`：从已有的 `results/` 渲染，**不接在 `reproduce` 后面**——渲染免费且可重复，作答要花钱，耦合起来会让每次重渲染都重新计费。
  - **幂等**：渲染器写一份 `index.json` 记录本次产出的文件；重跑先删除上一次清单里列出的文件再写，因此不会留下陈旧页面，也不会碰目录里别的东西。
- **理由**：与 `results/<profile>/<variant>/` 的既有约定对齐，证据页就属于那一次运行；按自有清单清理而不是清空目录，避免误删用户放进来的东西。

### D7 gold 与指标增量

- **选择**：`eval/gold.py` 的 `Category` 增加 `comparison`；`_check_category` 对该类别要求 `companies`（≥2 项，每项含 `name`、`value`、`unit` 与可选 `citation_pages`）且不允许顶层 `value`（与 refusal/undisclosed 禁用数值同形）。`eval/metrics.py` 增加 `comparison_correct`：逐公司复用 `number_correct` 的单位归一与 0.5% 相对误差，**全部命中且结论与标准一致才判对**，缺一家即判错、不部分得分；`citation_correct` 对比较行额外要求每家公司各有一条引用落在该公司的标准引用页内。新子集文件 `questions/gold/comparison.jsonl`（子集名来自文件名，`questions` 导出命令与分片报告自动生效），Makefile 的 `SUBSET` 增加 `comparison`。
- **理由**：沿用既有类别分派与分片机制，不新开指标体系；"逐公司全命中"与作业的数值准确率定义一致，只是把单位从"题"细化到"题内每家公司"。
- **备选**：给比较题单独一套指标——被否，作业要求的指标清单是同一份；按命中公司数部分得分——被否，不完整的比较对客户是误导，部分得分会把这种误导洗成及格。

### D8 模块与测试布局

```
src/prospectus_qa/
  agent/routing.py     + resolve_companies（resolve_company 语义不变）
  agent/router.py      判定表两行 + RouteVerdict.compare/companies
  agent/pipeline.py    比较腿 fan-out、全限定 span、_comparison_failure、留痕按公司分组
  agent/gate.py        _resolve_span 的全限定模式
  agent/roles.py       VARIANT_NAMES/BOOLEAN_VARIANTS 增加 comparison
  evidence/            locate.py（引文→字符窗口）、highlight.py（窗口→矩形）、
                       render.py（位图+SVG+HTML 组装）、review.py（gold 复核视图）
  cli.py               evidence build / evidence review
  eval/gold.py         Category + comparison 形状校验
  eval/metrics.py      comparison_correct + citation_correct 的逐公司覆盖
config/settings.yaml   comparison.max_companies
questions/gold/comparison.jsonl
```

- **测试矩阵**：`resolve_companies` 的零/一/多命中与排序、`resolve_company` 语义不变的回归；判定表新增两行逐行覆盖；比较意图判定的三条模型路径（compare、single、失败回退）；fan-out 的替身契约测试（两家各建证据簿、一家空手即 fail-fast 拒答、留痕按公司分组）；全限定 span（多文档下裸 `page:block` 被丢弃并返工、单文档下行为不变）；`_comparison_failure` 的缺一家返工与返工后拒答；证据渲染用一份小 PDF 夹具覆盖定位、跨行矩形、回读校验失败不画框、扫描页标注、留痕缺失仍出页、重跑幂等、零模型调用（不配凭据也能跑）与只读（渲染前后知识库与 PDF 哈希不变）；gold 的 comparison 形状校验与 `comparison_correct` 的全对/缺一家/结论反了/引用张冠李戴四例。
- **冒烟由用户执行**（运行纪律见 AGENTS.md）：新增 `questions/comparison_smoke.jsonl`（4–6 题，覆盖两家数值比较、定性比较、口径不可比、一家未收录、超上限），检查 route、逐公司引用、fail-fast 拒答与证据页高亮。

### D9 成本与预算

- 比较题的模型开销按公司数倍增（每家一个完整专员循环），上限 4 家；fail-fast 使"注定拒答"的题只付到失败那家为止。路由仍是一次调用。所有腿的用量计入同一题的 `usage`，`tokens` 与 `latency_ms` 覆盖全部调用（P0 的按题计量要求不变）。证据渲染零模型调用。

## Risks / Trade-offs

- [比较意图误判（提到两家但并非比较）] → 一次路由调用带两侧解析事实裁决；判错为 single 时回退即今天的行为；判错为 compare 时 fail-fast 与逐公司归属检查会把无证据的一方变成拒答而不是编造；`--variant comparison=off` 可整体关掉。
- [fan-out 成本倍增] → 上限 4 家、任一公司无证据立即停、按题计量入账；比较子集只以两家为主（含一条三家）控制标注与冒烟成本。
- [全限定 span 让提示变长] → 只在 ≥2 家时切换，doc_id 取前 8 位；单文档题的提示逐字节不变。
- [高亮画在错处比不画更坏] → 画框前回读校验，不过就不画并标注"无法定位"；坐标一律从字符区间推导，不用块级 bbox 近似。
- [页面快照体积] → 只渲染被引页、灰度、固定 DPI；`/results/` 与 `artifacts/` 均已 gitignore，快照不进版本库。
- [比较题 gold 的标注成本高于单文档题] → 复核视图把标注值与页面证据放在同一页，标注即核对；先标 8–12 题（两家为主，含一条三家与一条口径不可比）。
- [评估增量与 P1 第 6 组撞同一批文件] → 依赖 P1 6.1/6.2 先落地；`Category` 与 `citation_correct` 的改动是追加式的，不改既有类别的判定。
- [P0/P1 未归档导致 MODIFIED 增量暂无目标规格] → 归档顺序固定 P0 → P1 → 本 change；`openspec validate --strict` 通过，仅就目标规格缺失给出 INFO。
- [旋转页与多栏版面让矩形错位] → 坐标走 `_display_box` 的同一套显示方向换算，逐字符框按行聚合；回读校验兜住错位，夹具测试含一个旋转页。

## Migration Plan

1. **实现顺序**：`resolve_companies` 与判定表（含 `comparison` 变体开关）→ 全限定 span 与闸门 → fan-out 与 fail-fast → 比较作答提示与 `_comparison_failure` → 证据渲染（定位、矩形、HTML）→ gold 复核视图 → 评估增量（gold 类别、指标、比较子集）→ 文档（README、AGENTS.md、根目录 `design.md`）。
2. **依赖**：证据渲染只依赖既有的答案、留痕与知识库，可与比较路径并行推进；评估增量在 P1 第 6 组之后；比较子集的标注需要比较路径先跑通。
3. **回退**：`--variant comparison=off` 恢复 P1 的单文档行为；`comparison.max_companies` 调到 1 等效关闭；证据渲染是纯附加产物，删掉命令不影响答案路径。
4. **归档顺序**：P0 → P1 → 本 change，MODIFIED 增量才能落到目标规格上。

## Open Questions

以下都是可后定的取值，不影响规格与任务拆分。

- 快照的 DPI 与是否灰度（初值 110 DPI 灰度）：首轮渲染后按体积与可读性定。
- 比较上限默认值（初值 4）：比较子集冒烟后按成本与真实题分布定。
- 比较子集的题量（初值 8–12 题）：按标注成本与覆盖（两家、三家、口径不可比、一家未收录、超上限）定。
- 证据页是否附带留痕里的完整提示词（体积换可诊断性）：默认只附工具调用与模型输出摘要，首轮复核后定。
