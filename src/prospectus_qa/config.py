"""Application settings.

Defaults live in ``config/settings.yaml``; environment variables override them
with the prefix ``PROSPECTUS_QA_`` and ``__`` for nesting, so
``PROSPECTUS_QA_DATASET__DIR`` overrides ``dataset.dir``. CLI flags override both.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

CONFIG_DIR_ENV = "PROSPECTUS_QA_CONFIG_DIR"
DEFAULT_CONFIG_DIR = Path("config")
DEFAULT_DATASET_BASE_URL = (
    "https://www.modelscope.cn/datasets/BJQW14B/bs_challenge_financial_14b_dataset/resolve/master"
)


class DatasetSettings(BaseModel):
    """Where the dataset lives locally and where missing files are fetched from."""

    dir: Path = Path("bs_challenge_financial_14b_dataset")
    base_url: str = DEFAULT_DATASET_BASE_URL


class IngestSettings(BaseModel):
    """How ingestion reaches the layout parser and where its outputs land.

    ``mineru_kit`` is the ``mineru-kit`` command of the pinned MinerU environment
    in ``tools/mineru`` (``make mineru``); a path is taken relative to the
    working directory, a bare name is looked up on ``PATH``. The knowledge base,
    the parse cache and the audit report live under the gitignored ``artifacts/``.
    """

    mineru_kit: str = "tools/mineru/.venv/bin/mineru-kit"
    kb_path: Path = Path("artifacts/kb/kb.sqlite")
    work_dir: Path = Path("artifacts/parse")
    report_path: Path = Path("artifacts/ingest-report.json")

    mineru_timeout_s: float = 3600.0
    """How long one MinerU run gets for a document before it is retried in chunks."""

    chunk_pages: int = 120
    """Pages per MinerU run when a document is parsed in chunks.

    Chunking is what makes a slow document resumable: each range's output is cached
    on its own, so a rerun only re-parses the ranges that are missing. ``ingest
    run --chunk-pages N`` parses in chunks from the start instead of only after a
    whole-document parse runs out of time."""

    chunk_on_timeout: bool = True
    """Fall back to chunked parsing when a whole-document parse times out."""


class LinkingSettings(BaseModel):
    """Where the derived entity-linking ground tables land (gitignored artifacts).

    The reviewed issuer links themselves live in the tracked
    ``config/entity_links.yaml``; only the derived name index is an artifact.
    """

    ground_tables_dir: Path = Path("artifacts/links")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PROSPECTUS_QA_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    dataset: DatasetSettings = DatasetSettings()
    ingest: IngestSettings = IngestSettings()
    linking: LinkingSettings = LinkingSettings()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Priority: init kwargs, then environment, then config/settings.yaml.
        yaml_file = settings_cls.model_config.get("yaml_file")
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        if yaml_file:
            sources.append(YamlConfigSettingsSource(settings_cls, yaml_file=yaml_file))
        return tuple(sources)


def resolve_config_dir(config_dir: Path | None = None) -> Path:
    """``config_dir`` itself, else ``$PROSPECTUS_QA_CONFIG_DIR``, else ``config``."""
    return Path(config_dir or os.environ.get(CONFIG_DIR_ENV, DEFAULT_CONFIG_DIR))


def load_env_file(path: Path | None = None) -> None:
    """Load ``.env`` (credentials) into the environment; variables already set win."""
    load_dotenv(Path(path or ".env"), override=False)


def load_settings(config_dir: Path | None = None) -> Settings:
    """Load settings, reading ``settings.yaml`` from ``config_dir``.

    A missing file is not an error: the field defaults are used.
    """
    yaml_file = resolve_config_dir(config_dir) / "settings.yaml"

    class _Settings(Settings):  # binds the YAML file for this load only
        model_config = SettingsConfigDict(**{**Settings.model_config, "yaml_file": yaml_file})

    return _Settings()
