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

## 配置

应用配置在 `config/settings.yaml`。环境变量可以覆盖其中的值：前缀是 `PROSPECTUS_QA_`，用 `__` 表示嵌套，例如 `PROSPECTUS_QA_DATASET__DIR` 指定数据集目录，`PROSPECTUS_QA_CONFIG_DIR` 指定配置目录。

凭据不写进任何纳入版本库的文件。它们放在仓库根目录的 `.env`（已被忽略）里，配置中只出现变量名，例如 `DASHSCOPE_API_KEY`。需要配哪些变量见模板 `.env.example`：复制为 `.env` 后填入自己的值即可。

## 模型

所有模型调用都走 OpenAI 兼容接口，通过 `config/models.yaml` 里的 profile 切换后端，不改代码。对话模型由 pydantic-ai 接入，向量模型由 OpenAI SDK 接入。解码固定为 temperature 0 加固定 seed（后端支持时），agent 循环中关闭思考模式，重试次数有上限。

| profile | 对话模型 | 向量模型 | 权重是否公开 | 用途 |
|---|---|---|---|---|
| `dashscope` | `qwen4-35b-a3b`（阿里云百炼托管） | `BAAI/bge-m3`（本地） | 是：`Qwen/Qwen4-35B-A3B`，Apache-2.0 | 开发期，没有 GPU 的机器 |
| `local` | `Qwen/Qwen3-14B-AWQ`（vLLM，本地） | `BAAI/bge-m3`（本地） | 是，Apache-2.0 | 目标机，RTX 4060 Ti 16GB |

切换 profile：修改 `active_profile`，或设置环境变量 `PROSPECTUS_QA_LLM_PROFILE`。接入地址同样可不改文件直接换：`PROSPECTUS_QA_LLM_CHAT_BASE_URL` 与 `PROSPECTUS_QA_LLM_EMBED_BASE_URL` 会覆盖 `models.yaml` 里所有 profile 的对应地址。托管模型已选定 qwen4-35b-a3b：其余五个开源候选因账号“仅使用免费额度”模式在两个端点上均 403，无法参与对比（开通后可用 `scripts/spike_model_selection.py` 补跑），依据见 `docs/spikes.md`。

## 开发命令

```bash
make test    # pytest
make lint   # ruff
```
