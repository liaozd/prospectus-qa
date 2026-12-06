# Tasks

前提说明：标注"需要 API key"的任务用 `.env` 里的 `DASHSCOPE_API_KEY`；冒烟由用户执行（运行纪律见 AGENTS.md），代理只做离线核对与替身测试。数据库与知识库全程只读，渲染与评估不得写 `dataset/博金杯比赛数据.db`。第 7 组依赖 P1 第 6 组（gold 的路由类别与 SQL 溯源重放）已落地；本 change 归档前 P0、P1 必须先归档（`traceable-qa` 与 `qa-evaluation` 的 MODIFIED 增量以 P1 的规格文本为目标）。单文档题的行为与成本必须逐题不变——每组的回归断言都含这一条。

## 1. 发行人集合解析与判定表

- [ ] 1.1 实现 `resolve_companies`：逐发行人在规范化问题文本上取最长命中（全称、简称、去后缀派生名），按命中长度排序返回全部命中，**不因平局丢弃**；把 `resolve_company` 改为在其之上表达 P0 语义（唯一命中放行、平局返回 `None`）；验证新增单测覆盖零/一/二/三命中与排序，且既有 `resolve_company` 的 8 个单测（长远锂业、丽岛、东微、国科微四种情况）全部不改断言而通过
- [ ] 1.2 在 `config/settings.yaml` 增加 `comparison.max_companies`（初值 4）并接入 `config.py` 的设置模型；验证单测覆盖默认值、环境变量 `PROSPECTUS_QA_COMPARISON__MAX_COMPANIES` 覆盖与非法值（0、1、负数）报错
- [ ] 1.3 把 `comparison` 加入 `roles.py` 的 `VARIANT_NAMES` 与 `BOOLEAN_VARIANTS`（默认 on），并让 `run.py --variant comparison=off` 传到 `Roles.variants`；验证单测确认默认值、显式关闭与 `variant_flag` 读取，且关闭时 `resolve_companies` 的多命中一律按 P1 平局规则处理（即回到今天的单文档行为）
- [ ] 1.4 扩展 `decide_route` 的判定表：指名发行人数量 > 上限 → none 拒答且零模型调用；指名 2–4 家 → 交由一次路由调用裁决；0 或 1 家 → P1 既有判定表逐行不变。`RouteVerdict` 增加 `compare` 取值与 `companies` 字段，`RouterDecision` 带上命中列表；验证单测逐行覆盖新增两行与既有十行的回归，并核对真实注册表上的判定（东微+国科微 → 待裁决、单指名东微 → doc 零调用、长远锂业 → none 零调用）
- [ ] 1.5 实现比较意图的路由模型裁决：一次调用的结构化输出在 compare / single（指明是哪一家）/ sql / hybrid / none 中取值，提示带各家发行人的解析事实与文档类型；调用失败时按确定性解析回退到单文档路径并把回退记入留痕；验证替身测试覆盖 compare、single、枚举非法重试后抛错、端点失败回退四条路径，且提示里出现两家公司的解析事实
- [ ] 1.6 文档：README 的问答节写明比较题的判定路径、上限与 `--variant comparison=off`；AGENTS.md 的 Layout 与 Conventions 补 `resolve_companies`、`comparison` 变体与"多文档下 span 全限定"；验证按文档描述能在真实注册表上复述判定表的每一行

## 2. 全限定 span 与引用闸门

- [ ] 2.1 让证据包出示的 span 标识按在场文档数切换：单文档沿用 `page:block`，多文档改为 `doc_id:page:block`（doc_id 取前 8 位），并给每条证据附上所属公司名；验证单测覆盖两种模式的标识形状，且单文档模式的输出与本 change 之前逐字节一致
- [ ] 2.2 给 `gate._resolve_span` 增加"要求全限定"的模式：多文档下只接受完整键的精确命中（仍容忍 `span:` 前缀与其后的括注等附加内容），裸 `page:block` 按歧义丢弃并给出可读原因；验证单测覆盖精确命中、裸标识被丢弃、单文档模式下裸标识仍可用三种情况
- [ ] 2.3 让引用闸门的丢弃原因进入返工提示与留痕，使歧义丢弃走既有的返工路径而不是静默少一条引用；验证替身测试覆盖"多文档下写裸标识被返工后改为全限定"与"返工仍歧义则按引用全丢转拒答"
- [ ] 2.4 把闸门算出的引文字符窗口（页号与原始页文本的起止）写入留痕的 gate 段，供第 5 组的高亮直接取用；验证单测确认窗口与引用片段一致（`is_verbatim(quote, page_text[start:end])`），且答案 schema 未变（`Answer` 仍 `extra=forbid`、citations 字段不增）

