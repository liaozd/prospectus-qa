# Spec Delta

## Purpose

对单份招股说明书的事实、数值、列表问题给出可逐字溯源的答案，并在知识库未收录或原文未披露时明确拒答。

## ADDED Requirements

### Requirement: 命令行接口
系统 SHALL 提供 `python run.py --input questions.jsonl --output answers.jsonl`：输入每行包含 question_id 与 question，输出逐行 JSON，行数与顺序和输入一致。

#### Scenario: 批量问答
- **WHEN** 输入文件有 8 道题
- **THEN** 输出文件有 8 行，第 n 行对应第 n 道题

### Requirement: 输出符合约定 schema
每一行输出 MUST 符合题目给定的 JSON schema：question_id、answer、answer_type（number、text、list、refusal）、value、items、citations、sql、route、confidence、latency_ms、tokens。本 change 中 route 只取 doc 或 none，sql 为 null。

#### Scenario: schema 校验
- **WHEN** 对一次完整运行的输出做 schema 校验
- **THEN** 每一行都通过

#### Scenario: 单题内部出错
- **WHEN** 某道题在处理中发生内部错误
- **THEN** 该题输出一行合法的拒答并说明原因，其余题目继续处理

### Requirement: 未收录公司拒答
当问题所指的公司在文档注册表中没有对应文档时，系统 MUST 输出 route 为 none 的拒答，说明知识库未收录，不带引用，并且不调用任何模型。

#### Scenario: 公司不在知识库
- **WHEN** 提问"湖南长远锂业股份有限公司本次发行股数是多少？"，而知识库没有该公司的招股书
- **THEN** 输出拒答，answer_type 为 refusal，route 为 none，citations 为空

#### Scenario: 只在别的文档中被提及
- **WHEN** 被问到的公司只在另一家公司的招股书中被顺带提及
- **THEN** 系统仍然拒答，不用别的公司的文档作答

### Requirement: 引用逐字可验证
每个非拒答答案 MUST 带至少一条引用，引用包含 doc_id、PDF 物理页码、印刷页码与原文片段；片段 MUST 能在所引页面上按既定的规范化规则逐字找到。

#### Scenario: 引用可回查
- **WHEN** 答案带有若干条引用
- **THEN** 每条引用的片段都能在其标注的页面上逐字匹配到

#### Scenario: 模型改写了原文
- **WHEN** 模型给出的引用片段与原文不完全一致
- **THEN** 系统将其替换为内容库中可验证的片段或丢弃该引用，不输出无法验证的引用

### Requirement: 未披露信息识别
当公司文档存在但其中没有披露所问信息时，系统 MUST 拒答并在答案中说明"未披露"。

#### Scenario: 招股意向书中的发行价格
- **WHEN** 提问某公司的每股发行价格，而该公司文档是招股意向书
- **THEN** 输出拒答，答案说明该文档未披露发行价格

### Requirement: 数值答案
数值类答案 MUST 填写 value.number 与 value.unit（元、万元、亿元、% 或股）；所有算术与单位换算 MUST 由确定性工具完成，不依赖模型心算。

#### Scenario: 单位换算
- **WHEN** 原文以万元给出某金额，而答案需要以元表示
- **THEN** 换算由工具完成，结果准确

#### Scenario: 表格求和
- **WHEN** 答案需要对表格中若干行的数值求和
- **THEN** 求和由工具完成，并带有各行的引用

### Requirement: 列表答案
列表类答案 MUST 填写 items，并在 answer 中写明条目数；条目取自文档的章节结构。

#### Scenario: 列出全部风险因素
- **WHEN** 提问列出某公司招股书披露的全部风险因素
- **THEN** items 为风险因素章节下的各条标题，answer 中给出条目数

### Requirement: 独立的证据校验
答案输出前 MUST 经过与生成相互独立的校验步骤：校验只依据问题、答案草稿与所引片段判断是否支持；不支持的答案最多返工一次，仍未通过则拒答或降低置信度并标注。

#### Scenario: 引文不支持答案
- **WHEN** 草稿答案与所引片段的内容不符
- **THEN** 校验拒绝该草稿，系统返工或转为拒答

#### Scenario: 返工次数受限
- **WHEN** 返工一次后仍未通过校验
- **THEN** 系统不再继续返工，输出拒答或带低置信度的答案

### Requirement: 按题计量用量
每道题的 tokens MUST 为该题全部模型调用的输入与输出 token 之和，latency_ms MUST 为该题的端到端耗时。

#### Scenario: 多次模型调用
- **WHEN** 一道题触发了 3 次模型调用
- **THEN** 该题的 tokens 等于 3 次调用之和，latency_ms 覆盖全部调用

### Requirement: 确定性解码默认开启
模型调用默认 MUST 使用 temperature 0，并在后端支持时使用固定随机种子。

#### Scenario: 查看默认配置
- **WHEN** 用户查看默认运行配置
- **THEN** temperature 为 0，种子为固定值

### Requirement: 容器化运行
问答命令 SHALL 能通过 Docker Compose 以相同的参数与目录约定运行。

#### Scenario: 在容器中问答
- **WHEN** 通过 Docker Compose 运行问答命令并指定输入与输出文件
- **THEN** 输出与直接运行命令的 schema 相同

### Requirement: 每题留痕
每道题处理完后系统 MUST 留下可读的执行记录，包括模型调用、工具调用与用量。

#### Scenario: 排查错误
- **WHEN** 某题答案不符合预期
- **THEN** 可以在该题的执行记录中看到每一步的输入摘要、工具调用与输出
