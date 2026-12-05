import pytest

from prospectus_qa.data.manifest import build_manifest

PDF = b"%PDF-1.4\nfake"

# A miniature dataset with the same layout as the real one.
MINI_FILES: dict[str, bytes] = {
    "pdf/a.PDF": PDF + b"a",
    "pdf/b.PDF": PDF + b"bb",
    "pdf_txt_file/a.txt": b"text of a",
    "question.json": b'{"id": 0}\n',
    "dataset/数据.db": b"SQLite format 3\x00" + b"\x00" * 100,
}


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
