# Tasks

前提说明：数据库一律以只读接入（`mode=ro` 加授权回调），任何任务不得写 `dataset/博金杯比赛数据.db`。第 6 组依赖 P0 第 7 组（评估程序）已实现的加载器与指标；第 7 组冒烟由用户执行（运行纪律见 AGENTS.md），标注"需要 API key"的任务用 `.env` 里的 `DASHSCOPE_API_KEY`。本 change 归档前 P0 必须先归档（traceable-qa 与 qa-evaluation 的 MODIFIED 增量以其规格为目标）。

## 1. 实体链接

- [x] 1.1 实现底表派生：从基金股票持仓明细去重出"股票代码↔股票名称"（剔除空代码或空名称行、同代码多名称取最高频并标记歧义），并纳入基金基本信息的全称与简称，写入 `artifacts/links/`；验证单测覆盖清洗规则，且对同一数据库两次生成结果逐字节一致（2026-12-05 完成：`agent/linking.py`，12 个单测覆盖噪声剔除、同名多称、平频决胜、空白变体合并、重复行折叠、排序、逐字节一致、源库哈希不变、只读拒绝写；真实库 0.66 秒派生 4641 码 / 4377 基金，零歧义码，五家样例公司全部命中）
- [x] 1.2 实现 `python -m prospectus_qa linking build`：为 80 家发行人按"去公司后缀后在库内名称上做包含匹配"起草"全称→股票代码"链接写入 `config/entity_links.yaml`（带候选依据、`reviewed: false`），同时打印覆盖率报告（成功数、未找到数及原因、歧义项清单）；验证重跑不覆盖已置 `reviewed: true` 的条目（单测），且对真实数据库跑一次得到 80 条草稿与报告（2026-12-05 完成：`linking.py` 草稿层 + cli `linking build`（ensure db 组件、底表落 `artifacts/links/`），35 单测（含 CLI 端到端与 reviewed 保留）；真实库一次跑出 80 条：35 链接、2 歧义（中国神华、金风科技均为 A+H 两地代码）、43 未找到，抽样核对国电电力/沃森生物/国科微全部正确）
- [x] 1.3 实现运行时解析：规范化精确命中优先，其次至少 4 个字符的包含命中，多候选不解析；已复核链接优先于运行时层；解析结果（命中名称、标识、依据）写入该题留痕；验证单测覆盖唯一命中、歧义不解析、无命中、已审优先四种情况（2026-12-05 完成：`EntityResolver`——已审链接（复用 `resolve_company`）> 精确命中（无长度下限）> ≥4 字包含命中 > 裸代码（4–6 位数字且在底表中，8 位日期不误判），同名多码记入 `ambiguous_names` 不解析，同码多命中按依据强度与更长命中名去重，`ResolvedEntity` 带 kind/code/matched_name/basis 供留痕；44 个单测覆盖四种规定情况加裸代码、基金名、去重、排序、底表回读。留痕的实际写入随 3.2 路由器接线。真实数据健全性检查：丽岛新材料→603937（包含命中）、裸代码题→sql 侧命中、国科微因 3 字名加未复核链接正确不解析）
- [x] 1.4 对数据库做取值域普查（交易日期、持仓日期、公告日期的格式，报告类型与行业划分标准的取值集合，A股票日行情表索引利用情况），把事实与数字写进 `docs/spikes.md`，供 SQL 专员提示与测试引用（2026-12-05 完成，见 `docs/spikes.md`"数据库取值域与索引普查"：日期列全部 YYYYMMDD 八位文本（仅两张表的公告/截止日期为 19 位时间戳文本）；报告类型每表单值（持仓全为季报、规模表基金定期报告、持有人中期报告）；行业划分标准恰为中信/申万各 549 万行；仅 A股票日行情表有两个索引（实测点查与 LIKE 前缀均走索引，0.08–0.11 秒），行业表/持仓表全表扫描实测 0.42/0.06 秒，无需派生加速库）

## 2. 只读执行与 SQL 安全校验

