"""The document registry: a draft from the cover pages, corrections that stick."""

from __future__ import annotations

from prospectus_qa.ingest.registry import (
    Registry,
    RegistryEntry,
    draft_entry,
    load_registry,
    merge_draft,
    save_registry,
)


def test_the_running_header_gives_the_issuer_name() -> None:
    pages = [
        "苏州东微半导体股份有限公司 招股意向书\n首次公开发行股票并在科创板上市\n招股意向书\n（住所：苏州工业园区）",
        "苏州东微半导体股份有限公司 招股意向书\n1-1-1\n发行人声明\n中国证监会、上海证券交易所…",
        "苏州东微半导体股份有限公司 招股意向书\n1-1-2\n保荐机构（主承销商） 中国国际金融股份有限公司",
    ]

    entry = draft_entry("d", "d.PDF", pages)

    assert entry.issuer_full == "苏州东微半导体股份有限公司"
    assert entry.doc_type == "首次公开发行股票并在科创板上市招股意向书"
    assert entry.reviewed is False


def test_a_role_prefix_does_not_become_the_issuer() -> None:
    # 增发 documents name the sponsor on the cover; only the issuer is a
    # standalone line.
    pages = [
        (
            "招股意向书（封卷稿）\n1-1-1\n国电电力发展股份有限公司\n公开增发A股招股意向书\n"
            "股票简称：国电电力 股票代码：600795\n保荐人(主承销商) 中国国际金融有限公司"
        )
    ]
    entry = draft_entry("d", "d.PDF", pages)

    assert entry.issuer_full == "国电电力发展股份有限公司"
    assert (entry.issuer_short, entry.doc_type) == ("国电电力", "公开增发A股招股意向书")


def test_the_cover_of_a_scanned_first_page_falls_back_to_the_headers() -> None:
    # 国科微's first page is one image with no text layer.
    pages = [
        "",
        (
            "湖南国科微电子股份有限公司 招股意向书\n2\n发行概况\n发行股票类型 人民币普通股（A 股）\n"
            "保荐机构（主承销商） 华泰联合证券有限责任公司"
        ),
    ]

    entry = draft_entry("d", "d.PDF", pages)

    assert entry.issuer_full == "湖南国科微电子股份有限公司"


def test_running_headers_beat_a_traditional_first_page() -> None:
    # 青岛银行's first page is a Hong Kong announcement in traditional characters;
    # the simplified name wins because it repeats on later pages.
    pages = [
        "香港交易及結算所有限公司及香港聯合交易所有限公司對本公告的內容概不負責\n青島銀行股份有限公司 *\n青島銀行股份有限公司董事會",
        "青岛银行股份有限公司\n首次公开发行股票（ A 股）\n招股意向书",
        "青岛银行股份有限公司  首次公开发行股票招股意向书\n1-1-2",
    ]

    entry = draft_entry("d", "d.PDF", pages)

    assert entry.issuer_full == "青岛银行股份有限公司"
    assert entry.doc_type == "首次公开发行股票（A股）招股意向书"


def test_a_cover_without_any_company_name_gives_an_empty_draft() -> None:
    entry = draft_entry("d", "d.PDF", ["一页没有名字的文字", "另一页"])

    assert entry.issuer_full == ""
    assert entry.doc_type in ("", "招股意向书")  # the text may or may not carry one


def test_the_registry_round_trips_through_yaml(tmp_path) -> None:
    entries = [
        RegistryEntry(
            doc_id="b", source_file="b.PDF", issuer_full="青岛银行股份有限公司", issuer_short="青岛银行", doc_type="招股意向书", reviewed=True
        ),
        RegistryEntry(doc_id="a", source_file="a.PDF", issuer_full="苏州东微半导体股份有限公司", doc_type="招股意向书"),
    ]

    save_registry(entries, tmp_path / "registry.yaml")
    loaded = load_registry(tmp_path / "registry.yaml")

    assert isinstance(loaded, Registry)
    assert [entry.doc_id for entry in loaded.entries] == ["a", "b"]  # stable order
    assert loaded.lookup("b").issuer_short == "青岛银行"
    assert loaded.by_issuer("东微")[0].doc_id == "a"
    assert loaded.lookup("missing") is None


def test_a_reviewed_entry_survives_a_rebuilt_draft() -> None:
    reviewed = RegistryEntry(
        doc_id="d",
        source_file="d.PDF",
        issuer_full="苏州东微半导体股份有限公司",
        issuer_short="东微",
        doc_type="招股意向书",
        reviewed=True,
    )
    draft = RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="提取错了的名字", doc_type="")
    other = RegistryEntry(doc_id="e", source_file="e.PDF", issuer_full="青岛银行股份有限公司", reviewed=True)

    merged = merge_draft([draft], [reviewed, other])

    assert merged == [reviewed, other]  # the correction stands, unlisted docs are kept


def test_an_unreviewed_draft_entry_is_replaced_by_the_new_one() -> None:
    old = RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="旧草稿")
    new = RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="新草稿", doc_type="招股意向书")

    merged = merge_draft([new], [old])

    assert merged == [new]


def test_questions_are_answered_with_the_corrected_name(tmp_path) -> None:
    # The QA pipeline loads the registry and routes by the corrected name.
    save_registry(
        [RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="提取的名字", reviewed=False)],
        tmp_path / "registry.yaml",
    )
    save_registry(
        [RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="苏州东微半导体股份有限公司", issuer_short="东微", reviewed=True)],
        tmp_path / "registry.yaml",
    )

    registry = load_registry(tmp_path / "registry.yaml")

    assert [entry.doc_id for entry in registry.by_issuer("东微半导体")] == ["d"]
    assert registry.lookup("d").issuer_full == "苏州东微半导体股份有限公司"
