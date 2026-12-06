# Spec Delta

## MODIFIED Requirements

### Requirement: gold 集格式
评估 SHALL 读取 JSONL 格式的 gold 集：每行包含 question_id、question、题目类别（number、text、list、refusal、undisclosed、comparison）、标准答案、路由类别（doc、sql、hybrid、none）与可选的标准引用页；数据库题的标准答案为数值或条目，可附核对 SQL；比较题的标准答案 MUST 逐公司给出公司名、标准数值与单位以及该公司的标准引用页，并可附标准比较结论。8 道官方自测题作为一个子集，补充标注题作为另一个子集，比较题作为又一个子集。

#### Scenario: 加载 gold 集
- **WHEN** gold 集格式正确
- **THEN** 评估程序加载全部条目并识别其所属子集

#### Scenario: 格式错误
- **WHEN** gold 集中有一行缺少必需字段
- **THEN** 评估程序报错并指出行号

#### Scenario: 数据库题的 gold
- **WHEN** 一条 gold 为 sql 路由的数值题且附核对 SQL
- **THEN** 评估加载其标准数值与核对 SQL 用于判定

#### Scenario: 比较题的 gold
- **WHEN** 一条 gold 的类别为 comparison
- **THEN** 评估加载其逐公司的标准数值、单位与标准引用页；缺少任一公司的这些字段时报错并指出行号

### Requirement: 分组报告
指标 MUST 按子集（官方自测题、补充题、比较题）、题目类别与路由类别分别给出。

#### Scenario: 查看分组
- **WHEN** 评估在包含两个子集的 gold 集上运行
- **THEN** 报告分别给出两个子集的指标

#### Scenario: 按路由分组
- **WHEN** gold 集同时包含 doc 与 sql 路由的题
- **THEN** 报告分别给出各路由类别的指标

#### Scenario: 比较题单独成组
- **WHEN** gold 集同时包含单文档题与比较题
- **THEN** 报告把比较题的指标与单文档题分开给出，不混入同一个准确率

## ADDED Requirements

### Requirement: 比较题的判定途径
比较题 MUST 逐公司判定：每家被比较公司的数值都在既定的相对误差内、且答案的比较结论与标准结论一致时，该题判为正确；缺任一公司的数值或结论不一致即判为错。引用正确率沿用既有判定（片段能在所标页面逐字找到、且页码属于标准页），并 MUST 额外要求每家被比较公司各有一条引用落在其标准引用页内。

#### Scenario: 逐公司全部命中
- **WHEN** 一道两家公司的比较题给出两个数值且都在误差内、结论与标准一致、两家公司各有一条引用落在其标准页
- **THEN** 该题的数值与引用都判为正确

#### Scenario: 只答对一家
- **WHEN** 答案只给出其中一家公司的数值，另一家缺失
- **THEN** 该题判为错误，不因命中的那一家而部分得分

#### Scenario: 数值对但结论反了
- **WHEN** 两家公司的数值都在误差内，但答案的高低结论与标准结论相反
- **THEN** 该题判为错误

#### Scenario: 引用张冠李戴
- **WHEN** 答案把甲公司的数值引到了乙公司的文档页上
- **THEN** 该条引用判为不正确
