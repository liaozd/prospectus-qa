# Spec Delta

## Purpose

用人工核对过的 gold 集度量问答系统的准确性、引用质量、拒答质量、延迟与成本，并保证上报的数字可用一条命令复现。

## ADDED Requirements

### Requirement: gold 集格式
评估 SHALL 读取 JSONL 格式的 gold 集：每行包含 question_id、question、题目类别（number、text、list、refusal、undisclosed）、标准答案，以及可选的标准引用页。8 道官方自测题作为一个子集，补充标注题作为另一个子集。

#### Scenario: 加载 gold 集
- **WHEN** gold 集格式正确
- **THEN** 评估程序加载全部条目并识别其所属子集

#### Scenario: 格式错误
- **WHEN** gold 集中有一行缺少必需字段
- **THEN** 评估程序报错并指出行号

### Requirement: 数值题准确率
数值题 MUST 按以下规则判定：比较前先统一单位，答案与标准答案的相对误差不超过 0.5% 时判为正确。

#### Scenario: 误差在阈值内
- **WHEN** 标准答案为 1000，预测为 1004
- **THEN** 判为正确

#### Scenario: 误差超出阈值
- **WHEN** 标准答案为 1000，预测为 1006
- **THEN** 判为错误

### Requirement: 列表题的条目级指标
列表题 MUST 按条目计算 Precision、Recall 与 F1，条目匹配采用文档化的规范化精确匹配规则。

#### Scenario: 部分匹配
- **WHEN** 标准答案有 3 条，预测有 3 条，其中 2 条匹配
- **THEN** Precision 与 Recall 均为 2/3

### Requirement: 引用正确率
一条引用在其片段能在所引页面上逐字找到、且（在给定标准引用页时）页码属于标准页时判为正确；系统 MUST 报告逐条引用的正确比例与整题引用全部正确的比例。

#### Scenario: 页码错误
- **WHEN** 某条引用的片段能在文档中找到，但不在其标注的页上
- **THEN** 该引用判为不正确

### Requirement: 拒答指标
系统 MUST 计算拒答的 Precision 与 Recall，其中"未披露"题按应拒答处理。

#### Scenario: 应拒答却作答
- **WHEN** 标准答案为拒答，而系统给出了实质答案
- **THEN** 计为一次拒答漏判，降低拒答 Recall

### Requirement: 延迟与成本
系统 MUST 报告平均延迟与 P95 延迟、单题平均 token 数，以及按可配置价格表换算的单题平均成本。

#### Scenario: 价格表缺失
- **WHEN** 某个模型不在价格表中
- **THEN** 报告仍给出 token 数，成本标注为无法换算

### Requirement: 一键复现
系统 SHALL 提供单条命令，依次完成 gold 集问答与评估，输出结果文件与指标报告；报告 MUST 记录本次运行的 profile、模型、配置与代码版本。

#### Scenario: 全新环境复现
- **WHEN** 在数据集与知识库就绪的环境中执行复现命令
- **THEN** 得到 answers 文件与指标报告，报告中附有运行元信息

### Requirement: 配置变体对比
评估 SHALL 支持以命名的配置变体运行（例如关闭证据校验），并把各变体的指标并排报告。

#### Scenario: 校验开与关
- **WHEN** 分别以证据校验开启与关闭两个变体运行评估
- **THEN** 报告并排给出两个变体的全部指标

### Requirement: 分组报告
指标 MUST 按子集（官方自测题、补充题）与题目类别分别给出。

#### Scenario: 查看分组
- **WHEN** 评估在包含两个子集的 gold 集上运行
- **THEN** 报告分别给出两个子集的指标
