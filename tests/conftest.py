import pytest

from prospectus_qa.data.manifest import build_manifest
from prospectus_qa.llm.config import CHAT_BASE_URL_ENV, EMBED_BASE_URL_ENV, PROFILE_ENV

PDF = b"%PDF-1.4\nfake"

# A miniature dataset with the same layout as the real one.
MINI_FILES: dict[str, bytes] = {
    "pdf/a.PDF": PDF + b"a",
    "pdf/b.PDF": PDF + b"bb",
    "pdf_txt_file/a.txt": b"text of a",
    "question.json": b'{"id": 0}\n',
    "dataset/数据.db": b"SQLite format 3\x00" + b"\x00" * 100,
}


@pytest.fixture(autouse=True)
def no_machine_llm_env(monkeypatch):
    """Keep the developer's .env out of the tests.

    Tests that exercise the command line load the real `.env`, and its model
    overrides would leak into every later test that reads configuration. Each
    test pins whatever model environment it needs.
    """
    for name in (PROFILE_ENV, CHAT_BASE_URL_ENV, EMBED_BASE_URL_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def mini_dataset(tmp_path):
    """Write the miniature dataset under ``tmp_path/ds``.

    Returns ``(root, manifest, files)`` where ``files`` maps each relative path
    to its bytes, ready to be served by a fake downloader.
    """
    root = tmp_path / "ds"
    for relative, data in MINI_FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root, build_manifest(root), dict(MINI_FILES)


def _knowledge_base(path, documents):
    """A knowledge base holding the given ``(parsed, canonical)`` documents."""
    from prospectus_qa.ingest import build_sections, label_pages, merge_tables
    from prospectus_qa.storage import KnowledgeBase

    base = KnowledgeBase(path)
    for parsed, canonical in documents:
        base.replace_document(
            parsed, canonical, label_pages(parsed, canonical), merge_tables(parsed), build_sections(parsed, canonical)
        )
    return base


@pytest.fixture
def sample_kb(tmp_path):
    """A knowledge base holding the shared sample document."""
    from sample_corpus import sample_documents

    base = _knowledge_base(tmp_path / "sample.sqlite", [sample_documents()])
    yield base
    base.close()


@pytest.fixture
def outline_kb(tmp_path):
    """A knowledge base holding the three-page outline document, sections included."""
    from sample_corpus import outline_document

    base = _knowledge_base(tmp_path / "outline.sqlite", [outline_document()])
    yield base
    base.close()
