"""Unit tests for the entity-linking ground tables (task 1.1)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from prospectus_qa.agent.linking import (
    CONTAINMENT_BASIS,
    EXACT_BASIS,
    FUNDS_FILENAME,
    REVIEWED_BASIS,
    STOCKS_FILENAME,
    EntityLink,
    EntityLinks,
    EntityResolver,
    FundEntry,
    GroundTables,
    StockEntry,
    build_ground_tables,
    connect_dataset,
    derive_ground_tables,
    draft_links,
    issuer_core,
    load_entity_links,
    load_ground_tables,
    merge_link_draft,
    save_entity_links,
)
from prospectus_qa.ingest.registry import Registry, RegistryEntry

HOLDINGS_DDL = 'CREATE TABLE "基金股票持仓明细" ("股票代码" TEXT, "股票名称" TEXT, "市值" REAL)'
FUND_DDL = 'CREATE TABLE "基金基本信息" ("基金代码" TEXT, "基金全称" TEXT, "基金简称" TEXT)'


def _write_dataset_db(path: Path) -> None:
    """A tiny stand-in for the dataset database with its two linking sources."""
    connection = sqlite3.connect(path)
    try:
        connection.execute(HOLDINGS_DDL)
        connection.execute(FUND_DDL)
        holdings = [
            ("000001", "平安银行", 1.0),
            ("000001", "平安银行", 2.0),
            ("000001", "平安银行", 3.0),
            ("000001", "平安银行A", 4.0),  # second name: same code traded under two
            ("300001", "乙股份", 5.0),
            ("300001", "甲股份", 6.0),  # equal counts: canonical is the lexicographically first
            ("", "无名股票", 7.0),  # empty code: dropped
            ("600000", "   ", 8.0),  # blank name: dropped
            ("600000", "浦发银行", 9.0),
            ("600000", "浦发银行 ", 10.0),  # whitespace variant merges after trim
        ]
        connection.executemany(
            'INSERT INTO "基金股票持仓明细" VALUES (?, ?, ?)', holdings
        )
        funds = [
            ("F001", "第一基金管理公司第一基金", "第一基金A"),
            ("F002", "只有全称的基金", ""),
            ("F001", "第一基金管理公司第一基金", "第一基金A"),  # exact duplicate row
            ("", "无码基金", "F"),  # empty code: dropped
        ]
        connection.executemany('INSERT INTO "基金基本信息" VALUES (?, ?, ?)', funds)
        connection.commit()
    finally:
        connection.close()


@pytest.fixture()
def dataset_db(tmp_path: Path) -> Path:
    path = tmp_path / "dataset.db"
    _write_dataset_db(path)
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestDerivation:
    def test_noise_rows_dropped(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        codes = {entry.code for entry in tables.stocks}
        assert codes == {"000001", "300001", "600000"}
        fund_codes = {entry.code for entry in tables.funds}
        assert fund_codes == {"F001", "F002"}

    def test_most_frequent_name_wins_and_ambiguity_is_marked(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        bank = next(entry for entry in tables.stocks if entry.code == "000001")
        assert bank.canonical == "平安银行"
        assert bank.ambiguous is True
        assert bank.names == [("平安银行", 3), ("平安银行A", 1)]

    def test_equal_counts_break_tie_by_name(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        tied = next(entry for entry in tables.stocks if entry.code == "300001")
        assert tied.canonical == "乙股份"  # 乙 sorts before 甲 by code point
        assert tied.ambiguous is True

    def test_whitespace_variants_merge(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        pufa = next(entry for entry in tables.stocks if entry.code == "600000")
        assert pufa.names == [("浦发银行", 2)]
        assert pufa.canonical == "浦发银行"
        assert pufa.ambiguous is False

    def test_duplicate_fund_rows_collapse(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        first = next(entry for entry in tables.funds if entry.code == "F001")
        assert (first.full, first.short) == ("第一基金管理公司第一基金", "第一基金A")
        second = next(entry for entry in tables.funds if entry.code == "F002")
        assert second.full == "只有全称的基金"
        assert second.short == ""

    def test_sorting_is_by_code(self, dataset_db: Path) -> None:
        tables = derive_ground_tables(dataset_db)
        assert [entry.code for entry in tables.stocks] == sorted(
            entry.code for entry in tables.stocks
        )
        assert [entry.code for entry in tables.funds] == sorted(
            entry.code for entry in tables.funds
        )


class TestSaving:
    def test_two_runs_are_byte_identical(self, dataset_db: Path, tmp_path: Path) -> None:
        first_dir, second_dir = tmp_path / "a", tmp_path / "b"
        build_ground_tables(dataset_db, first_dir)
        build_ground_tables(dataset_db, second_dir)
        for name in (STOCKS_FILENAME, FUNDS_FILENAME):
            assert (first_dir / name).read_bytes() == (second_dir / name).read_bytes()

    def test_rerun_into_same_dir_is_byte_identical(self, dataset_db: Path, tmp_path: Path) -> None:
        output_dir = tmp_path / "links"
        build_ground_tables(dataset_db, output_dir)
        before = {name: (output_dir / name).read_bytes() for name in (STOCKS_FILENAME, FUNDS_FILENAME)}
        build_ground_tables(dataset_db, output_dir)
        for name, content in before.items():
            assert (output_dir / name).read_bytes() == content

    def test_saved_files_are_valid_json_with_expected_shape(
        self, dataset_db: Path, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "links"
        build_ground_tables(dataset_db, output_dir)
        stocks = json.loads((output_dir / STOCKS_FILENAME).read_text(encoding="utf-8"))["stocks"]
        bank = next(entry for entry in stocks if entry["code"] == "000001")
        assert bank == {
            "code": "000001",
            "canonical": "平安银行",
            "ambiguous": True,
            "names": [["平安银行", 3], ["平安银行A", 1]],
        }
        funds = json.loads((output_dir / FUNDS_FILENAME).read_text(encoding="utf-8"))["funds"]
        assert any(entry == {"code": "F002", "full": "只有全称的基金", "short": ""} for entry in funds)

    def test_source_database_is_unchanged(self, dataset_db: Path, tmp_path: Path) -> None:
        before = _digest(dataset_db)
        build_ground_tables(dataset_db, tmp_path / "links")
        assert _digest(dataset_db) == before

    def test_missing_database_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            derive_ground_tables(tmp_path / "absent.db")


class TestReadOnly:
    def test_writes_are_rejected(self, dataset_db: Path) -> None:
        connection = connect_dataset(dataset_db)
        try:
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                connection.execute('INSERT INTO "基金基本信息" VALUES (?, ?, ?)', ("F999", "x", "y"))
        finally:
            connection.close()


def _registry(*entries: dict) -> Registry:
    return Registry(
        [RegistryEntry(doc_id=item["doc_id"], source_file=f"{item['doc_id']}.PDF", **{k: v for k, v in item.items() if k != "doc_id"}) for item in entries]
    )


def _tables(*stocks: StockEntry) -> GroundTables:
    return GroundTables(stocks=list(stocks), funds=[])


WATSON = StockEntry(code="300142", canonical="沃森生物", names=[("沃森生物", 603)])
GUOKE = StockEntry(code="300672", canonical="国科微", names=[("国科微", 75)])
GUODIAN = StockEntry(code="600795", canonical="国电电力", names=[("国电电力", 289)])


class TestIssuerCore:
    def test_legal_suffixes_are_stripped(self) -> None:
        assert issuer_core("云南沃森生物技术股份有限公司") == "云南沃森生物技术"
        assert issuer_core("国电电力发展股份有限公司") == "国电电力发展"
        assert issuer_core("某投资有限责任公司") == "某投资"
        assert issuer_core("某集团有限公司") == "某"  # the whole 集团有限公司 ending goes
        assert issuer_core("某投资有限公司") == "某投资有限公司"  # bare 有限公司 is not stripped
        assert issuer_core("无名公司") == "无名公司"  # no suffix to strip


class TestDraftLinks:
    def test_containment_resolves_a_single_candidate(self) -> None:
        registry = _registry({"doc_id": "a", "issuer_full": "云南沃森生物技术股份有限公司"})
        draft, report = draft_links(registry, _tables(WATSON))
        link = draft[0]
        assert (link.stock_code, link.stock_name) == ("300142", "沃森生物")
        assert "包含于" in link.basis
        assert not link.candidates and not link.note
        assert report.resolved == [link]

    def test_exact_equality_beats_containment_in_wording(self) -> None:
        registry = _registry({"doc_id": "a", "issuer_full": "国科微电子股份有限公司"})
        draft, _report = draft_links(registry, _tables(GUOKE))
        assert draft[0].stock_code == "300672"
        # 国科微 ⊆ 国科微电子: containment, not equality
        assert "包含于" in draft[0].basis

    def test_exact_equality_is_detected(self) -> None:
        registry = _registry({"doc_id": "a", "issuer_full": "国科微股份有限公司"})
        draft, _report = draft_links(registry, _tables(GUOKE))
        assert "完全相等" in draft[0].basis

    def test_several_codes_stay_unresolved_with_candidates(self) -> None:
        guodian_short = StockEntry(code="600996", canonical="国电", names=[("国电", 3)])
        registry = _registry({"doc_id": "a", "issuer_full": "国电电力发展股份有限公司"})
        draft, report = draft_links(registry, _tables(GUODIAN, guodian_short))
        link = draft[0]
        assert link.stock_code == ""
        assert [(c.code, c.name) for c in link.candidates] == [("600795", "国电电力"), ("600996", "国电")]
        assert report.ambiguous == [link]

    def test_candidates_rank_exact_first_then_length_then_name(self) -> None:
        long = StockEntry(code="1", canonical="很长的发行人名称", names=[("很长的发行人名称", 1)])
        short = StockEntry(code="2", canonical="发行人", names=[("发行人", 5)])
        registry = _registry({"doc_id": "a", "issuer_full": "很长的发行人名称股份有限公司"})
        draft, _report = draft_links(registry, _tables(short, long))
        assert [(c.code, c.name) for c in draft[0].candidates] == [
            ("1", "很长的发行人名称"),  # exact equality outranks the shorter contained name
            ("2", "发行人"),
        ]

    def test_one_code_matching_through_two_names_yields_one_candidate(self) -> None:
        both = StockEntry(code="600795", canonical="国电电力", names=[("国电电力", 289), ("国电", 5)])
        other = StockEntry(code="600996", canonical="电力发展", names=[("电力发展", 3)])
        registry = _registry({"doc_id": "a", "issuer_full": "国电电力发展股份有限公司"})
        draft, _report = draft_links(registry, _tables(both, other))
        # 600795 matched via both 国电电力 and 国电 but lists once, under the longer
        # name; names of equal length tie-break by name (国 before 电).
        assert [(c.code, c.name) for c in draft[0].candidates] == [
            ("600795", "国电电力"),
            ("600996", "电力发展"),
        ]

    def test_no_match_is_reported_not_found(self) -> None:
        registry = _registry({"doc_id": "a", "issuer_full": "苏州东微半导体股份有限公司"})
        draft, report = draft_links(registry, _tables(WATSON))
        assert draft[0].stock_code == ""
        assert draft[0].note == "库内名称中无包含匹配"
        assert report.not_found == [draft[0]]

    def test_empty_issuer_name_is_reported(self) -> None:
        registry = _registry({"doc_id": "a", "issuer_full": ""})
        draft, report = draft_links(registry, _tables(WATSON))
        assert "缺少发行人全称" in draft[0].note
        assert report.not_found == [draft[0]]

    def test_short_names_never_become_candidates(self) -> None:
        tiny = StockEntry(code="9", canonical="电", names=[("电", 5)])
        registry = _registry({"doc_id": "a", "issuer_full": "国电电力发展股份有限公司"})
        draft, report = draft_links(registry, _tables(tiny))
        assert draft[0].note == "库内名称中无包含匹配"
        assert report.resolved == []


class TestMergeLinkDraft:
    def test_reviewed_entry_survives_a_redraft(self) -> None:
        reviewed = EntityLink(
            doc_id="a", issuer_full="甲乙股份有限公司", stock_code="000001",
            stock_name="甲乙", basis="人工确认", reviewed=True,
        )
        fresh, _report = draft_links(
            _registry({"doc_id": "a", "issuer_full": "甲乙股份有限公司"}),
            _tables(StockEntry(code="000002", canonical="甲乙", names=[("甲乙", 1)])),
        )
        assert fresh[0].stock_code == "000002"  # the new draft points elsewhere…
        merged = merge_link_draft(fresh, [reviewed])
        assert merged == [reviewed]  # …but the reviewed link wins

    def test_unreviewed_entries_are_replaced_by_the_new_draft(self) -> None:
        old = EntityLink(doc_id="a", issuer_full="甲股份有限公司", stock_code="000001", stock_name="甲")
        fresh, _report = draft_links(
            _registry({"doc_id": "a", "issuer_full": "甲股份有限公司"}),
            _tables(StockEntry(code="000002", canonical="乙", names=[("乙", 1)])),
        )
        assert merge_link_draft(fresh, [old]) == fresh

    def test_new_drafts_are_appended_and_order_is_stable(self) -> None:
        kept = EntityLink(doc_id="z", issuer_full="旧公司股份有限公司", reviewed=True)
        fresh, _report = draft_links(
            _registry({"doc_id": "a", "issuer_full": "甲股份有限公司"}),
            _tables(WATSON),
        )
        merged = merge_link_draft(fresh, [kept])
        assert [entry.doc_id for entry in merged] == ["a", "z"]


class TestEntityLinksFile:
    def test_round_trip_preserves_every_field(self, tmp_path: Path) -> None:
        link = EntityLink(
            doc_id="a", issuer_full="甲股份有限公司", stock_code="000001", stock_name="甲",
            basis="库内「甲」包含于发行人核心「甲」",
            candidates=[{"code": "000002", "name": "乙"}], note="多候选待人工裁定", reviewed=True,
        )
        path = tmp_path / "links" / "entity_links.yaml"
        save_entity_links([link], path)
        loaded = load_entity_links(path)
        assert loaded.entries == [link]
        assert loaded.lookup("a") == link

    def test_missing_file_loads_as_empty(self, tmp_path: Path) -> None:
        loaded = load_entity_links(tmp_path / "absent.yaml")
        assert loaded.entries == []
        assert loaded.lookup("a") is None

    def test_save_sorts_by_doc_id(self, tmp_path: Path) -> None:
        later = EntityLink(doc_id="b", issuer_full="乙股份有限公司")
        earlier = EntityLink(doc_id="a", issuer_full="甲股份有限公司")
        path = tmp_path / "links.yaml"
        save_entity_links([later, earlier], path)
        assert load_entity_links(path).by_doc_id["a"] is not None
        text = path.read_text(encoding="utf-8")
        assert text.index("doc_id: a") < text.index("doc_id: b")


BINHAI = StockEntry(code="002244", canonical="滨江集团", names=[("滨江集团", 5)])


class TestRuntimeResolution:
    def test_unique_containment_hit_resolves(self) -> None:
        resolver = EntityResolver(_tables(WATSON))
        result = resolver.resolve("沃森生物2021年6月1日的收盘价是多少", Registry([]))
        assert [(e.kind, e.code, e.basis) for e in result.entities] == [
            ("stock", "300142", CONTAINMENT_BASIS)
        ]
        assert result.ambiguous_names == []

    def test_exact_hit_of_the_whole_question_has_no_length_floor(self) -> None:
        resolver = EntityResolver(_tables(GUOKE))
        result = resolver.resolve("国科微", Registry([]))
        assert [(e.kind, e.code, e.basis) for e in result.entities] == [
            ("stock", "300672", EXACT_BASIS)
        ]

    def test_short_name_cannot_hit_by_containment(self) -> None:
        resolver = EntityResolver(_tables(GUOKE))  # 国科微 is three characters
        result = resolver.resolve("国科微2021年6月1日的收盘价", Registry([]))
        assert result.entities == []

    def test_ambiguous_name_resolves_to_nothing(self) -> None:
        a = StockEntry(code="600996", canonical="国电", names=[("国电", 3)])
        b = StockEntry(code="000001", canonical="国电", names=[("国电", 1)])
        resolver = EntityResolver(_tables(a, b))
        result = resolver.resolve("国电", Registry([]))
        assert result.entities == []
        assert result.ambiguous_names == ["国电"]

    def test_no_hit_at_all(self) -> None:
        resolver = EntityResolver(_tables(WATSON))
        result = resolver.resolve("请告诉我今天天气怎么样", Registry([]))
        assert result.entities == []
        assert result.ambiguous_names == []

    def test_reviewed_link_wins_over_the_ground_table_hit(self) -> None:
        links = EntityLinks(
            [EntityLink(doc_id="doc1", issuer_full="云南沃森生物技术股份有限公司", stock_code="300142", reviewed=True)]
        )
        resolver = EntityResolver(_tables(WATSON), links)
        registry = _registry({"doc_id": "doc1", "issuer_full": "云南沃森生物技术股份有限公司"})
        result = resolver.resolve("云南沃森生物技术股份有限公司的股价表现", registry)
        assert [(e.code, e.basis) for e in result.entities] == [("300142", REVIEWED_BASIS)]

    def test_unreviewed_link_does_not_resolve(self) -> None:
        links = EntityLinks(
            [EntityLink(doc_id="doc1", issuer_full="云南沃森生物技术股份有限公司", stock_code="300142", reviewed=False)]
        )
        resolver = EntityResolver(_tables(WATSON), links)
        registry = _registry({"doc_id": "doc1", "issuer_full": "云南沃森生物技术股份有限公司"})
        result = resolver.resolve("云南沃森生物技术股份有限公司的股价表现", registry)
        # the ground table still hits through the four-character name
        assert [(e.code, e.basis) for e in result.entities] == [("300142", CONTAINMENT_BASIS)]

    def test_reviewed_link_needs_the_question_to_name_the_issuer(self) -> None:
        links = EntityLinks(
            [EntityLink(doc_id="doc1", issuer_full="云南沃森生物技术股份有限公司", stock_code="300142", reviewed=True)]
        )
        resolver = EntityResolver(_tables(WATSON), links)
        registry = _registry({"doc_id": "doc1", "issuer_full": "云南沃森生物技术股份有限公司"})
        # the registry names never occur in the question, so the reviewed leg is out
        result = resolver.resolve("沃森生物的股价表现", registry)
        assert [(e.code, e.basis) for e in result.entities] == [("300142", CONTAINMENT_BASIS)]

    def test_bare_code_resolves_when_known(self) -> None:
        resolver = EntityResolver(_tables(BINHAI))
        result = resolver.resolve("股票002244在20191220日期中的收盘价是多少", Registry([]))
        assert [(e.kind, e.code, e.basis) for e in result.entities] == [
            ("stock", "002244", "问题中的裸代码")
        ]

    def test_unknown_digit_runs_are_ignored(self) -> None:
        resolver = EntityResolver(_tables(BINHAI))
        result = resolver.resolve("股票999999在20210101的收盘价", Registry([]))
        assert result.entities == []

    def test_two_equally_prominent_issuers_yield_no_reviewed_entity(self) -> None:
        links = EntityLinks(
            [
                EntityLink(doc_id="doc1", issuer_full="甲乙丙丁股份有限公司", stock_code="000001", reviewed=True),
                EntityLink(doc_id="doc2", issuer_full="甲乙戊己股份有限公司", stock_code="000002", reviewed=True),
            ]
        )
        registry = _registry(
            {"doc_id": "doc1", "issuer_full": "甲乙丙丁股份有限公司"},
            {"doc_id": "doc2", "issuer_full": "甲乙戊己股份有限公司"},
        )
        resolver = EntityResolver(_tables(), links)
        result = resolver.resolve("甲乙丙丁和甲乙戊己两家公司的对比", registry)
        assert result.entities == []

    def test_one_code_hit_through_two_names_lists_once(self) -> None:
        watson_b = StockEntry(code="300142", canonical="沃森生物", names=[("沃森生物", 603), ("沃森生物B", 1)])
        resolver = EntityResolver(_tables(watson_b))
        result = resolver.resolve("沃森生物和沃森生物B的区别", Registry([]))
        assert [e.matched_name for e in result.entities] == ["沃森生物B"]  # the longer name is the better evidence

    def test_fund_names_resolve_to_fund_codes(self) -> None:
        fund = FundEntry(code="F001", full="第一基金管理公司第一基金", short="第一基金A")
        resolver = EntityResolver(GroundTables(stocks=[], funds=[fund]))
        result = resolver.resolve("第一基金A在20210419的资产净值是多少", Registry([]))
        assert [(e.kind, e.code, e.basis) for e in result.entities] == [
            ("fund", "F001", CONTAINMENT_BASIS)
        ]

    def test_entities_are_sorted_by_kind_then_code(self) -> None:
        resolver = EntityResolver(_tables(GUODIAN, BINHAI))
        result = resolver.resolve("滨江集团和国电电力2021年的表现", Registry([]))
        assert [e.code for e in result.entities] == ["002244", "600795"]


class TestGroundTableLoading:
    def test_round_trip_matches_derivation(self, dataset_db: Path, tmp_path: Path) -> None:
        output_dir = tmp_path / "links"
        build_ground_tables(dataset_db, output_dir)
        assert load_ground_tables(output_dir) == derive_ground_tables(dataset_db)
