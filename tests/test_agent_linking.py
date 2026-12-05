"""Unit tests for the entity-linking ground tables (task 1.1)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from prospectus_qa.agent.linking import (
    FUNDS_FILENAME,
    STOCKS_FILENAME,
    build_ground_tables,
    connect_dataset,
    derive_ground_tables,
)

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
            with pytest.raises(sqlite3.OperationalError):
                connection.execute('INSERT INTO "基金基本信息" VALUES (?, ?, ?)', ("F999", "x", "y"))
        finally:
            connection.close()
