# Design

## Context

动机与失败清单见 `proposal.md - Why`；行为要求见 `specs/prospectus-ingestion/spec.md`。这里是 2026-12-05 在真实语料上取证的结论，决定了方案边界。

- **pdfium 的字形数与文本长度可以不等**。`pypdfium2` 的 `get_text_range()` 文档明说"返回文本的长度未必等于 count"：无法映射的字形被剔出文本但仍在 `count_chars()` 里。语料实测只有 3 页如此——`43571629` p271（173 vs 170）、`f9e84ce0` p95（1028 vs 1022）与 p96（1057 vs 1045）；被剔字形的码位是 `0x00`、`0x02`，`FPDFText_GetTextIndexFromCharIndex` 返回 −1。反向映射 `FPDFText_GetCharIndexFromTextIndex` 在全部 6 个被测页上为每个文本位置都给出了字符索引，且**在正常页面（p270/p272/p94）上逐盒与现有实现完全相同**——这是"改完不必重跑已入库 75 份"的依据。
- **越界字符比想象的普遍，但打死的只是整块越界的**。27 份文档存在画在页面矩形外的字符（`07d29cd6` p291 有 383 个），只有 2 份失败：`_canonical_block` 取的是字符的**最小**左缘，一个块必须整体在页外才会让 `x0>1`。`BBox` 的取值范围是消费方（`page_labels._in_a_margin`）依赖的契约，不能在契约上放宽。
- **MinerU 的部分页解析保留绝对页号**。实测 `--pages 10-11` 产出的 `page_idx` 是 9、10（不是 0、1），`docvortex_layout.pages` 同样，`metadata.document.page_count` 仍是整篇的 330，`is_full_document` 为 `false`，图片文件名也用绝对页号。zip 的文件名只跟 PDF 名走，与页区间无关——所以每个块必须有自己的输出目录。我们的代码只读 `structured_content.json`。
- **超时那一份不是"太大"**：`91b4426b` 只有 330 页 / 3.7 MB，而 534 页与 625 页的两份都在 3600 s 内跑完。所以对症的是**可续跑**，不是把数字调大。
- **旋转不是威胁**：全量 32 216 页里只有 0° 与 90°（168 页旋转），`SUPPORTED_ROTATIONS` 已覆盖，保持硬失败。
- **降级只能发生在契约构建时**：`CanonicalBlock.source` 是 `ParsedPage.blocks` 的下标，`build_sections` 与 `kb._chunk_rows` 都按同一位置序走。任何"丢块"必须在 `ParsedDocument` 成形前完成，否则两处会错位。

## Goals / Non-Goals

**Goals:**
- 80 份全部入库，且修复不需要重跑已入库的 75 份（不重解析、不改写已存的行）。
- 一份文档的局部缺陷（几个字符、一个块、一页）不再让它整篇丢手；丢掉的代价以计数形式留在审计报告里。
- 版面解析可以按页区间续跑，超时不再丢掉已有的工作量与诊断信息。

**Non-Goals:**
- 不改引用机制、指标口径、gold 集，也不为这 5 家公司加题（它们不在 gold 覆盖内）。
- 不做知识库 schema 迁移：降级计数进 JSON 审计报告，不进 SQLite。
- 不引入"整篇 try/except 兜底"：规则层（`merge`/`sections`/`page_labels`）的异常仍按文档级失败处理，那是 bug 不是语料特性。
- 不改 MinerU 档位与 OCR 模式（`basic` + `txt` 是 Spike B 的结论）。

## Decisions

### D1 字符盒按"文本位置"取，而不是按字形序号

`read_page` 删掉 `count_chars() == len(text)` 断言，改为对 `text` 的每个位置 `p` 取 `ci = FPDFText_GetCharIndexFromTextIndex(p)`，`ci < 0`（插入的分隔符、映射不上的位置）给退化盒 `(0,0,0,0)`，其余按 `ci` 取盒并套用现有 `_display_box` 旋转换算。守卫换成真正需要的不变量：映射出的 `ci` 序列 MUST 严格递增，否则 `PageTextError`。

退化盒不需要额外处理：`_CharacterGrid` 与 `_canonical_block` 本来就跳过零面积盒。被剔字形的数量记入 `FidelityStats`，让原来那条断言提供的可见性以计数形式保留。

