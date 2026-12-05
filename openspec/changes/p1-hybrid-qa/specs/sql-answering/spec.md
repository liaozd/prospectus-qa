# Spec Delta

## Purpose

以只读、经安全校验的 SQL 回答数据库问题：SQL 专员迭代生成查询，最终 SQL 原文作为答案溯源进入输出，空结果如实拒答。

## ADDED Requirements

### Requirement: 只读执行
问答与评估期间数据库 MUST 以只读方式打开，并以连接级授权回调拒绝一切写操作、PRAGMA 与 ATTACH；任何命令不得改动源库文件。

#### Scenario: 写语句被拒
- **WHEN** SQL 专员提交一条 UPDATE 或 DELETE
- **THEN** 语句被拒绝执行，拒绝原因反馈给专员

#### Scenario: 源库不变
- **WHEN** 一轮问答结束后校验源库文件
- **THEN** 文件未发生任何改动

### Requirement: SQL 安全校验
每条提交执行的 SQL MUST 先通过校验：单条语句、根语句仅 SELECT、引用的表限于数据集十张表的白名单；执行层以语句超时与返回行数上限兜底；校验或执行失败的原因 MUST 反馈给专员，语句不执行或中止。

#### Scenario: 多语句被拒
- **WHEN** 提交"SELECT 1; DROP TABLE x"
- **THEN** 校验以仅允许单条语句为由拒绝，无任何执行

#### Scenario: 白名单之外被拒
- **WHEN** 语句引用白名单之外的表或视图，或带 PRAGMA、ATTACH
- **THEN** 校验拒绝并说明原因

#### Scenario: 超时兜底
- **WHEN** 一条查询超过语句超时上限
- **THEN** 执行中止，超时原因反馈给专员

### Requirement: SQL 专员循环
SQL 专员 MUST 持有"执行校验过的 SQL"一个工具，提示包含十张表的字段概要与少量样本行；执行错误与行数信息反馈给专员迭代修正；专员的请求数与输入 token 有预算上限。

#### Scenario: 错误反馈迭代
- **WHEN** 专员第一版 SQL 校验失败或执行报错
- **THEN** 错误原因回给专员，其修正后重新执行

#### Scenario: 超出预算
- **WHEN** 专员超出请求或 token 预算仍未得到可用结果
- **THEN** 该题拒答并说明数据库查询未完成

### Requirement: 结果数值的确定性计算
对查询结果的涨跌幅、增长率、合计、比例、平均等派生数值 MUST 由确定性计算工具完成，不依赖模型心算。

#### Scenario: 涨停天数
- **WHEN** 问题要求某股票某年度的涨停天数
- **THEN** 逐日判定与计数由确定性工具完成，答案带计算说明

### Requirement: 结果纪律与溯源
最终采用的 SQL MUST 原文写入答案的 sql 字段；sql 路由的非拒答答案不带文档引用，溯源即 sql 字段；数值结果遵守 value 的单位枚举。

#### Scenario: sql 字段溯源
- **WHEN** 一道 sql 路由的题正常作答
- **THEN** 答案的 sql 字段为最终查询原文，citations 为空

#### Scenario: 单位
- **WHEN** 查询结果为以元计的金额
- **THEN** value.unit 按作业单位枚举填写

### Requirement: 空结果语义
查询无记录时系统 MUST 拒答并说明数据库无该记录，sql 字段仍写明证明为空的查询原文。

#### Scenario: 无行情记录
- **WHEN** 查询某股票某日的行情而该日无记录
- **THEN** 输出拒答并说明无记录，sql 字段带该查询

### Requirement: SQL 步骤留痕
每轮提交的 SQL、校验结果、返回行数与执行错误 MUST 记入该题留痕。

#### Scenario: 排查 SQL 题
- **WHEN** 检查一道 sql 路由题的留痕
- **THEN** 可见每轮提交的 SQL 与执行结果摘要
