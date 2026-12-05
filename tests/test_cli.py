import shutil
from urllib.parse import unquote

import pytest
from fake_downloader import FakeDownloader

from prospectus_qa import cli
from prospectus_qa.cli import build_parser, manage_main
from prospectus_qa.config import DEFAULT_DATASET_BASE_URL


def test_help_lists_required_arguments(capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--input INPUT" in out
    assert "--output OUTPUT" in out


def test_input_and_output_are_required(capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--input", "questions.jsonl"])
    assert exc.value.code == 2
    assert "--output" in capsys.readouterr().err


def _write_manifest(mini_dataset, tmp_path):
    _, manifest, _ = mini_dataset
    path = tmp_path / "dataset_manifest.yaml"
    manifest.dump(path)
    return path


def test_data_verify_passes_on_a_good_dataset(mini_dataset, tmp_path, capsys):
    root, _, _ = mini_dataset
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    assert manage_main(["data", "--config-dir", str(tmp_path), "verify",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path)]) == 0
    assert "OK: 5 file(s) match the manifest" in capsys.readouterr().out


def test_data_verify_names_the_broken_files(mini_dataset, tmp_path, capsys):
    root, _, _ = mini_dataset
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    (root / "question.json").unlink()
    assert manage_main(["data", "--config-dir", str(tmp_path), "verify",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path)]) == 1
    captured = capsys.readouterr()
    assert "missing: [questions] question.json" in captured.out
    assert "1 file(s) do not match the manifest" in captured.err


def test_data_ensure_downloads_only_what_is_missing(mini_dataset, tmp_path, monkeypatch, capsys):
    root, _, files = mini_dataset
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    (root / "pdf" / "a.PDF").unlink()
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    assert manage_main(["data", "--config-dir", str(tmp_path), "ensure",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path)]) == 0
    captured = capsys.readouterr()
    assert "downloading pdf/a.PDF" in captured.err
    assert "OK: downloaded 1 file(s), 4 already present" in captured.out
    assert (root / "pdf" / "a.PDF").read_bytes() == files["pdf/a.PDF"]


def test_data_ensure_reports_a_truncated_file(mini_dataset, tmp_path, monkeypatch, capsys):
    root, _, files = mini_dataset
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    (root / "pdf" / "a.PDF").write_bytes(files["pdf/a.PDF"][:-1])
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    assert manage_main(["data", "--config-dir", str(tmp_path), "ensure",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path)]) == 1
    err = capsys.readouterr().err
    assert "size_mismatch: [docs] pdf/a.PDF" in err
    assert fake.urls == []


def test_data_ensure_reports_download_failures_on_one_line(mini_dataset, tmp_path, monkeypatch, capsys):
    root, _, files = mini_dataset
    (root / "pdf" / "a.PDF").unlink()
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    fake.interruptions_left = 99  # every attempt fails
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    assert manage_main(["data", "--config-dir", str(tmp_path), "ensure",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path)]) == 1
    err = capsys.readouterr().err
    assert "error: connection dropped while fetching" in err
    assert "resumed on the next run" in err
    assert "Traceback" not in err


