# Spec Delta

## MODIFIED Requirements

### Requirement: 输出符合约定 schema
每一行输出 MUST 符合题目给定的 JSON schema：question_id、answer、answer_type（number、text、list、refusal）、value、items、citations、sql、route、confidence、latency_ms、tokens。route 在 doc、sql、hybrid、none 中取值；sql 字段在 sql 与 hybrid 路由下为最终采用的 SQL 原文，其余为 null。

#### Scenario: schema 校验
- **WHEN** 对一次完整运行的输出做 schema 校验
- **THEN** 每一行都通过

#### Scenario: 单题内部出错
- **WHEN** 某道题在处理中发生内部错误
- **THEN** 该题输出一行合法的拒答并说明原因，其余题目继续处理

#### Scenario: 数据库作答的字段
- **WHEN** 一道题由数据库作答
- **THEN** route 为 sql，sql 字段为非空查询原文

### Requirement: 未收录公司拒答
当一道题被路由为需要招股书内容、而所指公司在文档注册表中没有对应文档时，系统 MUST 拒答并说明知识库未收录该公司的招股书，route 为 none，不带引用；当所指公司在招股书与数据库中都无记录时，这一拒答 MUST 不调用任何模型。

#### Scenario: 公司不在知识库
- **WHEN** 提问"湖南长远锂业股份有限公司本次发行股数是多少？"，而该公司的招股书与数据库都无记录
- **THEN** 输出拒答，answer_type 为 refusal，route 为 none，citations 为空，全程零模型调用

#### Scenario: 库内有记录的非语料公司
- **WHEN** 提问某公司的招股书内容，其招股书未收录而数据库有该公司的行情记录
- **THEN** 系统拒答并说明招股书未收录，不因数据库有行情而改答行情数据

#### Scenario: 只在别的文档中被提及
- **WHEN** 被问到的公司只在另一家公司的招股书中被顺带提及
- **THEN** 系统仍然拒答，不用别的公司的文档作答

### Requirement: 引用逐字可验证
每个非拒答答案的溯源 MUST 按其路由成立：doc 路由的答案带至少一条文档引用，引用包含 doc_id、PDF 物理页码、印刷页码与原文片段，片段 MUST 能在所引页面上按既定的规范化规则逐字找到；sql 路由的答案以 sql 字段（最终查询原文）溯源，不带文档引用；hybrid 的答案对招股书事实带文档引用、对数据库事实以 sql 字段溯源。

#### Scenario: 引用可回查
- **WHEN** 答案带有若干条引用
- **THEN** 每条引用的片段都能在其标注的页面上逐字匹配到

#### Scenario: 模型改写了原文
- **WHEN** 模型给出的引用片段与原文不完全一致
- **THEN** 系统将其替换为内容库中可验证的片段或丢弃该引用，不输出无法验证的引用

#### Scenario: sql 路由无文档引用
- **WHEN** 一道 sql 路由的非拒答答案通过 schema 与纪律校验
- **THEN** 其 citations 为空，溯源在 sql 字段

### Requirement: 列表答案
列表类答案 MUST 填写 items，并在 answer 中写明条目数；条目取自文档的章节结构；当证据簿中已有被询问章节的完整子树时，答案 MUST 与子树的条目集一致，缺失条目由确定性校验拦下并返工补全，仍未补全则拒答。

#### Scenario: 列出全部风险因素
- **WHEN** 提问列出某公司招股书披露的全部风险因素
- **THEN** items 为风险因素章节下的各条标题，answer 中给出条目数

#### Scenario: 部分列举被拦
- **WHEN** 证据含某章节的完整子树（N 个条目）而草稿只列出其中一部分
- **THEN** 确定性校验失败，返工补全，仍缺则拒答

## ADDED Requirements

### Requirement: 多口径披露
当同一概念存在多种口径（合并报表与母公司报表、不同的报告类型、中信与申万等行业分类标准）且口径会改变数值或归类时，答案 MUST 指出差异、分别给出各口径的数值，每个数值带各自的溯源（文档口径带文档引用，数据库口径随 sql 字段可复核）；证据中仅存在一种口径时允许单值作答，但 MUST 注明口径。

#### Scenario: 合并与母公司
- **WHEN** 提问某公司 2016 年营业收入，招股书中合并与母公司口径都有披露
- **THEN** 答案分别给出两个口径的数值与各自引用

#### Scenario: 行业分类标准
- **WHEN** 提问某股票的一级行业归属而未指明分类标准
- **THEN** 答案分别给出中信与申万口径的行业名称

#### Scenario: 单口径作答
- **WHEN** 证据中只存在合并口径的收入
- **THEN** 答案给出该口径数值并注明其为合并口径
