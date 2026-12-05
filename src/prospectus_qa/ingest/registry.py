"""The document registry: who issued which document, under what short name.

The QA pipeline routes a question by company name, so it needs the issuer's
full name, the short name people use in questions, and the document type for
every doc_id. The registry lives in ``config/registry.yaml``, in the repo, so
corrections are reviewable and versioned.

A draft is extracted from the text layer of the first three pages only — no
layout parser, no full parse. The running header repeats the issuer's full name
on every page, which is the one signal present in all 80 documents, including
those whose first page is a scanned image. The draft is a draft: ``reviewed``
is false, and an entry a reviewer has corrected is never overwritten by a
re-run — reviewed entries win, both over the draft and over re-extraction.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import yaml
from pydantic import BaseModel

COVER_PAGES = 3
"""Pages whose text layer a draft is extracted from."""
REGISTRY_FILENAME = "registry.yaml"

_COMPANY = re.compile(r"[\u4e00-\u9fff]{2,30}股份有限公司")
_ROLE_BEFORE_NAME = re.compile(r"[：:，,；;（）()、]$")
_LEADING_ROLE = re.compile(r"^(?:联席主承销商|联合主承销商|副主承销商|主承销商|保荐机构|保荐人|承销商|发行人)")
_DOC_TYPE = re.compile(
    r"(首次公开发行|公开增发|向特定对象发行|非公开发行|增发)[\u4e00-\u9fffA-Za-z（）()]{0,12}?(招股意向书|招股说明书)"
)
_DOC_TYPE_BARE = re.compile(r"招股[说意]向?书")
_SHORT_NAME = re.compile(r"股票简称[：:]\s*([^\s，,。；;（）()]{1,10})")


class RegistryEntry(BaseModel):
    doc_id: str
    source_file: str
    issuer_full: str = ""
    issuer_short: str = ""
    """The name a question is likely to use; empty in a draft until a reviewer fills it."""

    doc_type: str = ""
    reviewed: bool = False


class Registry:
    """The documents of one ``registry.yaml``, keyed by doc_id."""

    def __init__(self, entries: list[RegistryEntry]) -> None:
        self.entries = entries
        self.by_doc_id = {entry.doc_id: entry for entry in entries}

    def lookup(self, doc_id: str) -> RegistryEntry | None:
        return self.by_doc_id.get(doc_id)

    def by_issuer(self, name: str) -> list[RegistryEntry]:
        """Entries whose full or short name contains ``name``."""
        return [
            entry
            for entry in self.entries
            if (name in entry.issuer_full or (entry.issuer_short and name in entry.issuer_short))
        ]


def load_registry(path: Path) -> Registry:
    """Read a ``registry.yaml``; the file must exist."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    entries = [RegistryEntry.model_validate(item) for item in raw.get("documents", [])]
    return Registry(entries)


def save_registry(entries: list[RegistryEntry], path: Path) -> None:
    """Write ``registry.yaml``, keeping a stable order so diffs stay readable."""
    ordered = sorted(entries, key=lambda entry: entry.doc_id)
    payload = {"documents": [entry.model_dump() for entry in ordered]}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")


def merge_draft(draft: list[RegistryEntry], existing: list[RegistryEntry]) -> list[RegistryEntry]:
    """Fold a new draft into the registry: reviewed entries win, new docs are appended."""
    reviewed = {entry.doc_id: entry for entry in existing if entry.reviewed}
    kept_unreviewed = {entry.doc_id: entry for entry in existing if not entry.reviewed}
    merged: list[RegistryEntry] = []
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


def draft_entry(doc_id: str, source_file: str, page_texts: list[str]) -> RegistryEntry:
    """A first pass at who issued ``doc_id``, from the text of its first pages."""
    name = _most_frequent_company(page_texts)
    doc_type = _doc_type_of(page_texts)
    short = ""
    for page in page_texts:
        if (match := _SHORT_NAME.search(page)) is not None:
            short = match.group(1)
            break
    return RegistryEntry(
        doc_id=doc_id, source_file=source_file, issuer_full=name, issuer_short=short, doc_type=doc_type, reviewed=False
    )


def _most_frequent_company(page_texts: list[str]) -> str:
    """The company name the running headers repeat most.

    Names are matched as pure Chinese runs ending in ``股份有限公司``; an IPO
    issuer is always a joint-stock company, and matching that suffix alone
    keeps ``有限责任公司`` intermediaries and investors out. A name counts as
    the issuer's only when nothing role-like precedes it — a separator such as
    ``（主承销商）`` or ``、``, or a leading role word that runs into the name
    when the PDF has no space there. A page counts once, which is what breaks
    the tie between a Hong Kong announcement page in traditional characters
    (青岛银行's first page) and the running headers in simplified ones.
    """
    weight: Counter[str] = Counter()
    pages: Counter[str] = Counter()
    for page in page_texts:
        names_here: set[str] = set()
        for line in page.splitlines():
            stripped = line.replace(" ", "")
            match = _COMPANY.search(stripped)
            if match is None:
                continue
            name = match.group()
            prefix = stripped[: match.start()]
            role = bool(_ROLE_BEFORE_NAME.search(prefix) or _LEADING_ROLE.match(name))
            names_here.add(name)
            weight[name] += 1 if role else 3
        pages.update(names_here)
    if not weight:
        return ""
    best = max(weight.items(), key=lambda item: (pages[item[0]], item[1], len(item[0])))
    return best[0]


def _doc_type_of(page_texts: list[str]) -> str:
    """The document type as the cover states it, full phrase first."""
    for page in page_texts:
        stripped = "".join(page.split())
        full = _DOC_TYPE.search(stripped)
        if full is not None:
            return full.group()
        bare = _DOC_TYPE_BARE.search(stripped)
        if bare is not None:
            return bare.group()
    return ""


def draft_for_pdf(pdf_path: Path, pages: list[str]) -> RegistryEntry:
    """A draft entry for one PDF from the text of its first pages."""
    return draft_entry(pdf_path.stem, pdf_path.name, pages)


def draft_from_dataset(pdf_dir: Path, *, cover_pages: int = COVER_PAGES) -> list[RegistryEntry]:
    """A draft entry for every PDF in ``pdf_dir``, reading only the cover pages."""
    from .page_text import extract_pages

    entries: list[RegistryEntry] = []
    for pdf_path in sorted(pdf_dir.glob("*.PDF")):
        page_numbers = list(range(1, cover_pages + 1))
        texts = []
        for raw in extract_pages(pdf_path, page_numbers):
            texts.append(raw.text)
        entries.append(draft_for_pdf(pdf_path, texts))
    return entries
