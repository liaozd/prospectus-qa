# prospectus-qa

面向招股说明书的可溯源问答 Agent：输入 JSONL 格式的问题，逐行输出带逐字引用的结构化答案；在同一只读约束下接入金融数据库的 Text-to-SQL 与 doc/sql 混合路由。

项目使用 OpenSpec 进行开发管理，详见 `openspec/changes/p0-traceable-qa/`。

## 快速开始：从克隆到交付命令

```bash
uv run python run.py --input questions.jsonl --output answers.jsonl
```

这是主命令。**新克隆的仓库要跑通它，需要一次性的环境与数据准备**（托管模型档位只需一个 API Key，无需 GPU）：

**前提**：Python 3.12 与 [uv](https://docs.astral.sh/uv/)；可访问 PyPI、ModelScope（数据集与 MinerU 模型）与 DashScope（模型调用）；磁盘 ≥ 8 GB（数据集 2.9 G、MinerU 环境 1.3 G、解析缓存与知识库约 5 G）；全量入库约 5–7 小时（实测约 1.4–1.8 页/秒 × 3.2 万页），只需做一次，中断后重跑自动续接。

```bash
# 1) 安装两套依赖：主环境（问答/评估）+ MinerU 独立环境（入库用，因 openai
#    版本冲突与主环境隔离，项目代码不导入 MinerU）
make setup
make mineru

# 2) 凭据：复制模板并填入你的 DashScope API Key（.env 已被忽略，不会入库）
cp .env.example .env    # 编辑 .env：DASHSCOPE_API_KEY=sk-...

# 3) 数据集：约 2.9 GB（80 份招股书 PDF + 行情数据库），首次运行自动补齐，
#    也可先手动执行这一步；已完整的文件直接跳过
uv run python -m prospectus_qa data ensure

# 4) 入库：解析 80 份招股书，建成本地知识库（约 5–7 小时，一次性）
uv run python -m prospectus_qa ingest run
#    断点续跑：重跑只处理未完成的文档；进度看 artifacts/ingest-report.json

# 5) 交付命令（run.py 会先自查数据完整性，缺什么补什么，然后逐题作答）
uv run python run.py --input questions.jsonl --output answers.jsonl
```

说明：

- 根目录的 `questions.jsonl` 是交付输入，默认含 8 道自测题；要跑全部 45 道（8 自测 + 37 补充，含数据库与混合题），从 gold 集再生：`uv run python -m prospectus_qa questions -o questions.jsonl`。`answers.jsonl` 与它旁边的运行元信息 `answers.run.json` 是运行产物，已被忽略、不入库。
- 问答默认路由 doc+sql：sql/hybrid 题会只读数据集行情库（步骤 3 已下载）；`--routing doc_only` 切换纯文档模式（不读行情库，数据库题按“未启用数据库路径”拒答）。
- 模型走 DashScope 托管档（`config/models.yaml` 的 `active_profile`），只需 API Key；换档位用 `--profile` 或 `PROSPECTUS_QA_LLM_PROFILE`，详见下文「模型」。
- 公司注册表与实体链接草稿已随仓库（`config/registry.yaml`、`config/entity_links.yaml`），开箱即用，重建命令见下文。

## 运行环境

**快速概览**
- Python 3.12，依赖由 uv 管理（见 `pyproject.toml`）
- 已验证平台：Mac mini (Apple M4, arm64)、Ubuntu + RTX 4060 Ti 16GB
- 核心依赖：pydantic-ai（agent 框架）、pypdfium2（PDF 文本层）、pyyaml（配置）
- 解析依赖：MinerU 4.3（独立环境，见 `tools/mineru/`）

- Python 3.12，依赖与虚拟环境由 [uv](https://docs.astral.sh/uv/) 管理。
- 已验证的开发机：Mac mini（Apple M4，arm64）。目标机：Ubuntu 加 RTX 4060 Ti 16GB。

## 安装

```bash
make setup        # 等价于 uv sync：按 uv.lock 安装依赖到 .venv
make mineru       # 按 tools/mineru/uv.lock 安装 MinerU 独立环境，入库时需要
```

之后的命令都加 `uv run` 前缀运行。首次安装需要访问 PyPI；MinerU 首次运行时会从 ModelScope 下载版面模型。

MinerU 单独成一个环境，因为 mineru 4.3 要求 `openai<3`，而 pydantic-ai 要求 `openai>=3.50`，两者装不进同一个环境。入库通过命令行调用 `tools/mineru/.venv/bin/mineru-kit`，项目代码不导入 MinerU。可执行文件的位置在 `config/settings.yaml` 的 `ingest.mineru_kit`，也可以用环境变量 `PROSPECTUS_QA_INGEST__MINERU_KIT` 覆盖。

PyPI 直连很慢时，可以按锁定的版本从镜像安装 MinerU 环境。注意设置 `UV_DEFAULT_INDEX` 后直接 `uv sync` 会按镜像重新解析并改写仓库里的锁文件，所以改用导出的版本清单：

```bash
uv venv tools/mineru/.venv --python 3.12
uv export --project tools/mineru --format requirements.txt --no-hashes > /tmp/mineru-req.txt
UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple \
  uv pip install --no-deps -r /tmp/mineru-req.txt --python tools/mineru/.venv/bin/python
uv sync --project tools/mineru --dry-run    # 对照锁文件审计，应显示无需改动
```

镜像对当天发布的版本可能有滞后。`uv pip install` 报出某个版本不存在时，把对应的那几行从 `/tmp/mineru-req.txt` 里删掉再执行，然后不带 `UV_DEFAULT_INDEX` 单独安装删掉的几行。

## 数据集

数据集是 ModelScope 上的 `BJQW14B/bs_challenge_financial_14b_dataset`（2023 年博金大模型挑战赛官方数据，Apache-2.0），约 2.9 GB，不纳入版本库。任何需要它的命令在运行前都会自动检查，并把缺失的文件下载到本地，不需要单独的下载步骤。

数据集分为三个组件，每个命令只获取自己需要的部分：

| 组件 | 内容 | 大小 | 谁需要它 |
|---|---|---|---|
| `docs` | 80 份招股说明书 PDF 与提供的 txt | 约 600 MB | 入库与问答 |
| `questions` | 1000 道示例题 | 0.1 MB | 示例 |
| `db` | 十张金融表的 SQLite 数据库 | 1.5 GB | 查询数据库的命令 |

`config/dataset_manifest.yaml` 记录每个文件的路径与大小，数据库以外的文件还记录 sha256。下载的文件先写入 `.part` 临时文件，与清单一致后才改成正式文件名，所以中断的下载不会留下看似完整的文件，再次运行会补齐。

### 命令

```bash
# 下载缺失的文件并校验（默认全部组件）
uv run python -m prospectus_qa data ensure
uv run python -m prospectus_qa data ensure --components docs

# 只校验，不下载
uv run python -m prospectus_qa data verify

# 从一份完整、可信的数据集重新生成清单
uv run python -m prospectus_qa data manifest-build --dataset-dir bs_challenge_financial_14b_dataset
```

### 文档注册表

问答按公司名路由到文档，靠的是 `config/registry.yaml`：每份文档的发行人全称、简称与文档类型。草稿由命令生成，只读每份 PDF 的前三页文本层（约 2 秒），不需要版面解析器：

```bash
uv run python -m prospectus_qa registry build
```

草稿条目 `reviewed: false`，简称一栏多数为空（封面上只有增发件印有“股票简称”）。人工核对后把修正过的条目标为 `reviewed: true`；重新运行生成命令不会覆盖已审条目，问答以已审条目为准。

### 更换下载来源

默认从 ModelScope 下载，地址写在 `config/settings.yaml` 的 `dataset.base_url`。默认来源不可达时，换成一个按相同目录结构提供文件的镜像：

```bash
uv run python -m prospectus_qa data ensure --base-url https://mirror.example/path
# 或者用环境变量
export PROSPECTUS_QA_DATASET__BASE_URL=https://mirror.example/path
```

### 本地文件与清单不一致

文件存在但大小或哈希与清单不符时，命令报错并列出这些文件，既不覆盖它们，也不带着残缺的数据继续运行。确认要重新下载时加 `--repair`：

```bash
uv run python -m prospectus_qa data ensure --repair
```

## 入库：从 PDF 到知识库

入库把 PDF 解析成带结构的知识库（一个 SQLite 文件），供问答检索与引用。运行前需要 `make mineru` 安装解析环境，数据集会自动补齐：

```bash
# 全量（80 份）
uv run python -m prospectus_qa ingest run

# 样本模式：只入库清单里的文档（全称或唯一前缀）
make ingest-sample        # 等价于 --docs f5872902,d336d607,54c7b3ab,d6867ff3,11463b65

# 已知很慢的文档直接按页区间分块解析（每块单独缓存，重跑只补没跑完的块）
uv run python -m prospectus_qa ingest run --docs 91b4426b --chunk-pages 110

# 从头重建知识库
uv run python -m prospectus_qa ingest run --force
```

断点续跑有三层：已入库的文档直接跳过；已完成的整篇解析缓存在 `artifacts/parse/<doc_id>/<doc_id>.zip`；分块解析的产物缓存在 `artifacts/parse/<doc_id>/chunks/<起>-<止>/`，块齐了就直接拼接、不再调用 MinerU。整篇解析超过 `ingest.mineru_timeout_s`（默认 3600 秒）时自动改用 `ingest.chunk_pages`（默认 120 页）分块重跑，超时子进程的输出尾部与可复跑命令一并进报告。单个文档失败不影响其余文档，结束后的审计报告（`artifacts/ingest-report.json`）逐文档记录状态与统计，失败的原因也在其中。

文档的局部缺陷只丢局部，不连坐整篇：一个版面块进不了契约就丢该块（它的文字仍以"无主块"的形式留在页面文本里，可检索、可引用），一页对不上版面就把该页降级为无版面归属的正文块。被丢弃与被裁剪的都按页码计入报告的 `degradation`，文档仍是 `ok`；页数与页序、页面文本层缺失、180°/270° 旋转这类文档级不变量仍判整篇失败。

解析用 MinerU 4.3 的 `basic` 档加 `--ocr-mode txt`（有文本层的 PDF 不跑 OCR，实测约 1.8 页/秒；档位与速度的实测见 `docs/spikes.md`）。解析参数全部显式传入，模型源固定 ModelScope，遥测与版本检查关闭，不调用任何 LLM——入库产物是确定性的，同版本同档位重新解析逐字节相同。

知识库的检索单元是正文块（页眉、页码、目录条目、标题与表格不进全文索引）。因此专员的工具除全文检索外还有按标题定位章节的 `find_section`，以及读取行式存储表格的 `read_table`；读页面时每个表格块带着自己的 `table_no`，页面带着它上方的最近几个章节标题（财务报表分合并与母公司两种口径，页面上未必写明，章节里写着）。全文索引按三字切分，少于三个字的检索词改为对该文档做线性扫描。每个块带 span 标识（`doc_id`、物理页码、块号）与其在页文本中的字符区间，引用从区间原文复制，按统一的规范化规则逐字校验。字符区间与页面文本按位置严格对应：pdfium 的字形表与它给出的文本串是两套索引（映射不到码位的字形计入前者却被剔出后者），字符也可能画在页面矩形之外，因此盒按文本位置查、内容框投影到页面范围（实测见 `docs/spikes.md`）。

知识库对每个线程各开一条 SQLite 连接。模型一次请求可以并行发起多个工具调用，它们在不同线程里同时执行；共用一条连接时 SQLite 会报 `bad parameter or other API misuse`，或者更糟——静默返回空结果。

审计报告字段：逐文档的 `doc_id`、`source_file`、`status`（ok/failed/skipped）、页数与块数等统计（`stats`）、块文本保真率（`fidelity_rate`）与未进文本层的块数（`blocks_without_characters`，扫描页的 OCR 文本不能作引用）、无主字符数（`unclaimed_chars`，表注等）、被解析器剔出文本的字形数（`unmapped_glyphs`）、解析来源（`parse`：整篇还是 N 段分块、以及为什么分块）、局部降级明细（`degradation`：丢弃块数与页码、降级页码、裁剪到页面范围的越界框数）；失败文档另有 `error`。`totals` 汇总 ok/failed/skipped，与入库清单的文档总数一致；控制台把有降级的文档另列为 `DEGRADED:` 行（仍算入库成功）。

## 问答

输入是 JSONL 问题文件（每行一个 JSON 对象，含 `question_id` 与 `question`），输出按同样的顺序每行一个答案对象（含答案、类型、数值/条目、逐字引用、用时与 token 数）：

```bash
uv run python run.py --input questions.jsonl --output answers.jsonl
```

这是主命令，仓库根目录的 `questions.jsonl` 就是它的输入：45 道测试题（8 道示例 + 37 道补充）由 标准答案集生成，可随时用 `uv run python -m prospectus_qa questions -o questions.jsonl` 再生。`answers.jsonl` 与它旁边的运行元信息 `answers.run.json` 是运行产物，已被忽略、不入库；元信息（profile、模型、配置摘要、代码版本，见“评估与复现”）让评估报告能说明这些答案是哪次运行、用什么产出的。

运行前须已完成入库（否则命令会提示先跑 `ingest run`），并已在 `.env` 中配好当前 profile 所需的凭据。每题先经意图路由（P1）：确定性门先行——招股书与数据库都无记录的公司零调用拒答，裸股票代码与基金名直接走数据库查询，其余由一次路由模型调用裁决 doc/sql/hybrid；`--routing doc_only` 可关闭数据库路径，回到纯文档行为。路由依赖实体链接：`uv run python -m prospectus_qa linking build` 从数据库派生"名称↔代码"底表（`artifacts/links/`），并为 80 家发行人起草链接写入 `config/entity_links.yaml`，人工把确认无误的条目标 `reviewed: true` 后问答才采用（重跑生成不覆盖已审条目）。数据集数据库全程只读（`mode=ro` 加连接级授权回调，整轮运行后哈希不变的断言在测试里），SQL 专员产出的最终查询原文写入答案的 `sql` 字段作为溯源；空结果如实拒答并附上证明为空的查询。

### 日志

每答完一题在标准输出打一行结论，下面缩进列出各角色实际调用的工具与参数：

```
[q3] number | route=doc | citations=1 | 22972 ms | tokens 29798/1180 | steps=12 searches=8 | 拟投入募集资金合计 93,869.10 万元
    specialist: search_doc_tool({"query": "募集资金"}); find_section_tool({"title": "募集资金运用"}); read_page_tool({"page_no": 309})
    answerer: calc_tool({"expression": "20414.58+10770.32"})
[s1] number | route=sql | citations=0 | 2569 ms | tokens 4303/407 | sql_queries=1 | 股票300672在2021年12月31日的收盘价为185.5元。
    sql_specialist: run_sql_tool({"query": "SELECT \"收盘价(元)\" FROM \"A股票日行情表\" …"})
```

sql 路由的题以 `sql_queries=N` 代替 steps/searches，缩进行列出 SQL 专员实际执行的查询；路由经模型裁决时另有一行 `router:` 摘要。SQL 冒烟题与其答案核对清单在 `questions/sql_smoke.jsonl` 与 `questions/sql_smoke_answers.jsonl`：

```bash
uv run python run.py --input questions/sql_smoke.jsonl --output /tmp/sql_smoke.jsonl
```

专员中途耗尽预算时结论行带 `STEP LIMIT`，管线带着已读到的证据继续作答。预算同时数请求和 token：专员最多 10 次请求、输入不超过 5 万 token，单份草稿最多 6 次请求、不超过 4 万——每次请求都会把已读的内容重发一遍，只数请求次数约束不了成本。token 数是这道题的实际账单：被预算截停的运行没有结果对象可读，用量取自每次请求前后的计量。

角色调用遇到端点侧的故障（超时、5xx）时逐次打印 `… attempt 1/3 failed`，最多尝试 3 次、间隔 5s/20s。两类情况不重试：管线自己的预算停止（专员 10 次请求、单份草稿 6 次），以及 SDK 已重试过仍然行为异常的模型——重复它们只会得到同样的结果。日志里若出现 `bad parameter or other API misuse`，那是 SQLite 的报错而不是模型端点的；它曾来自并行工具调用共用一条连接，按上面的每线程连接不应再出现。

### 留痕

每题的完整留痕默认写入 `artifacts/traces/<question_id>.json`；`--traces 目录` 可以改到别处（`make reproduce` 按 profile 与变体分目录，各次运行互不覆盖）。除路由、专员结论、证据 span、草稿、引用闸门与校验记录外，`log` 数组按时间顺序记录每次模型调用的完整提示词、每个工具调用的参数与返回摘要、以及每个角色的最终结构化输出——出问题看留痕即可定位，不需要重跑。

### 拒答语义

拒答是一等结果：未收录（路由失败）、未披露（招股意向书定价前不载的信息）、未能确认（检索充分但证据不足）、引用被全部剔除、校验两轮不通过，都会以 `refusal` 类型输出并说明原因，绝不编造。P1 新增的拒答与兜底：sql 路由上，查询无记录时拒答"数据库中无该记录"并在 `sql` 字段附上证明为空的查询；作答员给出的草稿若违反结构化字段纪律（list 不带 items、number 不带数值）或多口径不完整（合并/母公司只引一侧）、列表不完整（同层标题缺兄弟），由确定性检查返工一次，再犯即拒答。问题问的是招股意向书按性质不载的信息（发行价格、市盈率等）时，专员读到占位符（如“人民币【】元”）即停，直接按未披露拒答。引用一律取自页面文本层并经逐字校验；作答文本自称“未披露”而类型不是拒答的草稿会被强制改为拒答。

作答的两条纪律是引用必须覆盖答案与计算必须走确定性工具：答案里写到的每个数字、每个事实都要能在某条引用原文里找到（sql 路由以查询结果代替引用），校验员据此驳回，作答员要么扩大引用、要么删去引用之外的内容；涨跌幅、聚合、单位换算等派生数值一律来自 SQL 表达式或 `calc` 工具，不接受模型心算。

## 评估与复现

### 标准答案集

`questions/gold/` 下每个 `<子集>.jsonl` 是一个 gold 子集，每行一题：

| 字段 | 含义 |
|---|---|
| `question_id`、`question` | 题号与题面。复现时回答的题就是从这里导出的，不要另存一份题面 |
| `category` | `number` / `text` / `list` / `refusal` / `undisclosed` |
| `answer` | 标准答案的事实表述或拒答措辞，给人读，不参与打分 |
| `value`、`unit` | 数值题的标准值。`unit` 取 `元`/`万元`/`亿元`/`%`/`股`，计数没有单位时省略 |
| `alt_values` | 数值题可接受的其他标准值（招股书前后表述不一致时，如管理层分析与资产负债表各给一个数），共用 `unit`；任一命中即判对 |
| `items`、`aliases` | 列表题的条目，以及每个条目可接受的别名（如简称对应的全称） |
| `route` | 期望的路由：`doc` / `sql` / `hybrid`；两个来源都答不了的题（未收录）为 `none`，必填 |
| `check_sql` | 数据库题（`sql` / `hybrid`）的核对 SQL，可选。预测 SQL 的溯源以它在只读库上的结果为基准 |
| `citation_pages` | 引用允许落在的 PDF 物理页；为空表示未核对引用页 |
| `reviewed` | 人工是否已核对。未核对的行照常加载，报告里给出已核对的数量 |

加载器对形状严格：缺字段、内容与类别不符、不是 JSON 的行，都按“文件:行号”报错；`none` 路由只用于拒答题，`check_sql` 只属于 `sql` / `hybrid` 题。现有两个子集：`official.jsonl` 是 8 道自测题，`supplementary.jsonl` 是补充标注的 37 题（文档题 30：数值 12、事实 8、列表 6、未收录 2、未披露 2；数据库题 7：点查、聚合计数、双口径行业、空结果拒答、跨表计数、派生涨跌幅，以及一道 hybrid——招股书里的发行数量上限加数据库里的收盘价）。文档题的数值、条目与引用页对照 PDF 文本层核过，数据库题的标准值与核对 SQL 在只读的真实数据库上重放核过。新增一个子集就是新增一个 `*.jsonl` 文件，命令不需要改。

### 指标

全部取自答案的结构化字段，不看答案文本：

- 数值：相对误差不超过 0.5%（金额先统一换算成元），标准答案集的 `alt_values` 任一命中即对；
- 列表：按条目算 P/R/F1，规范化后精确匹配，别名算命中，同一金标条目至多命中一次；
- 引用正确率：引文在所标页逐字可寻、且该页在标准页内，按条和按题各报一个；
- 拒答 P/R：`refusal` 与 `undisclosed` 两类都算“应拒答”；
- 路由准确率：实际路由与 标准答案集的 `route` 一致的比例；
- SQL 溯源：`sql` / `hybrid` 答案的 `sql` 字段用问答同一套只读执行器在数据库上重放。gold 带 `check_sql` 时两条查询都跑，按同名列逐行比对；没有同名列时，预测结果里直接给出标准数值、或它读到的每个数都是核对 SQL 读到的数，也算一致。没有 `check_sql` 时结果里须含标准数值（金额按各货币单位）或列表条目。执行失败、结果不符、答案没带查询分别记 `failed` / `mismatch` / `missing`；
- 延迟均值与 P95、token 数，以及按价格表换算的成本。

数值判定与溯源判定分开报告：数值对而溯源不符的题数单独列出（`number_right_provenance_wrong`），不会因为查询不可验证就把数值判错，反之亦然。`sql` 路由的答案不带文档引用，引用指标对它不适用；`hybrid` 的引用照常按文档引用检查。

报告按（子集 × 类别）分片，并按（子集 × 路由）另给一组 `by_route`，另有一行总览；没配对上的 gold 与答案按题号列出，不悄悄丢弃。没有数据库时数据库题的溯源不判（`provenance.total` 为 0），并在标准错误上提示。

### 一条命令复现

```bash
make reproduce                  # 当前 profile、默认配置：回答全部 gold 题并评分
make reproduce SUBSET=official  # 只跑 8 道示例题
make compare                    # 三个变体依次跑一遍，并排输出
```

`make reproduce` 做三步：从 gold 导出题面 → `run.py` 作答 → `evaluate` 评分。结果在 `results/<profile>/<variant>/`：

| 文件 | 内容 |
|---|---|
| `questions.jsonl` | 本次回答的题面 |
| `answers.jsonl` | 答案，符合输出 schema |
| `answers.run.json` | 运行元信息，`run.py` 每次作答后写在答案旁边 |
| `report.json` | 指标报告，附带运行元信息（`run` 块）与本次评估的记录（`evaluation` 块） |

可以用 `PROFILE=`、`VARIANT=default|no_verifier|single_agent`、`ROUTING=auto|doc_only`、`SUBSET=` 覆盖；`doc_only` 的结果另起目录，不覆盖默认路由的结果。两个目标每次都会真的运行，托管 profile 会重新计费。

变体是 `run.py` 的开关，可以单独使用（可重复）：

```bash
uv run python run.py --input questions.jsonl --output answers.jsonl --variant verifier=off
```

| 变体 | 开关 | 含义 |
|---|---|---|
| `default` | 无 | 专员检索、作答员成稿、校验员复核 |
| `no_verifier` | `--variant verifier=off` | 不做校验复核，只靠引用闸门与确定性检查兜底 |
| `single_agent` | `--variant single_agent=on` | 一个 agent 同时读文档并成稿，作为对照基线 |
| 检索通道 | `retrieval=lexical` | 目前只有词法检索；向量混合检索押后，传入其他值会被拒绝 |

### 单独评分与并排对比

```bash
# 给一份答案打分：报告打印到标准输出，-o 另存
uv run python -m prospectus_qa evaluate --answers results/dashscope/default/answers.jsonl -o /tmp/report.json

# 命名变体并排：两张 Markdown 表（指标、各变体的运行信息），同时写 .json 与 .md
uv run python -m prospectus_qa compare \
  --variant default=results/dashscope/default/answers.jsonl \
  --variant no_verifier=results/dashscope/no_verifier/answers.jsonl \
  -o results/dashscope/compare.json

# 导出 标准答案集题面（即 run.py 的输入格式），--ids 可只导指定题做定向冒烟
uv run python -m prospectus_qa questions --subset official
uv run python -m prospectus_qa questions --subset supplementary --ids s31,s33,s37 -o /tmp/smoke.jsonl
uv run python -m prospectus_qa profile
```

评分命令的公共参数：`--标准答案集目录`（默认 `questions/gold`）、`--subset`（默认目录下全部 `*.jsonl`）、`--kb`（默认 `ingest.kb_path`；没有知识库时跳过引用检查并提示）、`--dataset-db`（默认 `dataset.dir` 下的数据库；只读，用于 SQL 溯源重放）、`--prices` 与 `--model`。

### 路由消融

`ROUTING=doc_only` 关掉数据库路径，回到纯文档行为；它的结果另起目录，可以直接和完整路由并排：

```bash
make reproduce ROUTING=doc_only
uv run python -m prospectus_qa compare \
  --variant auto=results/dashscope/default/answers.jsonl \
  --variant doc_only=results/dashscope/default_doc_only/answers.jsonl \
  -o results/dashscope/compare_routing.json
```

并排表多出两列：路由准确率与 SQL 溯源。`doc_only` 下数据库题（标准答案集的 `route` 为 `sql` / `hybrid`）路由必然不符，差值就是路由带来的增益。

### 运行元信息

`answers.run.json` 记录复现时必须对上的四件事：

- **profile**：名称与类型（hosted/local），chat 与 embed 端点的地址（去掉 userinfo 与 query），解码参数。用环境变量 `PROSPECTUS_QA_LLM_CHAT_BASE_URL` 覆盖的地址不写进记录，只记来源为“环境变量”和它的 sha256——两次运行仍能比对是否同一端点，地址本身留在 `.env` 里；
- **模型**：chat 与 embed 的模型名，以及覆盖了 chat 模型的角色（`role_models`）；
- **配置**：`settings.yaml`、`models.yaml`、`registry.yaml`、`entity_links.yaml` 与 `uv.lock` 的 sha256，以及本次的路由、生效的变体开关、知识库规模、题面文件的 sha256；
- **代码版本**：git 提交、工作树是否有未提交改动、分支，外加 Python 与平台版本。代码不在 git 工作树里（例如构建出的镜像）时取环境变量 `PROSPECTUS_QA_CODE_VERSION`，都没有则如实记为 unknown。

密钥不会进入记录：端点只写密钥所在环境变量的名字；`extra_body` 不重复记录，`models.yaml` 的摘要已经把它钉住。

`report.json` 的 `evaluation` 块记录这次评分本身：评估时间、评估代码版本、每个 标准答案集文件的 sha256 与已核对题数、知识库规模、价格表。答案旁边没有 `answers.run.json` 时照常打分，但 `run` 为 `null`，并提示报告无法说明这些答案是哪个 profile、模型与代码产出的。

### 成本

token 数始终上报；成本只在价格表里有对应模型时计算，否则为 `null`。价格表是 `config/prices.yaml`，单位为元/百万 token：

```yaml
prices:
  qwen4-35b-a3b:   # 键是 models.yaml 里的模型名，按实际成交价填写
    input: 0.0
    output: 0.0
```

默认按 `answers.run.json` 里的 chat 模型查价，`--model` 可以指定别的模型。角色模型覆盖不分开计价，全部按这一个模型的价格算。

## 配置

应用配置在 `config/settings.yaml`。环境变量可以覆盖其中的值：前缀是 `PROSPECTUS_QA_`，用 `__` 表示嵌套，例如 `PROSPECTUS_QA_DATASET__DIR` 指定数据集目录，`PROSPECTUS_QA_CONFIG_DIR` 指定配置目录。

凭据不写进任何纳入版本库的文件。它们放在仓库根目录的 `.env`（已被忽略）里，配置中只出现变量名，例如 `DASHSCOPE_API_KEY`。需要配哪些变量见模板 `.env.example`：复制为 `.env` 后填入自己的值即可。

## 模型

所有模型调用都走 OpenAI 兼容接口，通过 `config/models.yaml` 里的 profile 切换后端，不改代码。对话模型由 pydantic-ai 接入，向量模型由 OpenAI SDK 接入。解码固定为 temperature 0 加固定 seed（后端支持时），agent 循环中关闭思考模式，重试次数有上限。

| profile | 对话模型 | 向量模型 | 权重是否公开 | 用途 |
|---|---|---|---|---|
| `dashscope` | `qwen4-35b-a3b`（阿里云，按量付费） | `BAAI/bge-m3`（本地） | 是，Apache-2.0 | 开发期，没有 GPU 的机器 |
| `local` | `Qwen/Qwen3-14B-AWQ`（vLLM，本地） | `BAAI/bge-m3`（本地） | 是，Apache-2.0 | 目标机，RTX 4060 Ti 16GB |

切换 profile：修改 `active_profile`，或设置环境变量 `PROSPECTUS_QA_LLM_PROFILE`。接入地址同样可不改文件直接换：`PROSPECTUS_QA_LLM_CHAT_BASE_URL` 与 `PROSPECTUS_QA_LLM_EMBED_BASE_URL` 会覆盖 `models.yaml` 里所有 profile 的对应地址。托管模型为 qwen4-35b-a3b（35B MoE、激活 3B）：工具调用基准 9/10，高于 qwen3.7-flash 的 6/10（价格更高，曾因价格短暂试用 flash 后换回）；权重公开（Apache-2.0），必要时可自部署；对比数据见 `docs/spikes.md`。

## 开发命令

```bash
make test    # pytest
make lint   # ruff
```