def _point_qa_entry_at(tmp_path, monkeypatch, dataset_dir):
    monkeypatch.setenv("PROSPECTUS_QA_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("PROSPECTUS_QA_DATASET__DIR", str(dataset_dir))


def test_qa_entry_secures_the_dataset_before_running(mini_dataset, tmp_path, monkeypatch, capsys):
    root, _, files = mini_dataset
    shutil.rmtree(root)
    _write_manifest(mini_dataset, tmp_path)
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    _point_qa_entry_at(tmp_path, monkeypatch, root)
    monkeypatch.setenv("PROSPECTUS_QA_INGEST__KB_PATH", str(tmp_path / "absent" / "kb.sqlite"))

    code = cli.main(["--input", "questions.jsonl", "--output", "answers.jsonl"])
    # The dataset was secured, then the run stopped: the mini dataset carries no
    # knowledge base, and answering needs one built by `ingest run` first.
    assert code == 1
    captured = capsys.readouterr()
    assert "ingest run" in captured.err

    # The docs and db components were fetched (routing is on by default and
    # reads the dataset database read-only); the questions component was not.
    fetched = sorted(unquote(url).removeprefix(DEFAULT_DATASET_BASE_URL + "/") for url in fake.urls)
    assert fetched == sorted(p for p in files if p.startswith(("pdf/", "pdf_txt_file/", "dataset/")))
    assert not (root / "question.json").exists()

    # doc_only routing goes back to fetching the docs component alone
    shutil.rmtree(root)
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    _point_qa_entry_at(tmp_path, monkeypatch, root)
    monkeypatch.setenv("PROSPECTUS_QA_INGEST__KB_PATH", str(tmp_path / "absent" / "kb.sqlite"))
    assert cli.main(["--input", "questions.jsonl", "--output", "answers.jsonl", "--routing", "doc_only"]) == 1
    fetched = sorted(unquote(url).removeprefix(DEFAULT_DATASET_BASE_URL + "/") for url in fake.urls)
    assert fetched == sorted(p for p in files if p.startswith(("pdf/", "pdf_txt_file/")))


def test_qa_entry_stops_on_a_broken_dataset(mini_dataset, tmp_path, monkeypatch, capsys):
    root, _, files = mini_dataset
    _write_manifest(mini_dataset, tmp_path)
    (root / "pdf" / "a.PDF").write_bytes(files["pdf/a.PDF"][:-1])
    fake = FakeDownloader(files, DEFAULT_DATASET_BASE_URL)
    monkeypatch.setattr(cli, "make_downloader", lambda: fake)
    _point_qa_entry_at(tmp_path, monkeypatch, root)

    assert cli.main(["--input", "questions.jsonl", "--output", "answers.jsonl"]) == 1
    captured = capsys.readouterr()
    assert "size_mismatch: [docs] pdf/a.PDF" in captured.err
    assert "not implemented yet" not in captured.err  # never ran on bad data
    assert fake.urls == []


def test_linking_build_drafts_links_and_keeps_reviewed(mini_dataset, tmp_path, capsys):
    from test_agent_linking import _write_dataset_db

    from prospectus_qa.agent.linking import EntityLink, load_entity_links, save_entity_links
    from prospectus_qa.ingest.registry import RegistryEntry, save_registry

    root, _manifest, _files = mini_dataset
    manifest_path = _write_manifest(mini_dataset, tmp_path)
    (root / "dataset").mkdir(exist_ok=True)
    _write_dataset_db(root / "dataset" / "博金杯比赛数据.db")
    save_registry(
        [RegistryEntry(doc_id="a", source_file="a.PDF", issuer_full="平安银行集团股份有限公司")],
        tmp_path / "registry.yaml",
    )
    # A reviewer has already confirmed a link for a doc the registry no longer lists.
    reviewed = EntityLink(doc_id="legacy", issuer_full="老公司股份有限公司", stock_code="000001",
                          stock_name="老公司", reviewed=True)
    save_entity_links([reviewed], tmp_path / "entity_links.yaml")

    code = manage_main(["linking", "--config-dir", str(tmp_path), "build",
                        "--dataset-dir", str(root), "--manifest", str(manifest_path),
                        "--links-dir", str(tmp_path / "links")])
    assert code == 0
    out = capsys.readouterr().out
    assert "1 issuer(s) matched against 3 stock code(s): 1 linked, 0 ambiguous, 0 not found" in out
    assert "the drafts are not reviewed yet" in out
    saved = load_entity_links(tmp_path / "entity_links.yaml")
    assert [entry.doc_id for entry in saved.entries] == ["a", "legacy"]
    assert saved.lookup("a").stock_code == "000001"
    assert saved.lookup("legacy") == reviewed  # the reviewed link survived the redraft
