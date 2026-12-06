import shutil
from urllib.parse import unquote

import pytest
from fake_downloader import FakeDownloader

from prospectus_qa import cli
from prospectus_qa.cli import build_parser, manage_main
from prospectus_qa.config import DEFAULT_DATASET_BASE_URL


def test_ingest_run_exposes_and_forwards_the_chunk_knobs(tmp_path, monkeypatch, capsys) -> None:
    from prospectus_qa.ingest.pipeline import AuditReport

    with pytest.raises(SystemExit) as raised:
        manage_main(["ingest", "--config-dir", str(tmp_path / "config"), "run", "--help"])
    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    assert "--chunk-pages" in help_text and "--timeout" in help_text

    seen = {}

    def fake_run(settings, config_dir, **kwargs):
        seen.update(kwargs)
        return AuditReport()

    monkeypatch.setattr(cli, "load_env_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "ensure_from_settings", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "run_ingestion", fake_run)

    assert (
        manage_main(
            [
                "ingest",
                "--config-dir",
                str(tmp_path / "config"),
                "run",
                "--chunk-pages",
                "40",
                "--timeout",
                "600",
            ]
        )
        == 0
    )
    assert (seen["chunk_pages"], seen["timeout"]) == (40, 600.0)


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


# --- P0 task 7.6: variants from the command line, the run metadata, gold as input ---

import json

from prospectus_qa.agent.schema import read_answers, read_questions
from prospectus_qa.ingest.registry import RegistryEntry, save_registry
from prospectus_qa.runinfo import file_digest, load_run_metadata, run_metadata_path

MODELS = """
active_profile: first
profiles:
  first:
    kind: hosted
    chat: {base_url: "http://127.0.0.1:9/v1", model: first-model}
    embed: {base_url: "http://127.0.0.1:9/v1", model: embed}
  second:
    kind: local
    chat: {base_url: "http://127.0.0.1:8/v1", model: second-model}
    embed: {base_url: "http://127.0.0.1:8/v1", model: embed}
"""


def test_variant_flags_parse_into_switches() -> None:
    assert cli.parse_variants(None) == {}
    flags = cli.parse_variants(["verifier=off", "single_agent=ON", "retrieval=lexical"])
    assert flags == {"verifier": False, "single_agent": True, "retrieval": "lexical"}
    for bad, message in [
        ("verifier", "NAME=VALUE"),
        ("verifiy=off", "unknown variant 'verifiy'"),
        ("verifier=maybe", "use on or off"),
        ("retrieval=hybrid", "task 4.11"),
    ]:
        with pytest.raises(ValueError, match=message):
            cli.parse_variants([bad])


def test_an_unknown_variant_is_a_usage_error(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--input", "q.jsonl", "--output", "a.jsonl", "--variant", "retrieval=hybrid"])
    assert exc.value.code == 2
    assert "task 4.11" in capsys.readouterr().err


def test_profile_prints_the_profile_in_effect(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "models.yaml").write_text(MODELS, encoding="utf-8")
    args = ["profile", "--config-dir", str(tmp_path)]
    assert manage_main(args) == 0
    assert capsys.readouterr().out == "first\n"  # the configured active profile
    assert manage_main([*args, "--profile", "second"]) == 0
    assert capsys.readouterr().out == "second\n"  # a name wins
    monkeypatch.setenv("PROSPECTUS_QA_LLM_PROFILE", "second")
    assert manage_main(args) == 0
    assert capsys.readouterr().out == "second\n"  # then the environment
    assert manage_main([*args, "--profile", "third"]) == 1
    assert "unknown model profile 'third'" in capsys.readouterr().err  # one line, no traceback


def _gold_line(qid: str) -> str:
    return json.dumps(
        {"question_id": qid, "question": f"题 {qid}", "category": "text", "answer": "答案", "route": "doc"},
        ensure_ascii=False,
    ) + "\n"


def test_the_questions_of_a_run_come_from_the_gold_files(tmp_path, capsys) -> None:
    gold = tmp_path / "gold"
    gold.mkdir()
    (gold / "official.jsonl").write_text(_gold_line("q2") + _gold_line("q1"), encoding="utf-8")
    (gold / "extra.jsonl").write_text(_gold_line("s1"), encoding="utf-8")

    # every *.jsonl of the directory is one subset: files in name order, lines in file order
    assert manage_main(["questions", "--gold-dir", str(gold)]) == 0
    exported = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert exported == [
        {"question_id": "s1", "question": "题 s1"},
        {"question_id": "q2", "question": "题 q2"},
        {"question_id": "q1", "question": "题 q1"},
    ]
    # one subset, into a file run.py can read
    out = tmp_path / "run" / "questions.jsonl"
    assert manage_main(["questions", "--gold-dir", str(gold), "--subset", "extra", "-o", str(out)]) == 0
    assert read_questions(out) == [("s1", "题 s1")]
    # a subset without a file, and a question id shared by two subsets, are errors
    assert manage_main(["questions", "--gold-dir", str(gold), "--subset", "nope"]) == 1
    assert "no gold file for subset" in capsys.readouterr().err
    (gold / "extra.jsonl").write_text(_gold_line("q1"), encoding="utf-8")
    assert manage_main(["questions", "--gold-dir", str(gold)]) == 1
    assert "question_id 'q1' is already in" in capsys.readouterr().err


def test_the_qa_entry_records_what_produced_the_answers(mini_dataset, tmp_path, monkeypatch, capsys) -> None:
    from conftest import _knowledge_base
    from sample_corpus import sample_documents
    from test_agent_pipeline import (
        BODY_SPAN,
        DOCS,
        MATCHING,
        draft_spec,
        never_clients,
        roles_of,
        specialist_script,
    )

    config = tmp_path / "config"
    config.mkdir()
    (config / "models.yaml").write_text(
        """
active_profile: stub
profiles:
  stub:
    kind: hosted
    chat:
      base_url: "http://user:password@127.0.0.1:9/v1?api_key=hidden-query"
      api_key_env: TEST_KEY_FOR_CLI
      model: stub-model
    embed:
      base_url: "http://127.0.0.1:9/v1"
      model: stub-embed
""",
        encoding="utf-8",
    )
    save_registry(
        [
            RegistryEntry(
                doc_id=DOCS,
                source_file="d.PDF",
                issuer_full="苏州东微半导体股份有限公司",
                issuer_short="东微半导体",
                doc_type="招股意向书",
            )
        ],
        config / "registry.yaml",
    )
    _knowledge_base(tmp_path / "kb.sqlite", [sample_documents()]).close()
    monkeypatch.setenv("PROSPECTUS_QA_CONFIG_DIR", str(config))
    monkeypatch.setenv("PROSPECTUS_QA_DATASET__DIR", str(tmp_path / "ds"))  # no database: doc routing
    monkeypatch.setenv("PROSPECTUS_QA_INGEST__KB_PATH", str(tmp_path / "kb.sqlite"))
    monkeypatch.setenv("TEST_KEY_FOR_CLI", "sk-live-secret-value")
    monkeypatch.setattr(cli, "load_env_file", lambda *args, **kwargs: None)  # the developer's .env stays out
    monkeypatch.setattr(cli, "ensure_from_settings", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "ModelClients", lambda profile, decode: never_clients())
    built: dict = {}

    def stub_roles(clients, routing="auto", variants=None):
        built.update(routing=routing, variants=variants)
        return roles_of(
            specialist_script(MATCHING[:2], True, [BODY_SPAN]),
            [draft_spec()],
            [{"supported": True, "reason": "引用支持"}],
        )

    monkeypatch.setattr(cli, "build_roles", stub_roles)
    real_batch = cli.answer_batch

    def probing_batch(*args, **kwargs):
        built["stale_present"] = stale.exists()  # looked at when answering starts
        return real_batch(*args, **kwargs)

    monkeypatch.setattr(cli, "answer_batch", probing_batch)
    questions = tmp_path / "questions.jsonl"
    questions.write_text(
        '{"question_id": "q1", "question": "苏州东微半导体本次公开发行股数是多少？"}\n', encoding="utf-8"
    )
    output = tmp_path / "out" / "answers.jsonl"
    # a stale record of an earlier run must not survive to describe the new answers
    stale = run_metadata_path(output)
    stale.parent.mkdir(parents=True)
    stale.write_text('{"profile": "stale"}', encoding="utf-8")

    code = cli.main([
        "--input", str(questions), "--output", str(output),
        "--variant", "verifier=off", "--traces", str(tmp_path / "traces"),
    ])

    assert code == 0
    # the flag reached the roles, the stale record was gone before any answer, and
    # the answers are what the pipeline wrote
    assert built == {"routing": "auto", "variants": {"verifier": False}, "stale_present": False}
    answers = read_answers(output)
    assert [answer.answer_type for answer in answers] == ["number"]
    assert (tmp_path / "traces" / "q1.json").exists()

    record = load_run_metadata(run_metadata_path(output))
    assert (output.parent / "answers.run.json").is_file()
    assert record.profile == "stub" and record.profile_kind == "hosted"
    assert record.chat.base_url == "http://127.0.0.1:9/v1"  # userinfo and query removed
    assert record.chat.model == "stub-model" and record.chat.api_key_env == "TEST_KEY_FOR_CLI"
    assert record.routing == "auto"
    assert record.variants == {"verifier": False, "single_agent": False, "retrieval": "lexical"}
    assert record.question_count == 1
    assert record.questions_sha256 == file_digest(questions)
    assert record.answer_types == {"number": 1} and record.routes == {"doc": 1}
    assert record.knowledge_base.docs == 1
    assert record.traces_dir == str(tmp_path / "traces")
    assert set(record.config_sha256) == {"models.yaml", "registry.yaml"}
    if shutil.which("git") is not None:
        assert record.code.source == "git" and len(record.code.commit) == 40

    text = run_metadata_path(output).read_text(encoding="utf-8")
    assert "sk-live-secret-value" not in text
    assert "password" not in text and "hidden-query" not in text
    assert "run metadata:" in capsys.readouterr().out


def test_questions_export_can_be_narrowed_by_ids(tmp_path, capsys) -> None:
    gold = tmp_path / "gold"
    gold.mkdir()
    (gold / "official.jsonl").write_text(_gold_line("q1") + _gold_line("q2"), encoding="utf-8")
    (gold / "supplementary.jsonl").write_text(_gold_line("s31"), encoding="utf-8")

    out = tmp_path / "smoke.jsonl"
    assert manage_main(["questions", "--gold-dir", str(gold), "--ids", "s31,q2", "-o", str(out)]) == 0
    assert read_questions(out) == [("q2", "题 q2"), ("s31", "题 s31")]  # gold file order kept
    assert manage_main(["questions", "--gold-dir", str(gold), "--ids", "q9"]) == 1
    assert "no gold question with id: q9" in capsys.readouterr().err
