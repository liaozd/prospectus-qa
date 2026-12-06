# prospectus-qa 设计说明

## 快速开始

```bash
uv run python run.py --input questions.jsonl --output answers.jsonl
```

这是主命令。仓库根目录的 `questions.jsonl` 是输入（默认8道示例题），`answers.jsonl` 是输出。如需运行全部45道测试题（8道示例+37道补充），可从 标准答案集生成：`uv run python -m prospectus_qa questions -o questions.jsonl`。

## 概述

prospectus-qa 是一个面向中文招股说明书 PDF 的可溯源问答 Agent 系统。输入 JSONL 格式的问题，输出带逐字引用的结构化答案。系统通过三阶段流水线实现：数据录入（PDF → 知识库）、意图路由（文档/数据库/混合）、问答执行（检索 → 作答 → 校验）。

## 架构设计

### 整体架构

```
┌─────────────────┐
│   PDF 数据集     │
│  (80 份招股书)   │
└────────┬────────┘
         │
         ▼
┌─────────────────────────────────┐
│      入库流水线 (ingest/)        │
│  MinerU 解析 → 契约转换 → SQLite │
└────────┬────────────────────────┘
         │
         ▼
┌─────────────────────────────────┐
│      知识库 (SQLite)            │
│  正文块索引 | 章节树 | 表格       │
└────────┬────────────────────────┘
         │
         ▼
┌─────────────────────────────────┐
│      问答流水线 (agent/)         │
│  路由 → 专员 → 作答员 → 校验员    │
└─────────────────────────────────┘
```

### 分层设计

1. **数据层** (`src/prospectus_qa/ingest/`)
   - PDF 解析：MinerU 4.3（独立进程，basic 档 + txt 模式）
   - 契约转换：`ParsedDocument` 统一解析结果（`contract.py`）
   - 文本提取：pypdfium2 提取 PDF 文本层作为引用源（`page_text.py`）
   - 知识库：SQLite 存储，每线程独立连接（`storage/kb.py`）

2. **路由层** (`src/prospectus_qa/agent/router.py`, `routing.py`)
   - 公司路由：基于注册表匹配问题中的公司名（`routing.py`）
   - 意图路由：确定性门 + 路由模型，裁决 doc/sql/hybrid/none（`router.py`）

3. **Agent 层** (`src/prospectus_qa/agent/roles.py`, `pipeline.py`)
   - 专员：5 个阅读工具，检索证据（`roles.py`）
   - 作答员：基于证据草拟答案 + calc 工具（`roles.py`）
   - 校验员：复核草稿，可驳回一次（`roles.py`）
   - SQL 专员：数据库查询专用（`sql.py`）
   - 管线：状态机，预算控制，重试机制（`pipeline.py`）

4. **评估层** (`src/prospectus_qa/eval/`)
   - Gold 集管理：`questions/gold/` 下的 JSONL 文件
   - 指标计算：数值误差、列表 P/R/F1、引用正确率、路由准确率、SQL 溯源

## 数据录入

### 解析流程

```
PDF → MinerU (mineru-kit parse) → structured_content.json
     ↓
契约转换 (contract.py) → ParsedDocument
     ↓
文本层提取 (page_text.py) → canonical page text
     ↓
规则层处理
  - 表格合并 (merge.py)
  - 章节树构建 (sections.py)
  - 页码标注 (page_labels.py)
     ↓
SQLite 知识库 (kb.py)
```

### 关键设计决策

1. **双文本源**：解析器文本（MinerU 渲染）用于检索，页面文本层（pypdfium2）用于引用校验。原因：MinerU 会重写标点、偶尔丢字符（保真率约 94.1%），而引用必须逐字可验证。

2. **局部降级**：版面块违反契约时丢弃该块（文字仍作为"无主块"保留），页面无法对齐时降级为无版面归属。文档级不变量（页数、页序、文本层缺失、旋转）失败则整篇拒收。

3. **断点续跑**：
   - 已入库文档跳过
   - 完成解析的 zip 缓存（`artifacts/parse/<doc_id>/<doc_id>.zip`）
   - 超时自动分块（默认 120 页/块），块缓存独立存储

4. **每线程连接**：SQLite 连接不跨线程共享，避免 `bad parameter or other API misuse` 错误。

### 契约设计

`ParsedDocument` 是解析器的统一输出接口，包含：
- `ParsedPage`：物理页（从 1 编号）、尺寸、块列表
- `ParsedBlock`：块类型（TEXT/TITLE/TABLE/IMAGE 等）、文本、边界框、级别、表格
- `ParserInfo`：解析器名称、版本、选项

## Agent 设计

### 角色分工