*备选*：自己按字形序号拼文本（`FPDFText_GetUnicode`）——否决：会丢掉 pdfium 插入的换行，改变 75 份文档已存的页面文本，而引用与页标签判定都建立在它之上；且在 `f9e84ce0` p96 上实测拼不回来（代理对）。
*备选*：直接把断言删掉不管——否决：`boxes[i]` 与 `text[i]` 一旦错位，块归属会静默错到别的字符上，比失败更糟。

### D2 内容框在产生侧裁剪，`BBox` 契约保持严格

`page_text._canonical_block` 四个边统一裁剪进 `[0,1]`；裁剪后无面积（整块在页外）就 `bbox=None`。同理 `parser._block` 对 MinerU 给的框先裁剪再构造，退化则记为无框——一个越界或倒序的框不该打死一篇文档。

*备选*：放宽 `BBox` 的 `le=1`——否决：`page_labels._in_a_margin` 按 `[0,1]` 判断页眉页脚，越界值会让它给出无意义的标签判定。

### D3 降级点枚举，且带计数

只在两处降级，各自对应一类真实缺陷：

| 层级 | 触发 | 降级动作 | 后果 |
| --- | --- | --- | --- |
| 块 | `parser._block` 构造抛 `ValueError`（含 `ValidationError`） | 丢掉该块 | 该区域的字符由 `align_page` 的游离块接住，仍可搜索、可引用；丢的是版面类型与表格结构 |
| 页 | `align_page` 抛 `ValueError` | 整页按"版面不认识文本层"处理：所有字符视为未认领，走游离块分组 | 该页文本完整可引用，丢块类型、章节归属与页标签定位 |

文档级不变量仍硬失败：`ParsedDocument` 的页数/页序、PDF 与解析页数不符、`PageTextError`（读不到文本层、不支持的旋转）。`PIPELINE_ERRORS` 不变。

计数通道：`Parser` 协议返回 `ParseResult(document, dropped_blocks)` 而不是裸 `ParsedDocument`，`ingest/pipeline._ingest_one` 把丢弃块数与降级页列表并入 `DocumentResult`/`AuditReport`。**契约里不加降级字段**——`ParsedDocument` 仍是"下游只读它"的干净模型，丢弃信息只属于审计报告。

*备选*：坏表转成 `TEXT` 块保住内容——否决：`_table_iff_table` 之外还会让 markdown 表格文本混进正文检索，伪造出可引用的假版面；游离块已经把内容保住了，不需要假类型。
*备选*：给 `Parser` 加一个 out-param 列表——否决：隐式输出比显式结果对象更难测。

### D4 分块解析：绝对页号让拼接几乎只是合并字典

- 缓存路径 `artifacts/parse/<stem>/chunks/<start>-<end>/<stem>.zip`（每块独立目录，因为 MinerU 只按 PDF 名命名产物），复用判定与现有 `output_zip` 同构。
- `assemble_chunks()` 读各块的 `structured_content.json`：逐块校验 `producer` 与 `extensions.mineru` 的 `tier`/`parse_mode`；要求 `metadata.document.page_count` 各块一致；把 `pages` 与 `docvortex_layout.pages` 按**绝对** `page_idx` 合并成一份 raw，再走 `from_structured_content` 的同一条构建路径，只是跳过 `is_full_document` 门槛（新增 `require_full: bool = True` 参数，默认行为不变）。缺页仍按现有规则补空 `ParsedPage`，最后由 `ParsedDocument` 的页序校验和 `canonical_document` 的页数校验兜底。
- 触发：默认仍整篇解析（已缓存的 75 份 zip 是权威产物，不能被"改进"顶掉）；整篇尝试因超时失败后自动转分块重试；`ingest run --chunk-pages N` 直接分块起步，免得为已知的硬骨头再白跑一小时。
- 续跑判定按文档区分来源：有整篇 zip 用整篇；有完整一套块 zip 用拼接；否则补缺的块。

*备选*：永远分块——否决：块边界会改变 MinerU 的上下文，可能让 75 份已入库文档的版面与现在不一致。
*备选*：把各块产物合并写回成一个整篇 zip——否决：多写一份 60–90 MB 的产物，且"整篇 vs 分块"的来源就该在报告里可分辨。

### D5 参数进设置，超时留下输出尾部