- [x] 2.1 实现只读接入：`mode=ro` 打开、`query_only` 自设、`set_authorizer` 只放行 SELECT/READ/FUNCTION；验证单测覆盖 UPDATE/DELETE/DDL/PRAGMA/ATTACH 全部被拒，且执行后测试夹具库文件哈希不变（2026-12-05 完成：`agent/sql.py` 的 `connect_dataset`（linking 复用同一工厂）；authorizer 实测两类拒绝消息——写操作 "not authorized"、白名单外表读 "prohibited"，18 个单测含哈希不变断言）
- [x] 2.2 实现语句校验与执行兜底：单条语句、根语句仅 SELECT、表名限十张表白名单（快速失败、原因可反馈），执行层 progress_handler 计步加 10 秒语句超时、返回行数上限 200；验证单测覆盖多语句、白名单外表、超时中止三类拒绝与行数截断标记（2026-12-05 完成：`validate_statement`（CTE 别名识别避免误拒，提取不到的留给 authorizer 兜底）+ `execute_validated`（monotonic 截止时间、超时后 handler 复原、fetchmany 封顶）；超时测试用 0.0001 秒加笛卡尔积触发；真实库实测点查 17.7ms、截断与三类拒绝原因可读；发现并记录"含括号列名必须双引号"进 `docs/spikes.md`）

## 3. SQL 专员与路由器

- [x] 3.1 实现 `run_sql` 工具与 SQL 专员角色：唯一工具返回列名、行数与最多 200 行（截断标记），错误与校验失败原样反馈迭代；提示含十张表字段概要（列名与单位原样）、每表一两行样本、1.4 的日期与口径事实、双行业分类标准提示、空结果先复查日期区间与列名的纪律；预算与文档专员同款（请求数与输入 token 双上限，复用 `_call` 重试与计量）；验证替身契约测试覆盖错误迭代、预算截停转拒答、最终 SQL 进 `sql` 字段（2026-12-05 完成：`sql.py` 的 `SCHEMA_DIGEST`+`QUERY_FACTS` 常量（含 1.4 普查事实与双引号纪律）、`SqlDeps`（每线程连接，镜像 kb 模式，`close()` 收全）、`SqlSpecialistReport`（found/sql/notes）、`run_sql_tool`、`build_sql_specialist`；7 个契约测试覆盖工具循环捕获结果与最终 SQL、校验/执行错误反馈后重试、request_limit=1 截停（转拒答的措辞在 4.2 接线时验证）、8 线程 24 并行调用安全、close 后返回错误 payload。测试抓到并修复一个真 bug：connect_dataset 缺 `check_same_thread=False`，跨线程 close 崩溃）
- [x] 3.2 实现路由器：结构解析（`resolve_company` 加实体链接解析加裸代码识别）→ 判定表（两侧无记录判 none 零调用、语料发行人无链接判 doc、裸代码或基金名精确命中判 sql、其余一次路由模型调用裁决 doc/sql/hybrid/none，结构化枚举输出）；验证单测逐行覆盖判定表，替身测试覆盖路由模型调用、输出校验与调用失败路径；路由判定与依据写入每题留痕（2026-12-05 完成：`agent/router.py` 的 `decide_route`（四行判定表——none 门要求公司形且非基金管理形，避免误杀基金管理人题；sql 门只认裸代码与基金名命中，股票包含命中留给模型）+ `RouterDecision`（route/decided_by/reason/doc/entities/db_summary）+ `RouteVerdict` 枚举输出 + `build_router` + `router_prompt`（携带两侧解析事实）；16 个单测覆盖判定表 10 行与模型三条路径（枚举非法重试后抛 UnexpectedModelBehavior、端点失败传播、提示带两侧事实）；留痕写入在 4.1 接线。真实数据判定表核验：q8→none、东微→doc、002244→sql（均零调用）、丽岛与基金题→模型，q7 现判 doc（链接未复核，复核后转一次模型调用，符合设计））
- [x] 3.3 纪律闸门按路由适配：doc 至少一条引用且 sql 为 null；sql 路由 sql 非空且引用为空；hybrid 两者兼备；refusal 不带数值，sql/hybrid 的拒答允许带 sql（空结果溯源）；验证单测覆盖四种路由的闸门判定（2026-12-05 完成：`check_discipline` 按路由分派，P0 行为全兼容（doc/none 路径与原规则一致）；13 个 schema 测试含四种路由的正反用例与 sql/hybrid 拒答保留 sql 溯源）