```
问题输入
   │
   ▼
┌──────────────┐
│  意图路由器   │ ← 确定性门 + 路由模型
│  (router)    │   决裁：doc/sql/hybrid/none
└──────┬───────┘
       │
       ├─→ doc 路径 ──┐
       │              │
       ├─→ sql 路径 ──┤
       │              │
       └─→ hybrid ────┤
                      │
       ┌──────────────▼──────────────┐
       │  专员 (specialist)          │
       │  5 个工具：                 │
       │  - search_doc_tool          │
       │  - find_section_tool        │
       │  - list_section_tool        │
       │  - read_page_tool           │
       │  - read_table_tool          │
       │  输出：SpecialistReport     │
       └──────────────┬──────────────┘
                      │
                      ▼
       ┌──────────────┐
       │  作答员      │
       │  (answerer)  │
       │  工具：calc │
       │  输出：Draft │
       └──────┬───────┘
              │
              ▼
       ┌──────────────┐
       │  引用闸门    │
       │  (gate)      │
       │  逐字校验    │
       └──────┬───────┘
              │
              ▼
       ┌──────────────┐
       │  校验员      │
       │  (verifier)  │
       │  可驳回一次   │
       └──────┬───────┘
              │
              ▼
       答案输出
```

### 工具设计

专员的 5 个阅读工具：

1. **search_doc_tool**：全文检索正文块（3-6 字关键词，最多 5 条命中）。标题和表格不进索引。
2. **find_section_tool**：按标题查找章节（如"风险因素"、"发行概况"）。
3. **list_section_tool**：列出章节及其子章节的层级结构。
4. **read_page_tool**：读取页面块，返回表格的 `table_no`。
5. **read_table_tool**：按 `table_no` 读取表格行，支持关键词过滤。

### 预算控制

- **专员**：最多 10 次请求，输入不超过 5 万 token
- **作答员**：最多 6 次请求，输入不超过 4 万 token
- **单次草稿**：最多 6 次请求

原因：每次请求会重发已读内容，只数请求次数约束不了成本。

### 拒答语义

拒答是一等结果，分为：

1. **未收录**：路由失败，招股书和数据库都无该公司记录
2. **未披露**：招股意向书按性质不载的信息（发行价格、市盈率等）
3. **未能确认**：检索充分但证据不足
4. **引用被全部剔除**：引用闸门校验失败
5. **校验两轮不通过**：校验员驳回后仍不合格
6. **数据库空结果**：SQL 查询无记录，附上证明为空的查询

### 纪律检查

1. **引用覆盖**：答案里的每个数字、每个事实都要在引用原文里找到
2. **计算确定性**：涨跌幅、聚合、单位换算等必须走 SQL 表达式或 `calc` 工具
3. **结构化字段纪律**：
   - list 必须带 items
   - number 必须带数值
   - 多口径不完整（合并/母公司只引一侧）
   - 列表不完整（同层标题缺兄弟）

## 路由设计

### 三层决策

1. **确定性门**（零模型调用）：
   - 语料有发行人 + 数据库无链接 → doc
   - 裸股票代码或基金名 → sql
   - 语料和数据库都无记录 → none

2. **路由模型**（一次调用）：
   - 输入：问题 + 语料命中 + 数据库解析
   - 输出：doc/sql/hybrid/none + reason

3. **回退机制**：
   - 路由模型失败 → 按确定性解析回退

### 实体链接

从数据库派生"名称↔代码"底表（`artifacts/links/`），为 80 家发行人起草链接写入 `config/entity_links.yaml`。人工把确认无误的条目标 `reviewed: true` 后问答才采用。

## 知识库设计

### 检索单元

- **正文块**：唯一进全文索引的单元
- **章节树**：按标题定位章节
- **表格**：行式存储，按 `table_no` 读取

### 索引策略

- 三字切分 trigram 索引
- 少于三个字的检索词改为线性扫描

### 引用机制

- 引用从页面文本层复制，按字符区间定位
- 逐字校验：`text.is_verbatim` 是唯一定义
- 字符区间按文本位置查（pdfium 的字形表与文本串是两套索引）

## 变体设计

| 变体 | 开关 | 含义 |
|------|------|------|
| default | 无 | 专员检索、作答员成稿、校验员复核 |
| no_verifier | `--variant verifier=off` | 不做校验复核 |
| single_agent | `--variant single_agent=on` | 一个 agent 同时读文档并成稿 |

## 模型配置

### Profile 切换

- `dashscope`：托管服务（阿里云），qwen4-35b-a3b（35B MoE，激活 3B）
- `local`：本地部署，Qwen/Qwen3-14B-AWQ（RTX 4060 Ti 16GB）

### 解码参数

- temperature: 0.0（确定性）
- seed: 42（可复现）
- 思考模式：agent 循环中关闭（降低延迟和 token 消耗）

### 向量模型

- BAAI/bge-m3（本地运行）
- 端点：http://127.0.0.1:8001/v1

## 复现命令

```bash
# 全量复现（默认8道示例题，或用 标准答案集生成45道测试题）
make reproduce

# 只跑 8 道示例题
make reproduce SUBSET=official

# 三个变体并排对比
make compare

# 单独评分
uv run python -m prospectus_qa evaluate --answers results/dashscope/default/answers.jsonl
```

结果目录：`results/<profile>/<variant>/`，包含：
- `questions.jsonl`：题面
- `answers.jsonl`：答案
- `answers.run.json`：运行元信息（profile、模型、配置摘要、代码版本）
- `report.json`：指标报告