`config/settings.yaml` 的 `ingest` 段新增 `mineru_timeout_s`（默认 3600）、`chunk_pages`（默认 120）、`chunk_on_timeout`（默认 true），沿用 `PROSPECTUS_QA_INGEST__*` 环境变量覆盖；CLI 增 `--chunk-pages` / `--timeout`。`MineruParser.parse` 捕获 `TimeoutExpired` 时把 `exc.output` 的尾部按现有 `ERROR_TAIL_LINES` 规则拼进错误消息，并在报告里附上可复跑命令（`uv run python -m prospectus_qa ingest run --docs <id> --chunk-pages <N>`）。

### D6 测试怎么写才碰得到真实缺陷

- D1：先给 `tests/make_pdf.py` 加一个能产出"pdfium 剔字形"的页面（WinAnsi 里未定义的字节，如 `\x81`），测试先断言 `count_chars() > len(text)` 成立，再断言 `len(raw.boxes) == len(raw.text)` 且每个块取到的字符正确——否则测试只是在测一个不发生的路径。
- D1 的等价性：现有 `test_read_page_gives_the_text_layer_with_one_box_per_character` 继续通过，即"正常页逐盒不变"的门。
- D2：`make_pdf` 把一行的基线 x 放到页宽之外，断言块入库且 `bbox` 被裁到边或为 `None`。
- D3：喂一份 `structured_content`，其中一个块的 bbox 倒序、一个表格块坏形，断言其余块入库、`ParseResult` 报出丢弃数。
- D4：`assemble_chunks` 用两份手工构造的块 JSON 测绝对页号合并、`page_count` 不一致、缺页补空页；真实 MinerU 的分块结果由用户跑（长时 CPU）。
- 语料级验证（用户执行）：`ingest run --docs 08538049,4bc783ca,43571629,f9e84ce0`（无需重解析）与 `--docs 91b4426b --chunk-pages 110`。

## Risks / Trade-offs

- **块边界改变版面判定** → 拼接后的跨页表可能与整篇不同：用一个已入库文档的同一页区间分别整篇与分块解析，逐页比对块数、块类型与规范文本，比对结果写 `docs/spikes.md`；不一致就调整块大小或只在超时文档上用分块。
- **裁剪掩盖真正的坏几何** → 越界裁剪数与丢弃数进报告而非静默；`bbox=None` 保留"这块没有可信位置"的事实。
- **降级把缺陷读成正常** → 只有结构与类型归属丢失，页面文本仍是引用来源；单测断言"降级页上的游离块仍能被逐字引用"；`citation_spot_check` 保持为 0。
- **改 `Parser` 协议波及测试替身** → 只有一个 fake parser 与 `pipeline` 两处调用点，`ParseResult` 用 dataclass 且 `document` 字段可解包，改动局限在 `tests/test_ingest_pipeline.py` 与 `parser.py`。
- **不重跑 75 份的前提** → D1/D2 都不改变已在范围内的值（逐盒相同已实测），若验证时发现已存行的 bbox 有变，改为重新对齐而非接受差异（宁可重跑对齐，也不要两种 KB）。

## Migration Plan

1. 落 D1+D2（纯 `page_text.py`/`parser.py` 修改）→ `make test`、`make lint`。
2. 用户重跑 4 份已有 zip 的文档（不花钱、不重解析）：`uv run python -m prospectus_qa ingest run --docs 08538049,4bc783ca,43571629,f9e84ce0`，核对报告里 4 份为 `ok`、KB 文档数到 79、`citation_spot_check` 为 0。
3. 落 D3+D4+D5，先在一份已入库文档上验证分块与整篇等价（写 spike）。
4. 用户跑 `uv run python -m prospectus_qa ingest run --docs 91b4426b --chunk-pages 110`，KB 到 80 份。
5. 收尾：更新 P0 任务 9.4 与 README/AGENTS.md 的入库一节，报告"80 份完成，降级计数见报告"。
6. 回滚：三处修改都是产生侧的，无 schema 迁移；KB 用 `--force` 重灌即可回到旧行为（旧 75 份的行不受本次改动影响，因此回滚不需要重灌）。

## Open Questions

- `91b4426b` 究竟卡在哪一段（模型加载、某页 OCR、还是别处）——分块跑起来自然定位，无需先回答。
- 全量入库将来是否默认分块更快（并行、可续跑）——等第 3 步的等价性与耗时数据出来再定，不影响本次结构。