## 4. 管线接驳

- [x] 4.1 `answer_question` 按路由分发：doc 走 P0 原路径；sql 走 SQL 专员；hybrid 串行运行两个专员、作答员合并文档证据包与 SQL 结果摘要（`value` 取主问数值）；none 零调用拒答；验证替身契约测试覆盖四条路径的输出 schema、留痕结构与用量计量（2026-12-05 完成：`answer_question` 路由块 + `_run_sql_leg`（预算/错误/空结果三态拒答，hybrid 失败降级为 doc-only 并记 `hybrid_fallback`）+ `_database_answer` + `_route_by_model`（失败按确定性解析回退 doc/none，留痕 `model_fallback`）+ `_draft_answer`（doc/sql/hybrid 共用的作答循环：sql 无文档闸门、校验员按 `_sql_verifier_prompt` 对照查询结果）+ `_finalize`（route/sql 溯源）+ 提示词（`_sql_specialist_prompt`/`_sql_rules`/`_sql_block_text`）+ `answer_batch` 打印 route/sql_queries 与 router 摘要；12 个契约测试覆盖 sql 端到端、空结果、超预算、两次校验不过、留痕、基金名路由、doc_only、路由回退、hybrid 合并）
- [x] 4.2 实现空结果拒答：查询无记录时拒答"数据库无该记录"，`sql` 字段写证明为空的查询原文；验证替身测试覆盖空结果与超预算两种拒答的措辞与字段（2026-12-05 完成：判定顺序为 无采用查询→未得到可用结果 / 查询已执行且为空→"数据库中无该记录"（query 即证明）/ 有结果但 found=false→未得到可用结果（notes 附原因）；契约测试覆盖两种拒答的措辞与 sql 字段）
- [x] 4.3 实现 `routing: doc_only` 配置变体（关闭 SQL 路径、恢复 P0 行为，兼作回退开关）；验证单测确认关闭后裸代码题与未收录题的行为与 P0 一致（2026-12-05 完成：`Roles.routing` + `build_roles(clients, routing=)` + `run.py --routing doc_only`；doc_only 下裸代码题零调用拒答（route=none）、语料题走纯文档路径且 SQL 专员不参与；`answer_question` 与 `answer_batch` 双重检查该旗标；cli 在 auto 下额外 ensure `db` 组件并传 `dataset_db` 与 `config/entity_links.yaml` 的已审链接）

## 5. 多口径与长列表的确定性校验

- [x] 5.1 实现文档侧多口径检查：问题指标属于合并与母公司都会披露的报表科目、且证据包两种口径标题下都有证据时，草稿引用必须落在两种口径下，否则返工（提示指出缺失口径），仍不过拒答；校验员提示加同一条规则；验证替身测试覆盖"只引一种口径被返工补全"与"补全失败转拒答"（2026-12-05 完成：`_multi_basis_failure`——问题含报表科目词且证据簿同时含母公司链与合并报表链时，按闸门保留引用的章节链判定缺失口径，返工一次后仍缺转拒答（`deterministic_failure`，记入 `trace.checks`）；证据只有一种口径时不触发（单值合法）；作答提示加"单口径注明"规则。替身测试 3 个：单口径返工补全（outline_kb 双页读）、补全失败拒答、仅读一侧不触发）
- [x] 5.2 实现列表完整性校验：items 全部映射到某章节子树标题时，比对同父同层兄弟标题集合，缺项返工（提示写明"共 N 条列出 M 条"），仍缺拒答；验证替身测试覆盖缺兄弟返工、问二级时不因三级标题误伤两种情况（2026-12-05 完成：`_list_completeness_failure`——纯枚举（items 与引用标题逐字对应）才检查，按章节链分池对比证据簿中全部同级标题，缺项写明"「X」下共 N 条列出 M 条缺：…"，返工一次仍缺拒答；三级标题因链不同不进池，混合层级草稿不误伤；作答规则更新后 P0 的标题列表测试改为列出全部四个标题（旧草稿在新纪律下本就该返工）。测试 3 个：管线缺兄弟返工补全、二级/三级不误伤、缺项指名）
- [x] 5.3 把数据库侧口径纪律写进 SQL 专员与校验员提示：问行业归属未指明标准时两种标准都查、分别给数值；报告类型未给定时选最近报告期并注明；验证替身测试确认未指明标准的题给出两标准数值（2026-12-05 完成：QUERY_FACTS 增加"一个查询带 行业划分标准 列同时返回两种口径"与"按 截止日期 取最近报告期并在 notes 注明"；`_sql_rules` 与 `_sql_verifier_prompt` 加"结果含两种口径时必须分别给出、只给一种即不支持"；替身测试确认双标准题经一次校验驳回后给出两口径数值）