## 3. 比较腿的 fan-out

- [ ] 3.1 实现按公司的串行 fan-out：每家公司一个 `SpecialistDeps(kb, doc_id=该公司文档)` 与独立证据簿，沿用既有专员预算（10 次请求 / 5 万输入 token）、最低检索努力规则与 `_call` 重试计量；验证替身契约测试覆盖两家公司各建一个证据簿、各自的工具轨迹互不可见、用量累加进同一题的 `usage`
- [ ] 3.2 实现 fail-fast：某家公司的专员回报无可用证据（`found` 为假，或步数不足最低检索努力）时立即停止 fan-out、整题拒答并在答案里指明是哪一家缺哪一项，不再为其余公司与作答步骤付费；验证替身测试确认第一家失败时第二家的专员从未被调用、拒答文案含公司名、route 为 doc、tokens 只含已发生的那部分
- [ ] 3.3 留痕按公司分组：每家含工具轨迹、步数、检索数、是否采到证据与停止原因，并保留比较意图的判定结果与依据；验证单测确认留痕结构（按公司名可索引），且单文档题的留痕结构不变（回归）
- [ ] 3.4 实现合并证据包：把各公司的证据簿合成一个交给作答步骤的证据包，条目按公司分组、span 全限定（2.1）；验证单测覆盖合并后条目数等于各家之和、无跨公司的 span 冲突（两份文档的同 `page:block` 各自独立可寻址）

## 4. 比较作答与确定性校验

- [ ] 4.1 增加比较作答与校验的提示规则：逐公司陈述所问事实、每家公司的数值必须在该公司自己的引用原文里、跨公司的差值/倍数/排序一律调用 `calc`、口径不可比时指出差异并分别给数值而不给比较结论；验证替身测试覆盖"两家各带自己引用的定性比较"与"差值来自 calc 调用（留痕可见该次工具调用）"
- [ ] 4.2 实现 `_comparison_failure` 确定性检查：每家被比较的公司各有一条**保留下来**的引用且其 doc_id 是该公司自己的文档，否则返工一次（提示写明缺哪家），仍缺则整题拒答；判定只看引用的 doc_id 覆盖，不解析答案文本；验证替身测试覆盖缺一家返工补全、返工仍缺转拒答、两家齐备不触发三种情况
- [ ] 4.3 实现比较题的输出形状：定性结论用 `answer_type: text`，主问差值/倍数时用 `number` 且 `value` 取主问数值；验证 `check_discipline` 的单测覆盖两种形状在 doc 与 hybrid 路由下的通过判定，且既有 schema 测试全数回归
- [ ] 4.4 让 `answer_batch` 的结论行打印比较题的可诊断信息（被比较的公司、各家步数与采到与否、fail-fast 停止点）；验证在一次替身批次上核对输出行格式，且单文档题的既有行格式不变
- [ ] 4.5 文档：README 的问答节与拒答语义节写明比较题的作答纪律、"缺一家即整题拒答"与口径不可比的处理；验证按文档描述能在替身测试里逐条对上

## 5. 证据渲染

