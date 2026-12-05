# Proposal

## Why

面试作业题 2 要求在 80 份招股说明书 PDF 与基金数据库之上，交付一个可溯源、能拒答、输出结构化的问答 Agent，并且所有数字（准确率、耗时、成本）能用提交的代码一键复现。仓库目前只有原始数据集，没有任何代码。本 change 建立 P0 的完整链路（入库、问答、评估）和可复现的运行底座，后续 P1 能力在其上增量添加。

## What Changes

- 新建 uv 管理的 Python 项目与 Docker Compose 运行底座：开发机（arm64、无 GPU）走 API profile，目标机（x86_64、RTX 4060 Ti 16GB）走本地模型 profile。
- 新增数据集管理：数据目录不进 git，首次使用时自动探测并下载缺失部分。
- 新增入库流水线：80 份 PDF 解析为统一的结构化知识库，包括结构化表格、跨页表合并、物理页码与印刷页码、章节层级、文档注册表。
- 新增问答命令 `python run.py --input questions.jsonl --output answers.jsonl`，逐行输出符合题目 JSON Schema 的答案，带逐字可验证的引用和明确的拒答。
- 新增多 agent 角色拓扑的最小形态：解析与路由、文档专员、作答、校验员，每个角色只持有少量工具。SQL 专员不在本 change。
- 新增可配置的模型接入模块：OpenAI 兼容协议、profile 切换、按题计量 token 与延迟。
- 新增评估程序与 gold 集：8 道自测题加补充标注题，输出题目要求的全部指标，一条命令复现。
- 新增交付物：`README.md`、`results/`、根目录 `design.md`。

范围说明：

- P1.2 的确定性计算以最小形式包含（单位换算、四则与百分比），因为数值题的 `value` 字段离不开它。
- P1.5 的评估程序包含在内，因为“一键复现”是交付前提。
- 不在本 change、留给后续 change 的内容：P1.1 意图路由中的 SQL 与混合路径、Text-to-SQL 安全执行、实体链接、SQL 专员 agent；P1.4 多口径处理；P1.3 的进一步增强。

## Capabilities

### New Capabilities

- `dataset-management`: 保证源数据集在本地可用。按清单探测、首次使用自动下载、完整性校验、可按组件惰性获取。
- `prospectus-ingestion`: 把招股书 PDF 转成可溯源的结构化知识库。页级定位、结构化表格与跨页合并、章节层级、文档注册表、可断点续跑的入库。
- `traceable-qa`: 对单文档的事实、数值、列表问题给出带逐字引用的答案；对未收录公司与未披露信息明确拒答；按约定 schema 逐行输出。
- `llm-providers`: 以可配置、可替换的方式接入对话与向量模型，并按题计量用量。
- `qa-evaluation`: 在 gold 集上计算题目要求的指标，并支持一条命令复现。

### Modified Capabilities

无。项目此前没有任何规格。

## Impact

- **代码**：新增 `pyproject.toml`、`uv.lock`、`run.py`、`src/prospectus_qa/`（config、llm、ingest、storage、retrieval、agent、tools、eval、cli）、`docker-compose.yml` 与镜像构建文件、`Makefile`。
- **依赖**：pydantic-ai（Spike A 已通过）、openai、MinerU 4.3、pypdfium2、sqlite-vec。vLLM 以容器形式提供本地推理，不是 Python 依赖。MinerU 是 Apache-2.0 加附加条款，pypdfium2 是 BSD-3-Clause，README 中说明。
- **数据**：约 2.9 GB 数据集与入库产物只存在本地，均不进 git。
- **运行环境**：开发机为 Mac mini（M4、16GB、arm64），问答与评估通过 API profile 运行，入库只跑少量样本。目标机为 Ubuntu 加 RTX 4060 Ti 16GB，承担全量入库与本地模型推理。
- **主要风险**：全量解析耗时未知；本地 14B 级模型的工具调用可靠性；temperature 0 下的输出质量；入库产物跨机器不完全可复现，以“版本固定的产物加可复现的指标”应对。
