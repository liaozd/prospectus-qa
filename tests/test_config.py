import os
from pathlib import Path

from prospectus_qa.config import DEFAULT_DATASET_BASE_URL, load_env_file, load_settings

REPO = Path(__file__).resolve().parents[1]


def test_yaml_values_are_used(tmp_path):
    (tmp_path / "settings.yaml").write_text("dataset:\n  dir: from-yaml\n", encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.dataset.dir == Path("from-yaml")
    assert settings.dataset.base_url == DEFAULT_DATASET_BASE_URL  # untouched field keeps its default


def test_environment_overrides_yaml(tmp_path, monkeypatch):
    (tmp_path / "settings.yaml").write_text("dataset:\n  dir: from-yaml\n", encoding="utf-8")
    monkeypatch.setenv("PROSPECTUS_QA_DATASET__DIR", "from-env")
    monkeypatch.setenv("PROSPECTUS_QA_DATASET__BASE_URL", "https://mirror.example/dataset")
    settings = load_settings(tmp_path)
    assert settings.dataset.dir == Path("from-env")
    assert settings.dataset.base_url == "https://mirror.example/dataset"


def test_config_dir_can_come_from_environment(tmp_path, monkeypatch):
    (tmp_path / "settings.yaml").write_text("dataset:\n  dir: from-env-dir\n", encoding="utf-8")
    monkeypatch.setenv("PROSPECTUS_QA_CONFIG_DIR", str(tmp_path))
    assert load_settings().dataset.dir == Path("from-env-dir")


def test_missing_yaml_falls_back_to_defaults(tmp_path):
    settings = load_settings(tmp_path)
    assert settings.dataset.dir == Path("bs_challenge_financial_14b_dataset")
    assert settings.dataset.base_url == DEFAULT_DATASET_BASE_URL


def test_ingest_chunk_settings_default_and_override(tmp_path, monkeypatch):
    settings = load_settings(tmp_path)
    assert (settings.ingest.mineru_timeout_s, settings.ingest.chunk_pages, settings.ingest.chunk_on_timeout) == (
        3600.0,
        120,
        True,
    )

    monkeypatch.setenv("PROSPECTUS_QA_INGEST__CHUNK_PAGES", "80")
    monkeypatch.setenv("PROSPECTUS_QA_INGEST__MINERU_TIMEOUT_S", "900")
    monkeypatch.setenv("PROSPECTUS_QA_INGEST__CHUNK_ON_TIMEOUT", "false")
    overridden = load_settings(tmp_path)
    assert (
        overridden.ingest.chunk_pages,
        overridden.ingest.mineru_timeout_s,
        overridden.ingest.chunk_on_timeout,
    ) == (80, 900.0, False)


def test_committed_settings_agree_with_the_code_defaults():
    settings = load_settings(REPO / "config")
    assert settings.dataset.dir == Path("bs_challenge_financial_14b_dataset")
    assert settings.dataset.base_url == DEFAULT_DATASET_BASE_URL
    defaults = load_settings(REPO / "nonexistent").ingest
    assert settings.ingest.mineru_timeout_s == defaults.mineru_timeout_s
    assert settings.ingest.chunk_pages == defaults.chunk_pages
    assert settings.ingest.chunk_on_timeout == defaults.chunk_on_timeout


def test_load_env_file_does_not_override_the_environment(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PQA_TEST_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("PQA_TEST_KEY", "from-shell")
    load_env_file(env)
    assert os.environ["PQA_TEST_KEY"] == "from-shell"  # an exported variable wins

    monkeypatch.delenv("PQA_TEST_KEY")
    load_env_file(env)
    assert os.environ["PQA_TEST_KEY"] == "from-file"

    monkeypatch.delenv("PQA_TEST_KEY")
    load_env_file(tmp_path / "absent.env")  # a missing file is not an error
    assert "PQA_TEST_KEY" not in os.environ