## 6. 评估增量（依赖 P0 第 7 组）

- [x] 6.1 扩展 gold 集格式：每行加路由类别（doc/sql/hybrid/none），数据库题可附核对 SQL；验证单测覆盖加载校验与缺字段报行号（2026-12-06 完成：`GoldItem.route` 必填、`check_sql` 仅属 sql/hybrid 且不得为空、none 路由只用于拒答；缺字段与违约均按“文件:行号”报错；既有 38 条 gold 已补 `route`——未收录题 q1/q2/q8/s26/s27 为 none，其余 doc；契约测试 6 个）
- [x] 6.2 实现 SQL 溯源判定：预测 SQL 经第 2 组的安全执行器在只读源库重放，结果与答案数值一致判溯源正确；引用正确率对 sql 路由豁免文档引用判定、对 hybrid 只查文档引用部分；数值判定与溯源判定分开报告；验证单测用手工构造的预测与 gold 逐项核对（2026-12-06 完成：`eval/metrics.sql_provenance` 复用 `agent/sql.execute_validated`（校验、授权、超时、行数上限全套不另开路径）；gold 带 `check_sql` 时两查并跑——同名列按多重集逐行比对，无同名列时“预测结果含标准数值”或“预测读到的每个数都是核对 SQL 读到的数”判一致；无 `check_sql` 时结果须含标准数值（金额按元/万元/亿元）或列表条目；空结果拒答以两查皆空判一致；失败/不符/缺查询记 `failed`/`mismatch`/`missing`；数值对而溯源不符单独计数（`number_right_provenance_wrong`），无数据库时不判并在报告中如实为 0。溯源测试 8 个，走链接测试的两表夹具库与真实执行器）
- [x] 6.3 分组报告增加路由维度：指标按子集、类别与路由类别分别给出；验证单测确认维度齐全（2026-12-06 完成：`Report.by_route` 按（子集×路由）与（all×路由）分片，报告的 `by_route` 块；每行加 `route_accuracy`（实际路由与 gold 的 `route` 一致的比例）与 `provenance` 块；并排行加路由准确率与 SQL 溯源两列；单测断言四个路由分片齐全与误路由计入）
- [x] 6.4 在补充 gold 集（P0 7.4 的文件）中加入 SQL 与 hybrid 题（目标合计 30 题以上维持不变）：每题人工编写核对 SQL 并核对结果，带核对状态；验证每条可被 6.2 的重放判定通过（2026-12-06 完成：`supplementary.jsonl` 增至 37 题——s31–s36 为 sql 题（点查 185.50 元、聚合 243 个交易日、双口径行业两项、20220104 空结果拒答、跨表持仓 70 条、派生涨跌幅 -1.20%），s37 为 hybrid 题（东港股份增发招股意向书 p11“发行数量不超过 2,000 万股”加数据库 002117 在 20211231 的收盘价 8.33 元，题面带裸代码以便实体解析）；七题的 `check_sql` 均在只读真实数据库上重放、并由 6.2 的判定对参考预测判 `correct`，备选形状的预测查询（去同名列、自算涨跌幅等）同样通过；全部 `reviewed: true`）
- [x] 6.5 配置变体机制接入 `routing: doc_only`：并排报告该变体与完整路由的指标差（路由消融）；验证在样本知识库与数据库上跑通两个变体并并排输出（2026-12-06 用户执行两变体各 37 题并 `compare` 并排通过：auto 路由准确率 1.000、SQL 溯源 7/7；doc_only 路由 0.811、溯源 0/7——6 题 sql 零调用拒答、s37 降级 doc；纯文档题两变体持平，差异全部来自数据库侧，消融量出的正是路由增益。复盘修正随本轮完成：gold 引用页放宽 13 题、s24 重标 3 项、s09 增 alt_values 双口径；系统修复——hybrid 草稿须用查询值（确定性检查+双侧校验提示+规则豁免）、sql 列表条目原样取值、calc 裸字面量拦截、doc_only 拒答话术；离线重评 auto 数值 1.000、引用按题 0.926。定向复跑 s31/s33/s37 + doc_only s31（用户 2026-12-06 执行）：s37 答案双侧齐备（2,000 万股上限 + 收盘价 8.33 元），专员 19 步→4 步、检索 16→1、token 5.4 万→2.6 万，hybrid 校验员双侧核对后放行，无需返工（提示词修复已足够，确定性检查为兜底）；s33 items 原样取值 ['电力及公用事业','公用事业']；doc_only 新话术生效；三题溯源与引用全部正确）

