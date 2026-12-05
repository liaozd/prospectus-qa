import shutil
from urllib.parse import quote

import pytest
from fake_downloader import FakeDownloader

from prospectus_qa.data.download import DownloadError
from prospectus_qa.data.ensure import DataError, ensure_data
from prospectus_qa.data.manifest import find_problems

BASE_URL = "http://example.test/dataset"


def run(root, manifest, downloader, components=None, repair=False):
    return ensure_data(
        manifest, root, components, downloader=downloader, base_url=BASE_URL, repair=repair
    )


def test_everything_missing_is_downloaded(mini_dataset):
    root, manifest, files = mini_dataset
    shutil.rmtree(root)
    downloader = FakeDownloader(files, BASE_URL)
    report = run(root, manifest, downloader)
    assert sorted(report.downloaded) == sorted(files)
    assert report.checked == 0
    assert find_problems(manifest, root) == []


def test_good_dataset_needs_no_download(mini_dataset):
    root, manifest, _ = mini_dataset
    downloader = FakeDownloader({}, BASE_URL)  # would raise KeyError if asked for anything
    report = run(root, manifest, downloader)
    assert report.downloaded == []
    assert report.checked == 5
    assert downloader.urls == []


def test_only_missing_files_are_downloaded(mini_dataset):
    root, manifest, files = mini_dataset
    (root / "question.json").unlink()
    (root / "pdf" / "a.PDF").unlink()
    keep = root / "pdf" / "b.PDF"
    before, mtime = keep.read_bytes(), keep.stat().st_mtime_ns
    downloader = FakeDownloader(files, BASE_URL)
    report = run(root, manifest, downloader)
    assert sorted(report.downloaded) == ["pdf/a.PDF", "question.json"]
    assert sorted(downloader.urls) == [f"{BASE_URL}/pdf/a.PDF", f"{BASE_URL}/question.json"]
    assert keep.read_bytes() == before and keep.stat().st_mtime_ns == mtime
    assert report.checked == 3


def test_truncated_file_is_reported_and_left_alone(mini_dataset):
    root, manifest, files = mini_dataset
    truncated = files["pdf/a.PDF"][:-2]
    (root / "pdf" / "a.PDF").write_bytes(truncated)
    downloader = FakeDownloader(files, BASE_URL)
    with pytest.raises(DataError) as exc:
        run(root, manifest, downloader)
    message = str(exc.value)
    assert "size_mismatch: [docs] pdf/a.PDF" in message
    assert "--repair" in message
    assert downloader.urls == []  # an existing file is never overwritten silently
    assert (root / "pdf" / "a.PDF").read_bytes() == truncated


def test_repair_redownloads_files_that_differ(mini_dataset):
    root, manifest, files = mini_dataset
    (root / "pdf" / "a.PDF").write_bytes(files["pdf/a.PDF"][:-2])
    report = run(root, manifest, FakeDownloader(files, BASE_URL), repair=True)
    assert report.downloaded == ["pdf/a.PDF"]
    assert (root / "pdf" / "a.PDF").read_bytes() == files["pdf/a.PDF"]


def test_interrupted_download_is_finished_on_rerun(mini_dataset):
    root, manifest, files = mini_dataset
    shutil.rmtree(root)
    downloader = FakeDownloader(files, BASE_URL)
    downloader.interruptions_left = 1
    with pytest.raises(DownloadError):
        run(root, manifest, downloader)

    # The half-finished download is only a .part file, so nothing looks complete.
    assert [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()] == ["pdf/a.PDF.part"]
    assert {p.kind for p in find_problems(manifest, root)} == {"missing"}

    report = run(root, manifest, downloader)
    assert sorted(report.downloaded) == sorted(files)
    assert not list(root.rglob("*.part"))
    assert find_problems(manifest, root) == []


def test_download_that_fails_verification_is_never_renamed(mini_dataset):
    root, manifest, files = mini_dataset
    shutil.rmtree(root)
    downloader = FakeDownloader(files, BASE_URL)
    downloader.wrong["pdf/a.PDF"] = b"%PDF-1.4\nwrong"  # a broken source
    with pytest.raises(DataError, match="pdf/a.PDF does not match the manifest"):
        run(root, manifest, downloader)
    assert not (root / "pdf" / "a.PDF").exists()
    assert not (root / "pdf" / "a.PDF.part").exists()  # discarded after the second bad attempt
    assert downloader.urls.count(f"{BASE_URL}/pdf/a.PDF") == 2


def test_components_are_fetched_independently(mini_dataset):
    root, manifest, files = mini_dataset
    shutil.rmtree(root)
    report = run(root, manifest, FakeDownloader(files, BASE_URL), components=["questions"])
    assert report.downloaded == ["question.json"]
    assert [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()] == ["question.json"]


def test_non_ascii_paths_are_percent_encoded(mini_dataset):
    root, manifest, files = mini_dataset
    (root / "dataset" / "数据.db").unlink()
    downloader = FakeDownloader(files, BASE_URL)
    run(root, manifest, downloader, components=["db"])
    expected = f"{BASE_URL}/{quote('dataset/数据.db')}"
    assert downloader.urls == [expected]
    assert "%E6%95%B0%E6%8D%AE" in expected  # the CJK name is escaped, not sent raw