- [ ] 5.1 实现引文定位：用与引用闸门同一套规范化把引用片段定位到该页原始文本的字符窗口，留痕里有窗口时直接取用、没有时重算；验证单测覆盖留痕命中、留痕缺失重算、片段在页上出现多次时取闸门所用的那一次、以及定位不到时返回明确的失败原因
- [ ] 5.2 实现字符窗口到高亮矩形：`page_text.extract_pages` 只取被引页，逐字符 `boxes` 按行聚合成若干矩形并归一化到显示方向（旋转页经 `_display_box` 的同一套换算）；验证单测覆盖单行、跨行、跨栏与一个旋转页夹具，矩形坐标落在页面范围内
- [ ] 5.3 实现页面快照与 HTML 组装：pypdfium2 以固定 DPI 渲染灰度 PNG 并以 data URI 内联，高亮为同一归一化坐标系上的 SVG 叠加层；每题一个自包含 HTML，并排呈现问题、答案与类型、数值与条目、逐条引用（带高亮快照）、路由判定与依据、确定性检查结论与返工记录、校验员判定、延迟/token/成本，sql 与 hybrid 题另呈现 SQL 原文与结果摘要；验证单测覆盖 HTML 结构（每条引用一节、每个检查一行）与"不修改位图"（快照文件哈希在渲染前后一致）
- [ ] 5.4 实现画框前的回读校验与不可高亮标注：`is_verbatim(quote, page_text[start:end])` 不成立时不画框、改为标注"无法定位"；`pages.scanned` 为真的页渲染快照并标注"无文本层、不可高亮"，不以近似位置代替；验证单测覆盖回读通过画框、回读失败不画框并标注、扫描页标注三种情况，且断言任何情况下都没有用块级 bbox 近似代替
- [ ] 5.5 实现索引页与幂等：一个列出全部题目及其结论的索引页；渲染器写 `index.json` 记录本次产出的文件，重跑先删除上次清单里的文件再写；缺留痕或缺文档时仍产出该题证据页并说明缺什么；验证单测覆盖重跑后文件集合相同且无陈旧文件、目录里非本命令产出的文件不被删除、缺留痕与缺文档两种降级
- [ ] 5.6 实现 `python -m prospectus_qa evidence build --answers A.jsonl [--traces DIR] [--out DIR]`（`--out` 默认答案同目录下的 `evidence/`，`--traces` 默认按既有约定推 `artifacts/traces/<profile>/<variant>/`），并加 `make evidence [PROFILE=] [VARIANT=]` 从已有 `results/` 渲染；验证在真实样本知识库与一次既有运行的答案上跑通，且**不配任何模型凭据也能完成**（单测断言零模型调用）、渲染前后知识库与 PDF 文件哈希不变
- [ ] 5.7 文档：README 新增"证据页"一节（命令、产物位置、高亮的由来与"无法定位"的含义、与 `make reproduce` 的关系）；AGENTS.md 的 Layout 补 `evidence/` 与命令、Conventions 补"高亮一律由字符区间推导并回读校验，不用块级 bbox 近似"；验证按文档命令跑通并能在浏览器里打开一个证据页看到高亮

## 6. gold 复核视图

- [ ] 6.1 实现 `python -m prospectus_qa evidence review --gold-dir questions/gold [--subset official] [--out DIR]`（默认 `artifacts/evidence/gold/<subset>/`）：以第 5 组同一套渲染呈现一条 gold 的标准数值、标准条目、标准引用页的快照与该页上对应的文本，以及该条的核对状态；验证单测覆盖数值题、列表题、拒答题三种 gold 形状的视图内容
- [ ] 6.2 实现标注不一致的显式提示：标准引用页上找不到标准数值（或标准条目）对应的文本时，视图明确标出这一不一致而不是只呈现标注值；验证单测用一条被故意改错页码的 gold 触发该提示，并确认正常 gold 不触发
- [ ] 6.3 用复核视图过一遍既有 gold 集（official 8 条 + supplementary 30 条），把发现的标注问题按 AGENTS.md 的纪律在源头改标注（不放宽指标）；验证逐条视图可读、发现与修正记入 `docs/spikes.md`，且修正后 `evaluate` 的指标不下降
- [ ] 6.4 文档：README 写明复核命令与 `reviewed` 纪律如何由视图承担；AGENTS.md 的 gold 复核约定改为指向复核视图（保留"对照 PDF 文本层"的实质要求）；验证按文档命令跑通

