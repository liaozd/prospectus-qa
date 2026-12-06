# Tasks

## 1. 字符定位与页面文本对齐

- [x] 1.1 给 `tests/make_pdf.py` 加上"pdfium 剔字形"的构造手段（WinAnsi 未定义字节），并写一个测试先证明缺陷可复现：`count_chars() > len(get_text_range())`。验证：该测试在当前 `read_page` 下以 `PageTextError` 失败（红），为 1.2 提供基线。（进展 2026-12-05：`make_pdf.UNMAPPABLE` 用 `\x00` 复刻了语料里的码位，`test_a_glyph_left_out_of_the_page_text_does_not_shift_the_others` 修前报 `page 1: 22 characters but a text of length 21`，与 `43571629` p271 同类）
- [x] 1.2 重写 `page_text.read_page`：按文本位置用 `FPDFText_GetCharIndexFromTextIndex` 取字符盒（映射不到取退化盒），删除字数相等断言，换成"映射序号严格递增"守卫。验证：1.1 的测试转绿；既有 `test_read_page_gives_the_text_layer_with_one_box_per_character` 不改断言即通过（正常页逐盒不变的门）；`make test && make lint` 全绿。（进展 2026-12-05：实现完成，26 个 page_text 测试与其余 484 个测试通过、ruff 干净；`tests/test_secrets.py` 为既有失败——它把 `.env` 里的端点 URL 也当密钥扫，命中了用户新跑的 `results/dashscope/`，与本变更无关且 API key 并未出现在这些文件里）
- [x] 1.3 把被剔除字形的数量计入 `FidelityStats` 并让审计报告可见。验证：单测断言合成页的计数；`ingest run` 报告的每文档条目出现该字段。（进展 2026-12-05：`RawPage`/`CanonicalPage`/`FidelityStats`/`DocumentResult` 一路带上 `unmapped_glyphs`，报告条目含该字段；离线实跑 `43571629` 得 3 个、`f9e84ce0` 得 18 个，与 p271（173−170）与 p95+p96（6+12）的实测吻合。附带发现：`f9e84ce0` 的 `fidelity_rate` 为 0.504，低于已入库 50 份的 0.811–0.986 区间，属 MinerU 对该篇的文本还原质量，5.1 实跑时需要看一眼）

## 2. 内容框裁剪到页面范围

- [x] 2.1 `page_text._canonical_block` 四边统一裁剪进 `[0,1]`，裁剪后无面积记为 `bbox=None`。验证：新增单测用 `make_pdf` 把一行画到页宽之外，断言块入库、框被裁到边或为 `None`，且该块文本仍可逐字引用。（进展 2026-12-05：新增 `_project`，`test_text_drawn_beyond_the_page_is_still_citable` 与 `test_a_block_partly_off_the_page_gets_a_box_at_the_edge` 通过；离线实跑 `08538049` 已能完成对齐（534 页，fidelity_rate 0.906，落在已入库文档 0.811–0.986 区间内））
- [x] 2.2 `parser._block` 对 MinerU 给的块框同样先裁剪再构造（越界、倒序都不再抛错）。验证：单测喂入越界与倒序框，断言不抛且值为裁剪结果。（进展 2026-12-05：新增 `_block_bbox`（排序 + 裁剪 + 退化记 None），`test_a_block_box_outside_the_page_is_projected_not_rejected` 覆盖越界/倒序/整块在页外/无框四种；相应删掉 `test_output_that_is_not_a_whole_well_formed_document_is_rejected` 里"倒序框判为破坏契约"那一例——它编码的正是本次改掉的行为；`BBox.from_list` 仍保持严格，契约测试未动）
- [x] 2.3 确认已入库文档的存量框值不受影响。验证：对 KB 里若干文档跑一遍重对齐（不写库）比对 `blocks.bbox` 与库中一致，结论写进 `docs/spikes.md`。（进展 2026-12-05：`scripts/check_bbox_stability.py` 以只读连接重对齐 `07d29cd6`/`f5872902`/`d336d607`/`eec23035`，逐块比对 `(bbox, ranges, text)`——21 487 块 0 处变化；结论与越界页实测数字写入 `docs/spikes.md` 的"文本层字形索引与越界内容框"一节）

## 3. 文档局部降级取代整篇失败

