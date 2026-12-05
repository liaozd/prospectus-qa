# Spec Delta

## MODIFIED Requirements

### Requirement: gold 集格式
评估 SHALL 读取 JSONL 格式的 gold 集：每行包含 question_id、question、题目类别（number、text、list、refusal、undisclosed）、标准答案、路由类别（doc、sql、hybrid、none）与可选的标准引用页；数据库题的标准答案为数值或条目，可附核对 SQL。8 道官方自测题作为一个子集，补充标注题作为另一个子集。

#### Scenario: 加载 gold 集
- **WHEN** gold 集格式正确
- **THEN** 评估程序加载全部条目并识别其所属子集

#### Scenario: 格式错误
- **WHEN** gold 集中有一行缺少必需字段
- **THEN** 评估程序报错并指出行号

#### Scenario: 数据库题的 gold
- **WHEN** 一条 gold 为 sql 路由的数值题且附核对 SQL
- **THEN** 评估加载其标准数值与核对 SQL 用于判定

### Requirement: 引用正确率
一条文档引用在其片段能在所引页面上逐字找到、且（在给定标准引用页时）页码属于标准页时判为正确；sql 与 hybrid 路由答案的 SQL 溯源按"预测 SQL 可在只读源库上重放、且结果与答案数值一致"判为正确；系统 MUST 报告逐条引用的正确比例与整题引用全部正确的比例。

#### Scenario: 页码错误
- **WHEN** 某条引用的片段能在文档中找到，但不在其标注的页上
- **THEN** 该引用判为不正确

#### Scenario: SQL 重放不一致
- **WHEN** 某道 sql 题的预测 SQL 在只读源库上重放的结果与答案数值不一致
- **THEN** 该题的溯源判为不正确

### Requirement: 分组报告
指标 MUST 按子集（官方自测题、补充题）、题目类别与路由类别分别给出。

#### Scenario: 查看分组
- **WHEN** 评估在包含两个子集的 gold 集上运行
- **THEN** 报告分别给出两个子集的指标

#### Scenario: 按路由分组
- **WHEN** gold 集同时包含 doc 与 sql 路由的题
- **THEN** 报告分别给出各路由类别的指标

## ADDED Requirements

### Requirement: SQL 答案的判定途径
sql 路由的数值题 MUST 按答案数值与标准答案的相对误差判定；当 gold 附核对 SQL 时，评估 MUST 额外以只读方式重放预测 SQL 与核对 SQL，单独报告溯源一致性，不与数值判定混同。

#### Scenario: 数值对但溯源不符
- **WHEN** 预测数值在误差内，但其 sql 字段在只读源库上执行失败或结果不符
- **THEN** 数值判为正确，溯源一致性单独报告为不符
