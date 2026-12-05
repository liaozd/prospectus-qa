# prospectus-qa

面向招股说明书的可溯源问答 Agent，是“Agent 工程能力考核”题 2 的实现。输入 JSONL 格式的问题，逐行输出带逐字引用的结构化答案。

项目正在按 `openspec/changes/p0-traceable-qa/` 的任务清单开发，本 README 只记录已经可用的部分。

## 运行环境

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
| `docs` | 80 份招股说明书 PDF 与主办方解析的 txt | 约 600 MB | 入库与问答 |
| `questions` | 原比赛的 1000 道初赛题 | 0.1 MB | 自测 |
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

# 从头重建知识库
uv run python -m prospectus_qa ingest run --force
```

断点续跑有两层：已入库的文档直接跳过；已完成的 MinerU 解析缓存在 `artifacts/parse/<doc_id>/` 下，重跑不会重新解析。单个文档失败不影响其余文档，结束后的审计报告（`artifacts/ingest-report.json`）逐文档记录状态与统计，失败的原因也在其中。

解析用 MinerU 4.3 的 `basic` 档加 `--ocr-mode txt`（有文本层的 PDF 不跑 OCR，实测约 1.8 页/秒；档位与速度的实测见 `docs/spikes.md`）。解析参数全部显式传入，模型源固定 ModelScope，遥测与版本检查关闭，不调用任何 LLM——入库产物是确定性的，同版本同档位重新解析逐字节相同。

知识库的检索单元是正文块（页眉、页码、目录条目、标题与表格不进全文索引）。因此专员的工具除全文检索外还有按标题定位章节的 `find_section`，以及读取行式存储表格的 `read_table`；读页面时每个表格块带着自己的 `table_no`，页面带着它上方的最近几个章节标题（财务报表分合并与母公司两种口径，页面上未必写明，章节里写着）。全文索引按三字切分，少于三个字的检索词改为对该文档做线性扫描。每个块带 span 标识（`doc_id`、物理页码、块号）与其在页文本中的字符区间，引用从区间原文复制，按统一的规范化规则逐字校验。

知识库对每个线程各开一条 SQLite 连接。模型一次请求可以并行发起多个工具调用，它们在不同线程里同时执行；共用一条连接时 SQLite 会报 `bad parameter or other API misuse`，或者更糟——静默返回空结果。

审计报告字段：逐文档的 `doc_id`、`source_file`、`status`（ok/failed/skipped）、页数与块数等统计（`stats`）、块文本保真率（`fidelity_rate`）与未进文本层的块数（`blocks_without_characters`，扫描页的 OCR 文本不能作引用）、无主字符数（`unclaimed_chars`，表注等）；失败文档另有 `error`。`totals` 汇总 ok/failed/skipped，与入库清单的文档总数一致。

## 问答

输入是 JSONL 问题文件（每行一个 JSON 对象，含 `question_id` 与 `question`），输出按同样的顺序每行一个答案对象（含答案、类型、数值/条目、逐字引用、用时与 token 数）：

```bash
uv run python run.py --input questions.jsonl --output answers.jsonl
```

运行前须已完成入库（否则命令会提示先跑 `ingest run`），并已在 `.env` 中配好当前 profile 所需的凭据。问题中出现的公司先经注册表路由：未收录的公司直接以“未收录”拒答，不产生任何模型调用。

### 日志

每答完一题在标准输出打一行结论，下面缩进列出各角色实际调用的工具与参数：

```
[q3] number | citations=1 | 22972 ms | tokens 29798/1180 | steps=12 searches=8 | 拟投入募集资金合计 93,869.10 万元
    specialist: search_doc_tool({"query": "募集资金"}); find_section_tool({"title": "募集资金运用"}); read_page_tool({"page_no": 309})
    answerer: calc_tool({"expression": "20414.58+10770.32"})
```

专员中途耗尽预算时结论行带 `STEP LIMIT`，管线带着已读到的证据继续作答。预算同时数请求和 token：专员最多 10 次请求、输入不超过 5 万 token，单份草稿最多 6 次请求、不超过 4 万——每次请求都会把已读的内容重发一遍，只数请求次数约束不了成本。token 数是这道题的实际账单：被预算截停的运行没有结果对象可读，用量取自每次请求前后的计量。

角色调用遇到端点侧的故障（超时、5xx）时逐次打印 `… attempt 1/3 failed`，最多尝试 3 次、间隔 5s/20s。两类情况不重试：管线自己的预算停止（专员 10 次请求、单份草稿 6 次），以及 SDK 已重试过仍然行为异常的模型——重复它们只会得到同样的结果。日志里若出现 `bad parameter or other API misuse`，那是 SQLite 的报错而不是模型端点的；它曾来自并行工具调用共用一条连接，按上面的每线程连接不应再出现。

### 留痕

每题的完整留痕写入 `artifacts/traces/<question_id>.json`，与答案文件一同保存。除路由、专员结论、证据 span、草稿、引用闸门与校验记录外，`log` 数组按时间顺序记录每次模型调用的完整提示词、每个工具调用的参数与返回摘要、以及每个角色的最终结构化输出——出问题看留痕即可定位，不需要重跑。

### 拒答语义

拒答是一等结果：未收录（路由失败）、未披露（招股意向书定价前不载的信息）、未能确认（检索充分但证据不足）、引用被全部剔除、校验两轮不通过，都会以 `refusal` 类型输出并说明原因，绝不编造。问题问的是招股意向书按性质不载的信息（发行价格、市盈率等）时，专员读到占位符（如“人民币【】元”）即停，直接按未披露拒答。引用一律取自页面文本层并经逐字校验；作答文本自称“未披露”而类型不是拒答的草稿会被强制改为拒答。

作答的一条纪律是引用必须覆盖答案：答案里写到的每个数字、每个事实都要能在某条引用原文里找到，校验员据此驳回，作答员要么扩大引用、要么删去引用之外的内容。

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