## 7. 评估增量（依赖 P1 第 6 组）

- [ ] 7.1 扩展 gold 格式：`eval/gold.py` 的 `Category` 增加 `comparison`，`_check_category` 要求该类别带 `companies`（≥2 项，每项含 `name`、`value`、`unit` 与可选 `citation_pages`）且不带顶层 `value`；验证单测覆盖正常加载、缺 `companies`、只有一家公司、缺某家 `value`、以及 comparison 行带顶层 `value` 五种形状错误均报行号，且既有五个类别的加载测试全数回归
- [ ] 7.2 实现 `comparison_correct`：逐公司复用 `number_correct` 的单位归一与 0.5% 相对误差，全部命中且结论与标准一致才判对，缺一家即判错、不部分得分；`citation_correct` 对比较行额外要求每家公司各有一条引用落在该公司的标准引用页内；验证单测用手工构造的预测覆盖全对、缺一家、数值对但结论反了、引用张冠李戴四例
- [ ] 7.3 让比较子集进入既有分片与命令：新增 `questions/gold/comparison.jsonl`（子集名来自文件名），Makefile 的 `SUBSET` 增加 `comparison`；验证 `python -m prospectus_qa questions` 导出该子集、`evaluate` 的报告把比较题与单文档题分开给出（不混入同一准确率）、`make reproduce SUBSET=comparison` 的 `RUN_DIR` 与 `TRACES_DIR` 正确
- [ ] 7.4 标注比较子集 8–12 题：以两家为主，含一条三家、一条口径不可比、一条一家未收录、一条超上限；每条用第 6 组的复核视图核对逐公司数值与引用页后置 `reviewed: true`；验证每条可被 7.2 的判定通过，未收录与超上限两条的 gold 为拒答且 `resolve_companies`/上限判定确实指向拒答
- [ ] 7.5 文档：README 的评估节写明比较子集、逐公司全命中才算对的判定与 `SUBSET=comparison`；AGENTS.md 的 gold 约定补 comparison 类别的形状；验证按文档命令跑通一次比较子集的评估

## 8. 冒烟与集成检查

- [ ] 8.1 （需要 API key）编写 `questions/comparison_smoke.jsonl`（4–6 题：两家数值比较、定性比较、口径不可比、一家未收录、超上限），由用户在样本知识库上执行并检查 route、逐公司引用的 doc_id 归属、fail-fast 拒答文案与留痕分组；逐轮复盘记入 `docs/spikes.md`
- [ ] 8.2 （需要 API key）用户复跑八题自测与 gold 的 doc/sql/hybrid 子集，确认行为与成本与 P1 第六/七轮一致（零额外路由调用、答案与引用不变）；代理离线核对答案、引用逐字回查与 token 数
- [ ] 8.3 集成断言：对一次完整运行（含比较题）的 answers 与 traces 渲染证据页后，知识库、数据集数据库与全部 PDF 的文件哈希不变；验证测试在真实样本知识库上通过
- [ ] 8.4 复现链检查：`make reproduce` 与 `make compare` 在加入 comparison 变体后仍跑通，`make evidence` 对其产物离线渲染成功；验证 `results/<profile>/<variant>/` 下 answers、answers.run.json、report.json 与 evidence/ 四者齐备且互相对应
- [ ] 8.5 对照本 change 的四份规格逐条核对场景，验证 `openspec validate p2-comparison-and-evidence --strict` 通过且每个场景都有对应的测试或冒烟检查；发现的缺口回补为任务

## Workflow follow-up

- P0、P1 先归档（其规格进入主规格），本 change 随后归档，MODIFIED 增量才能落到目标上。
- Docker 化与目标机任务沿用 P0 第 8、9 组；证据渲染是纯 Python 且零模型调用，随问答镜像一起可用，本 change 不新增 GPU 任务。
- 押后另开 change：全语料聚合与筛选（需入库期派生发行人事实表）、抽取表纳入只读 SQL 面、成本与延迟优化、向量检索（P0 4.11）。
- 题目 1 继续忽略。
