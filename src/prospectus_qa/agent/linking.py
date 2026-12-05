"""Ground tables for entity linking, derived from the dataset database.

The database has no ready-made name-to-code dictionary, so the linking layer
derives one: stock names appear only as short names inside the fund holdings
detail, fund full and short names live in the fund basics table. Derivation is
pure SQL over a read-only connection and deterministic by construction — the
same database yields byte-identical files, which is what the unit tests assert.

Noise handling follows the one rule the data needs: rows with an empty code or
an empty name carry no identity and are dropped; a code traded under several
names keeps the most frequent one as canonical and records the rest (the
reverse direction — one name under several codes — is left in the table and
rejected at resolution time, where a name must hit exactly one code).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

DATASET_DB_RELATIVE = Path("dataset") / "博金杯比赛数据.db"
STOCK_HOLDINGS_TABLE = "基金股票持仓明细"
FUND_BASIC_TABLE = "基金基本信息"
STOCKS_FILENAME = "stocks.json"
FUNDS_FILENAME = "funds.json"


def connect_dataset(db_path: Path) -> sqlite3.Connection:
    """A read-only connection to the dataset database; the source is never written."""
    resolved = db_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"dataset database not found: {db_path}")
    return sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)


@dataclass(frozen=True)
class StockEntry:
    """One stock code, its canonical name and every name it traded under."""

    code: str
    canonical: str
    names: list[tuple[str, int]]

    @property
    def ambiguous(self) -> bool:
        return len(self.names) > 1


@dataclass(frozen=True)
class FundEntry:
    """One fund code with its full and short name from the fund basics table."""

    code: str
    full: str
    short: str


@dataclass(frozen=True)
class GroundTables:
    stocks: list[StockEntry]
    funds: list[FundEntry]


def derive_ground_tables(db_path: Path) -> GroundTables:
    """Read the holdings and fund basics tables into the sorted ground tables."""
    connection = connect_dataset(db_path)
    try:
        stocks = _stock_entries(connection)
        funds = _fund_entries(connection)
    finally:
        connection.close()
    return GroundTables(stocks=stocks, funds=funds)


def _stock_entries(connection: sqlite3.Connection) -> list[StockEntry]:
    rows = connection.execute(
        f'SELECT trim("股票代码"), trim("股票名称"), count(*) FROM "{STOCK_HOLDINGS_TABLE}"'
        ' WHERE trim("股票代码") <> \'\' AND trim("股票名称") <> \'\''
        ' GROUP BY trim("股票代码"), trim("股票名称")'
    ).fetchall()
    by_code: dict[str, list[tuple[str, int]]] = {}
    for code, name, count in rows:
        by_code.setdefault(code, []).append((name, count))
    entries: list[StockEntry] = []
    for code in sorted(by_code):
        names = sorted(by_code[code], key=lambda item: (-item[1], item[0]))
        entries.append(StockEntry(code=code, canonical=names[0][0], names=names))
    return entries


def _fund_entries(connection: sqlite3.Connection) -> list[FundEntry]:
    rows = connection.execute(
        f'SELECT trim("基金代码"), trim("基金全称"), trim("基金简称"), count(*) FROM "{FUND_BASIC_TABLE}"'
        ' WHERE trim("基金代码") <> \'\' GROUP BY trim("基金代码"), trim("基金全称"), trim("基金简称")'
    ).fetchall()
    by_code: dict[str, list[tuple[str, str, int]]] = {}
    for code, full, short, count in rows:
        by_code.setdefault(code, []).append((full, short, count))
    entries: list[FundEntry] = []
    for code in sorted(by_code):
        variants = sorted(by_code[code], key=lambda item: (-item[2], item[0], item[1]))
        full, short, _ = variants[0]
        entries.append(FundEntry(code=code, full=full, short=short))
    return entries


def save_ground_tables(tables: GroundTables, output_dir: Path) -> None:
    """Write ``stocks.json`` and ``funds.json``; repeated runs are byte-identical."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stocks_payload = {
        "stocks": [
            {
                "code": entry.code,
                "canonical": entry.canonical,
                "ambiguous": entry.ambiguous,
                "names": [[name, count] for name, count in entry.names],
            }
            for entry in tables.stocks
        ]
    }
    funds_payload = {
        "funds": [
            {"code": entry.code, "full": entry.full, "short": entry.short}
            for entry in tables.funds
        ]
    }
    (output_dir / STOCKS_FILENAME).write_text(_json_text(stocks_payload), encoding="utf-8")
    (output_dir / FUNDS_FILENAME).write_text(_json_text(funds_payload), encoding="utf-8")


def _json_text(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def build_ground_tables(db_path: Path, output_dir: Path) -> GroundTables:
    """Derive the ground tables from the database and save them under ``output_dir``."""
    tables = derive_ground_tables(db_path)
    save_ground_tables(tables, output_dir)
    return tables