- [x] 3.1 `Parser` 协议返回 `ParseResult(document, dropped_blocks)`，改 `pipeline._ingest_one` 与 `tests/test_ingest_pipeline.StubParser`。验证：`make test` 全绿且 `_ingest_one` 之外无 `AttributeError` 类回归。（进展 2026-12-05：`ParseResult`/`DroppedBlock` 落在 `ingest/parser.py` 并从包导出；`Parser` 协议补上 `from_zip`（管线本就在调它）；`tests/test_ingest_parser.convert` 解包 `.document` 使既有断言不动）
- [x] 3.2 `from_structured_content` 逐块构造时捕获 `ValueError`，丢块并记录页码与原因。验证：单测喂入一个坏块 + 若干好块，断言好块齐全、`dropped_blocks` 列出坏块页码。（进展 2026-12-05：`test_a_block_the_contract_cannot_hold_is_dropped_not_fatal` 通过；原因串用 `_reason` 取 pydantic 的字段名，坏块不在这份缓存语料里出现——机制是给未来语料与坏表兜底的）
- [x] 3.3 `canonical_document` 逐页捕获 `align_page` 的 `ValueError`，失败页降级为"版面不认识文本层"（全部字符走游离块分组）并记录。验证：单测断言降级页文本完整、游离块非空、`is_verbatim` 通过、页码进报告。（进展 2026-12-05：新增 `degraded_page`（导出）与 `_align_or_degrade`；`test_a_page_that_cannot_be_aligned_keeps_its_text_citable` 用 monkeypatch 强制对齐失败，断言文本原样、全部块 `source is None`、逐字可回查、`FidelityStats.degraded_pages` 计数）
- [x] 3.4 `DocumentResult`/`AuditReport` 增加丢弃块数、降级页列表、越界裁剪数，`save` 写进 JSON，`summary_lines` 把有降级的文档列出来（仍算成功）。验证：`ingest run` 后 `artifacts/ingest-report.json` 含新字段；单测覆盖 `ok + 降级` 与 `failed` 两种条目。（进展 2026-12-05：`DocumentResult.degradation` 属性统一供 JSON 与 `DEGRADED:` 行使用，无降级的 `ok` 文档不再多出空字段；页码超过 5 个折叠为 `(+N more)`；`test_a_degraded_document_still_counts_as_ingested` 覆盖三种条目）
- [x] 3.5 守住不降级边界：页数不符、读不到文本层、不支持的旋转仍整篇失败。验证：单测三种输入各自 `status="failed"`，KB 不留半份文档。（进展 2026-12-05：`test_document_level_breaches_still_fail_the_whole_document` 覆盖页数不符与 180° 旋转并断言 `kb.document_ids() == []`；读不到文本层由既有 `test_a_failing_document_is_isolated_and_reported` 覆盖）

## 4. 分块可续跑的版面解析

