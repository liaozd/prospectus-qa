"""Entity linking: from company names to dataset stock codes.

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

On top of the ground tables sits the reviewed layer: one link per issuer of the
document registry, drafted by matching the issuer's suffix-stripped full name
against the library names, written to ``config/entity_links.yaml`` for human
review. Like the document registry, a reviewer-confirmed link is never
overwritten by a re-run, and unreviewed drafts do not take part in resolution.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel

from ..ingest.registry import Registry
from .routing import _SUFFIXES as COMPANY_SUFFIXES

DATASET_DB_RELATIVE = Path("dataset") / "博金杯比赛数据.db"
STOCK_HOLDINGS_TABLE = "基金股票持仓明细"
FUND_BASIC_TABLE = "基金基本信息"
STOCKS_FILENAME = "stocks.json"
FUNDS_FILENAME = "funds.json"
ENTITY_LINKS_FILENAME = "entity_links.yaml"
MIN_CANDIDATE_NAME_CHARS = 2
"""Library names shorter than this match too much; even a reviewed layer
should not see one-character candidates."""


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


class LinkCandidate(BaseModel):
    """One library name-code pair an issuer could be linked to."""

    code: str
    name: str


class EntityLink(BaseModel):
    """One issuer's link to a stock code, drafted for human review.

    An unresolved draft leaves ``stock_code`` empty and says why in ``note``
    (with every candidate it saw when the match was ambiguous); a reviewer
    fills or corrects the code and sets ``reviewed``.
    """

    doc_id: str
    issuer_full: str
    stock_code: str = ""
    stock_name: str = ""
    basis: str = ""
    candidates: list[LinkCandidate] = []
    note: str = ""
    reviewed: bool = False


class EntityLinks:
    """The links of one ``entity_links.yaml``, keyed by doc_id."""

    def __init__(self, entries: list[EntityLink]) -> None:
        self.entries = entries
        self.by_doc_id = {entry.doc_id: entry for entry in entries}

    def lookup(self, doc_id: str) -> EntityLink | None:
        return self.by_doc_id.get(doc_id)


def load_entity_links(path: Path) -> EntityLinks:
    """Read an ``entity_links.yaml``; a missing file means no links yet."""
    path = Path(path)
    if not path.exists():
        return EntityLinks([])
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = [EntityLink.model_validate(item) for item in raw.get("links", [])]
    return EntityLinks(entries)


def save_entity_links(entries: list[EntityLink], path: Path) -> None:
    """Write ``entity_links.yaml``, sorted by doc_id so diffs stay readable."""
    ordered = sorted(entries, key=lambda entry: entry.doc_id)
    payload = {"links": [entry.model_dump() for entry in ordered]}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")


def merge_link_draft(draft: list[EntityLink], existing: list[EntityLink]) -> list[EntityLink]:
    """Fold a new draft into the links: reviewed entries win, new docs are appended."""
    reviewed = {entry.doc_id: entry for entry in existing if entry.reviewed}
    kept_unreviewed = {entry.doc_id: entry for entry in existing if not entry.reviewed}
    merged: list[EntityLink] = []
    seen: set[str] = set()
    for entry in draft:
        seen.add(entry.doc_id)
        merged.append(reviewed.get(entry.doc_id, entry))
    for doc_id, entry in reviewed.items():
        if doc_id not in seen:
            merged.append(entry)
    for doc_id, entry in kept_unreviewed.items():
        if doc_id not in seen:
            merged.append(entry)
    return merged


@dataclass(frozen=True)
class LinkingReport:
    """The coverage a draft run achieved, in three partitions."""

    resolved: list[EntityLink]
    ambiguous: list[EntityLink]
    not_found: list[EntityLink]


def issuer_core(issuer_full: str) -> str:
    """The issuer's full name without its legal suffix."""
    for suffix in COMPANY_SUFFIXES:
        if issuer_full.endswith(suffix):
            return issuer_full[: -len(suffix)]
    return issuer_full


def draft_links(registry: Registry, tables: GroundTables) -> tuple[list[EntityLink], LinkingReport]:
    """One drafted link per registry entry, plus the coverage report.

    A candidate is a library name contained in the issuer's suffix-stripped
    full name (equality being the strongest form); several codes matching one
    issuer stay unresolved with every candidate listed, and so does an issuer
    the library knows nothing about.
    """
    draft: list[EntityLink] = []
    report = LinkingReport(resolved=[], ambiguous=[], not_found=[])
    for entry in registry.entries:
        link = EntityLink(doc_id=entry.doc_id, issuer_full=entry.issuer_full)
        if not entry.issuer_full:
            link.note = "注册表条目缺少发行人全称"
            report.not_found.append(link)
            draft.append(link)
            continue
        core = issuer_core(entry.issuer_full)
        candidates = _candidates_for(core, tables)
        if not candidates:
            link.note = "库内名称中无包含匹配"
            report.not_found.append(link)
        elif len(candidates) == 1:
            only = candidates[0]
            link.stock_code, link.stock_name = only.code, only.name
            if only.name == core:
                link.basis = f"库内「{only.name}」与发行人核心完全相等"
            else:
                link.basis = f"库内「{only.name}」包含于发行人核心「{core}」"
            report.resolved.append(link)
        else:
            link.candidates = candidates
            link.note = "多候选待人工裁定"
            report.ambiguous.append(link)
        draft.append(link)
    return draft, report


def _candidates_for(core: str, tables: GroundTables) -> list[LinkCandidate]:
    """Library names contained in ``core``, deduplicated by code, best first."""
    found: dict[str, LinkCandidate] = {}
    for stock in tables.stocks:
        for name, _count in stock.names:
            if len(name) < MIN_CANDIDATE_NAME_CHARS or (name != core and name not in core):
                continue
            better = (
                stock.code not in found
                or len(name) > len(found[stock.code].name)
                or (len(name) == len(found[stock.code].name) and name < found[stock.code].name)
            )
            if better:
                found[stock.code] = LinkCandidate(code=stock.code, name=name)
    return sorted(found.values(), key=lambda item: (item.name != core, -len(item.name), item.name))
