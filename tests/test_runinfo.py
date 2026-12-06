"""Run metadata: code version, digests, the sidecar beside the answers (P0 task 7.6)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from prospectus_qa import runinfo
from prospectus_qa.llm.config import ModelsConfig
from prospectus_qa.runinfo import (
    CODE_VERSION_ENV,
    GoldFileInfo,
    KnowledgeBaseInfo,
    RunMetadata,
    RunMetadataError,
    build_run_metadata,
    code_version,
    evaluation_record,
    file_digest,
    load_run_metadata,
    public_url,
    run_metadata_path,
    write_run_metadata,
)

MODELS_YAML = """
active_profile: stub
profiles:
  stub:
    kind: hosted
    chat:
      base_url: http://127.0.0.1:9/v1
      api_key_env: TEST_KEY_FOR_RUNINFO
      model: stub-model
      extra_body:
        api_key: never-recorded-in-extra-body
    embed:
      base_url: http://127.0.0.1:9/v1
      model: stub-embed
roles:
  router:
    chat_model: router-model
"""


def metadata(**overrides) -> RunMetadata:
    fields = {
        "started_at": "2026-12-05T10:00:00+00:00",
        "finished_at": "2026-12-05T10:00:30+00:00",
        "profile": "stub",
        "profile_kind": "hosted",
        "chat": {"base_url": "http://127.0.0.1:9/v1", "model": "stub-model", "api_key_env": "TEST_KEY_FOR_RUNINFO"},
        "embed": {"base_url": "http://127.0.0.1:9/v1", "model": "stub-embed"},
        "decode": {"temperature": 0.0, "seed": 42},
        "routing": "auto",
        "variants": {"verifier": True, "single_agent": False, "retrieval": "lexical"},
        "questions_path": "questions.jsonl",
        "questions_sha256": None,
        "question_count": 1,
        "output_path": "answers.jsonl",
        "traces_dir": "artifacts/traces",
        "knowledge_base": {"path": "kb.sqlite", "docs": 1, "pages": 2},
        "config_dir": "config",
        "config_sha256": {"models.yaml": "0" * 64},
        "dependencies_sha256": None,
        "answer_types": {"number": 1},
        "routes": {"doc": 1},
        "code": {"source": "unknown", "python": "3.12.13", "platform": "test"},
    }
    fields.update(overrides)
    return RunMetadata(**fields)


class TestCodeVersion:
    def test_git_reports_the_commit_and_the_dirty_state(self, tmp_path, monkeypatch):
        if shutil.which("git") is None:
            pytest.skip("git is not installed")
        repo = tmp_path / "repo"
        package = repo / "src" / "pkg"
        package.mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init")
        monkeypatch.setattr(runinfo, "PACKAGE_DIR", package)
        monkeypatch.delenv(CODE_VERSION_ENV, raising=False)

        version = code_version()
        assert version.source == "git"
        assert version.commit == git(repo, "rev-parse", "HEAD")
        assert version.dirty is False
        assert version.branch

        (repo / "scratch.txt").write_text("untracked work counts as a dirty tree")
        assert code_version().dirty is True

    def test_outside_a_working_tree_the_version_is_unknown(self, tmp_path, monkeypatch):
        monkeypatch.setattr(runinfo, "PACKAGE_DIR", tmp_path / "site-packages" / "prospectus_qa")
        monkeypatch.delenv(CODE_VERSION_ENV, raising=False)

        version = code_version()
        assert version.source == "unknown"
        assert version.commit is None and version.dirty is None
        assert version.python  # the interpreter is still worth recording

    def test_a_built_image_names_its_version_by_variable(self, tmp_path, monkeypatch):
        monkeypatch.setattr(runinfo, "PACKAGE_DIR", tmp_path / "site-packages" / "prospectus_qa")
        monkeypatch.setenv(CODE_VERSION_ENV, "v1.2.3")

        version = code_version()
        assert version.source == "env"
        assert version.commit == "v1.2.3"
        assert version.dirty is None


class TestPublicUrl:
    def test_userinfo_query_and_fragment_are_dropped(self) -> None:
        url = "https://user:password@example.com/v1?api_key=hidden#frag"
        assert public_url(url) == "https://example.com/v1"

    def test_a_plain_endpoint_keeps_its_path(self) -> None:
        assert public_url("http://127.0.0.1:8000/v1") == "http://127.0.0.1:8000/v1"


class TestBuildRunMetadata:
    def test_the_record_names_the_profile_the_models_and_the_switches(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEST_KEY_FOR_RUNINFO", "sk-must-not-appear")
        (tmp_path / "models.yaml").write_text(MODELS_YAML, encoding="utf-8")
        (tmp_path / "registry.yaml").write_text("entries: []\n", encoding="utf-8")
        questions = tmp_path / "questions.jsonl"
        questions.write_text('{"question_id": "q1", "question": "多少？"}\n', encoding="utf-8")

        record = build_run_metadata(
            profile_name="stub",
            models=ModelsConfig.load(tmp_path / "models.yaml"),
            routing="doc_only",
            variants={"verifier": False, "single_agent": False, "retrieval": "lexical"},
            questions_path=questions,
            question_count=1,
            output_path=Path("answers.jsonl"),
            traces_dir=Path("artifacts/traces"),
            config_dir=tmp_path,
            knowledge_base=Path("kb.sqlite"),
            kb_counts={"docs": 6, "pages": 2319},
            answer_types={"number": 1},
            routes={"doc": 1},
            started_at="2026-12-05T10:00:00+00:00",
        )

        assert record.profile == "stub" and record.profile_kind == "hosted"
        assert record.chat.model == "stub-model"
        assert record.chat.api_key_env == "TEST_KEY_FOR_RUNINFO"  # the variable's name, never its value
        assert record.embed.model == "stub-embed"
        assert record.role_models == {"router": "router-model"}
        assert record.decode == {"temperature": 0.0, "seed": 42}
        assert record.routing == "doc_only"
        assert record.variants["verifier"] is False
        assert record.question_count == 1
        assert record.questions_sha256 == file_digest(questions)
        assert record.knowledge_base == KnowledgeBaseInfo(path="kb.sqlite", docs=6, pages=2319)
        # only the files that exist are digested, and none is invented
        assert set(record.config_sha256) == {"models.yaml", "registry.yaml"}
        assert record.config_sha256["models.yaml"] == file_digest(tmp_path / "models.yaml")
        assert record.answer_types == {"number": 1} and record.routes == {"doc": 1}

    def test_nothing_secret_reaches_the_serialized_record(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEST_KEY_FOR_RUNINFO", "sk-must-not-appear")
        (tmp_path / "models.yaml").write_text(MODELS_YAML, encoding="utf-8")
        record = build_run_metadata(
            profile_name="stub",
            models=ModelsConfig.load(tmp_path / "models.yaml"),
            routing="auto",
            variants={},
            questions_path=tmp_path / "absent.jsonl",
            question_count=0,
            output_path=Path("answers.jsonl"),
            traces_dir=Path("artifacts/traces"),
            config_dir=tmp_path,
            knowledge_base=Path("kb.sqlite"),
            kb_counts={},
            answer_types={},
            routes={},
            started_at="2026-12-05T10:00:00+00:00",
        )
        text = json.dumps(record.model_dump(mode="json"), ensure_ascii=False)
        assert "sk-must-not-appear" not in text
        assert "never-recorded-in-extra-body" not in text  # extra_body stays behind the models.yaml digest


class TestSidecar:
    def test_the_sidecar_is_named_after_the_answers_file(self) -> None:
        assert run_metadata_path(Path("out/answers.jsonl")) == Path("out/answers.run.json")
        assert run_metadata_path(Path("out/answers")) == Path("out/answers.run.json")

    def test_a_round_trip_through_the_file_keeps_every_field(self, tmp_path) -> None:
        path = tmp_path / "answers.run.json"
        write_run_metadata(path, metadata())
        assert load_run_metadata(path) == metadata()

    def test_an_unknowable_field_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            RunMetadata(**{**metadata().model_dump(), "surprise": 1})

    def test_a_broken_sidecar_is_an_error_naming_the_file(self, tmp_path) -> None:
        path = tmp_path / "answers.run.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(RunMetadataError, match="answers.run.json"):
            load_run_metadata(path)
        path.write_text('{"profile": "stub"}', encoding="utf-8")
        with pytest.raises(RunMetadataError, match="not valid run metadata"):
            load_run_metadata(path)


def test_evaluation_record_digests_the_gold_and_names_the_priced_model(tmp_path) -> None:
    gold = tmp_path / "official.jsonl"
    gold.write_text("{}\n", encoding="utf-8")
    prices = tmp_path / "prices.yaml"
    prices.write_text("prices: {}\n", encoding="utf-8")

    record = evaluation_record(
        gold=[GoldFileInfo(path=str(gold), sha256=file_digest(gold), items=8, reviewed=8)],
        knowledge_base=KnowledgeBaseInfo(path="kb.sqlite", docs=6, pages=2319),
        prices_path=prices,
        priced_model="stub-model",
    )

    assert record.gold[0].items == 8 and record.gold[0].reviewed == 8
    assert record.gold[0].sha256 == file_digest(gold)
    assert record.prices_sha256 == file_digest(prices)
    assert record.priced_model == "stub-model"
    assert record.code.python


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_an_endpoint_from_the_environment_is_reported_by_digest_only(tmp_path, monkeypatch) -> None:
    from prospectus_qa.llm.config import CHAT_BASE_URL_ENV

    private = "https://private-endpoint.example/compatible-mode/v1"
    monkeypatch.setenv(CHAT_BASE_URL_ENV, private)
    (tmp_path / "models.yaml").write_text(MODELS_YAML, encoding="utf-8")

    record = build_run_metadata(
        profile_name="stub",
        models=ModelsConfig.load(tmp_path / "models.yaml"),
        routing="auto",
        variants={},
        questions_path=tmp_path / "absent.jsonl",
        question_count=0,
        output_path=Path("answers.jsonl"),
        traces_dir=Path("artifacts/traces"),
        config_dir=tmp_path,
        knowledge_base=Path("kb.sqlite"),
        kb_counts={},
        answer_types={},
        routes={},
        started_at="2026-12-05T10:00:00+00:00",
    )

    # the chat address came from the operator's environment: a digest, never the address
    assert record.chat.base_url is None and record.chat.base_url_source == "environment"
    assert record.chat.base_url_sha256 == hashlib.sha256(private.encode()).hexdigest()
    # the embed address stayed in the configuration and is reported as before
    assert record.embed.base_url == "http://127.0.0.1:9/v1" and record.embed.base_url_source == "config"
    assert private not in json.dumps(record.model_dump(mode="json"))
    # the run itself still talks to the environment's address
    assert ModelsConfig.load(tmp_path / "models.yaml").profile("stub").chat.base_url == private