## 7. 冒烟与文档

- [x] 7.1 （需要 API key）编写 `questions/sql_smoke.jsonl`（5–8 道数据库题，覆盖点查、聚合、双口径、空结果，答案人工核对），由用户对样本知识库与真实数据库执行并检查 route/sql 字段、空结果拒答与留痕；逐轮复盘记入 `docs/spikes.md`（2026-12-05 完成：六题离线核对（清单 `questions/sql_smoke_answers.jsonl`），用户两轮执行：第一轮 s1/s5/s6 过、s4 语义达标、s2（unit="" 崩溃）与 s3（list 缺 items）失败，两根因修复；第二轮 6/6 全过——s2 243/unit=null、s3 items 两口径、s6 经 calc 换算百分比；两轮复盘均记入 `docs/spikes.md`）
- [x] 7.2 （需要 API key）八题自测由用户复跑：确认 q8 仍零调用拒答、q1/q2 一次路由调用后拒答、q3–q7 行为与 P0 第六轮一致（q7 允许多出的一次路由调用）（2026-12-05 用户执行、代理离线核对通过：8 题 4 拒答与 P0 第六轮一致；q8 零调用（0 token，确定性 none 门）；q1/q2 经一次路由调用拒答（各 433 入/约 80 出 token，模型理由正确——丽岛 603937 包含命中、招股书不在库且数据库无披露数据）；q3–q7 全部 route=doc 走确定性门（链接未复核），答案与引用同第六轮：q3 93,869.1 万元、q4 16,844,092 股、q5 未披露、q6 27 项 27 引、q7 48,902.67 万元；schema+纪律 8/8、31/31 引用逐字回查通过）
- [x] 7.3 集成断言：整轮问答（含 sql 与 hybrid 题）跑完后源库文件哈希不变；验证测试在真实数据库上通过（2026-12-05 完成：`TestRealDatabase`——真实 1.46GB 库上走完整 sql 路由（真实底表派生 + 真实行业表查询 + 替身作答/校验），sha256 断言前后一致；数据集缺失时跳过）
- [x] 7.4 文档：README 写入 `linking build` 命令、`config/entity_links.yaml` 的复核流程、routing 变体与 SQL 冒烟命令；AGENTS.md 补 agent/ 新模块、数据库只读约定与 entity_links 说明；验证按文档命令跑通（2026-12-05 完成：README 问答节更新——路由与链接复核流程、`--routing doc_only`、日志新格式（route=、sql_queries=、router: 行）、SQL 冒烟命令、sql 路由拒答语义与确定性检查；AGENTS.md Commands 加 linking build 与 routing 旗标、Layout 加 router/linking/sql 三模块与 Roles.routing、Conventions 加数据集数据库只读三层防护与双引号列名怪癖、ensure 组件说明更新为新行为）

## Workflow follow-up

- P0 change 先归档，本 change 随后归档（MODIFIED 增量落到主规格）。
- Docker 化与目标机任务沿用 P0 第 8、9 组，本 change 不新增 GPU 任务；4.11（sqlite-vec 与本地向量）仍押后。
- 题目 1 继续忽略。