- [x] 4.1 `config/settings.yaml` 的 `ingest` 段加 `mineru_timeout_s`/`chunk_pages`/`chunk_on_timeout`，走 `PROSPECTUS_QA_INGEST__*` 覆盖，CLI `ingest run` 加 `--chunk-pages` 与 `--timeout`。验证：`test_config.py` 覆盖默认值与环境变量覆盖；`ingest run --help` 列出两个新参数。（进展 2026-12-05：默认 3600/120/true 同写进 yaml 与代码，`test_ingest_chunk_settings_default_and_override` 与扩写的 `test_committed_settings_agree_with_the_code_defaults` 守住；`test_ingest_run_exposes_and_forwards_the_chunk_knobs` 断言 help 含两参数且值原样传到 `run_ingestion`）
- [x] 4.2 `MineruParser` 支持页区间解析：每块输出到 `artifacts/parse/<stem>/chunks/<start>-<end>/`，缓存命中判定与整篇同构。验证：单测用假 `mineru-kit`（记录 argv）断言每块的 `--pages` 与输出目录，且已存在的块不再调用子进程。（进展 2026-12-05：`FakeMineruKit` 顶掉 `subprocess.run`，`test_chunked_parse_asks_for_page_ranges_and_caches_each_one` 断言 `["1-2","3-4","5-5"]`、块目录与"再跑一轮零调用"；先前用真实 mineru-kit 探针确认 `--pages 10-11` 的 `page_idx` 与图片名都是绝对页号，故无需重编号）
- [x] 4.3 实现 `assemble_chunks`：按绝对 `page_idx` 合并 `pages` 与 `docvortex_layout.pages`，校验各块 `producer`/`tier`/`parse_mode`/`page_count` 一致，缺页补空 `ParsedPage`；`from_structured_content` 增 `require_full` 参数（默认 `True` 不改既有行为）。验证：单测覆盖正常合并、`page_count` 不一致、缺页补空、块产物不是 MinerU 输出四种情形。（进展 2026-12-05：四种情形 + 块间重复页共五条断言在 `test_chunks_assemble_by_absolute_page_number`/`test_chunks_that_disagree_are_refused`；`parse()` 另会识别"块缓存已齐"直接拼接（`test_cached_chunks_are_assembled_without_calling_mineru`），重跑不再白等）
- [x] 4.4 整篇超时后自动转分块重试；超时错误消息带上子进程输出尾部与可复跑命令。验证：单测用假执行器先超时后分块成功，断言报告里 `ok` 且错误信息含 `--chunk-pages`；`TimeoutExpired.output` 的尾部进 `ParseError` 文本。（进展 2026-12-05：新增 `ParseTimeout(ParseError)` 与 `_tail(exc.output)`；`test_a_timeout_falls_back_to_chunks_and_keeps_the_output` 断言转块成功且 note 含超时串与子进程的 "reading page 213"；`test_without_the_fallback_a_timeout_names_the_rerun_command` 断言关掉回退时报错含 `--docs doc --chunk-pages 2`；块缓存写在各自目录，整篇尝试只清自己的 zip）
- [x] 4.5 入库时记录该文档的解析来源（整篇 / 分块 N 段）。验证：`artifacts/ingest-report.json` 的条目里能看到来源与块数。（进展 2026-12-05：`ParseResult.source/chunks/note` → `DocumentResult.parse_origin` → 报告 `parse` 字段；`test_a_degraded_document_still_counts_as_ingested` 断言 `{"source":"chunks","chunks":3,"note":…}` 与整篇的 `{"source":"full","chunks":1}`）

## 5. 语料收尾与文档

- [ ] 5.1 交给用户重灌 4 份已有 zip 的文档（不重解析、不花钱）：`uv run python -m prospectus_qa ingest run --docs 08538049,4bc783ca,43571629,f9e84ce0`。验证：报告 4 份 `ok`，KB 文档数到 79，`citation_spot_check` 为 0；发现新异常按 `artifacts/ingest-report.json` 定位后再补任务。
- [ ] 5.2 等价性验证交给用户跑一份已入库文档（如 `eec23035`）的整篇与分块两份产物，助手离线比对块数、块类型、跨页表合并与规范文本，结论与耗时写入 `docs/spikes.md`。验证：spike 记录给出结论并据此定 `chunk_pages` 默认值；不一致则回到 4.3 调整。
- [ ] 5.3 交给用户分块入库超时那份：`uv run python -m prospectus_qa ingest run --docs 91b4426b --chunk-pages 110`。验证：该文档 `ok`，KB 到 80 份，报告标出解析来源与降级计数。
- [ ] 5.4 更新 README「入库」一节与 AGENTS.md（降级策略、分块命令、"75 份不需重跑"的事实），并把 P0 任务 9.4 的结论回填为"80 份完成，降级见报告"。验证：按文档命令干跑一遍说明可执行；`openspec validate p3-full-corpus-ingestion --strict` 与 `openspec validate p0-traceable-qa --strict` 通过。（进展 2026-12-05：README 三层续跑/分块命令/降级策略/新报告字段/两套索引五处已改写，AGENTS.md 的命令行与两条约定已补；`ingest run --help` 实跑确认两个新参数在位，两条 `openspec validate --strict` 均通过。**只剩 P0 9.4 的回填**——那句"80 份完成"必须等 5.1–5.3 实跑出来才能写）
- [ ] 5.5 收尾抽查：确认 gold 指标未被语料变化影响。验证：在 80 份的 KB 上离线重跑 `evaluate`（复用既有 answers，不再花模型调用），报告数值与 `results/` 基线一致或更好。

## Workflow follow-up

- 用户确认 5.1–5.3 的实跑结果后，再考虑把本变更与 P0 的入库规格一起归档（`openspec archive`）。
