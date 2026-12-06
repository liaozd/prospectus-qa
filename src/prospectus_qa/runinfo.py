"""Run metadata: the record of what produced an answers file.

The assignment's numbers have to be reproducible with one command, so every
``run.py`` run writes the four things a reproduction has to match next to its
answers — the model profile, the models, the configuration and the code
version — as ``answers.run.json``, and the evaluation report carries that
record. Answers can be scored without it, but then the report cannot say what
it measured.

Credentials never enter the record. An endpoint contributes its service URL
with any userinfo, query and fragment removed, its model name, and the *name*
of the environment variable that holds the key. What an endpoint sends in
``extra_body`` is not repeated here: the digest of ``models.yaml`` pins it.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from .llm.config import Endpoint, ModelsConfig

CODE_VERSION_ENV = "PROSPECTUS_QA_CODE_VERSION"
"""Names the code version where the code is not a git working tree (a built image)."""

RUN_METADATA_SUFFIX = ".run.json"
"""``answers.jsonl`` is described by ``answers.run.json``."""

CONFIG_DIGEST_FILES = ("settings.yaml", "models.yaml", "registry.yaml", "entity_links.yaml")
"""Tracked configuration whose content decides what a run does; digested, not copied."""

DEPENDENCY_LOCK = "uv.lock"
"""Pins every library version the run executed."""

PACKAGE_DIR = Path(__file__).resolve().parent
"""Where the package sits: inside the git working tree that holds the code, or installed."""


class RunMetadataError(ValueError):
    """A run metadata file cannot be read as one."""


class EndpointInfo(BaseModel):
    """One endpoint as a report may state it: where, which model, which variable holds the key.

    An address that came from the operator's environment is theirs, not the
    configuration's: it is reported as a digest with its source, so two runs
    can still be told apart by endpoint without the address leaving ``.env``.
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str | None
    model: str
    api_key_env: str | None = None
    base_url_source: Literal["config", "environment"] = "config"
    base_url_sha256: str | None = None
    """Set when the address is not reported (``base_url_source == "environment"``)."""

    @classmethod
    def of(cls, endpoint: Endpoint) -> EndpointInfo:
        url = public_url(endpoint.base_url)
        if endpoint.from_environment:
            digest = hashlib.sha256(url.encode()).hexdigest()
            return cls(base_url=None, model=endpoint.model, api_key_env=endpoint.api_key_env,
                       base_url_source="environment", base_url_sha256=digest)
        return cls(base_url=url, model=endpoint.model, api_key_env=endpoint.api_key_env)


class KnowledgeBaseInfo(BaseModel):
    """The knowledge base a run read from: its path and its size."""

    model_config = ConfigDict(extra="forbid")

    path: str
    docs: int
    pages: int

    @classmethod
    def of(cls, path: Path, counts: dict[str, int]) -> KnowledgeBaseInfo:
        return cls(path=str(path), docs=counts.get("docs", 0), pages=counts.get("pages", 0))


class CodeVersion(BaseModel):
    """The version of the code that ran.

    ``git`` is authoritative when the package sits in a working tree:
    ``dirty`` then says whether uncommitted changes were present. Outside one
    (an image built from a tarball) ``$PROSPECTUS_QA_CODE_VERSION`` is taken
    at its word, and without either the version is honestly unknown.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["git", "env", "unknown"] = "unknown"
    commit: str | None = None
    dirty: bool | None = None
    branch: str | None = None
    python: str
    platform: str


class RunMetadata(BaseModel):
    """What ``run.py`` records next to the answers it wrote."""

    model_config = ConfigDict(extra="forbid")

    started_at: str
    finished_at: str
    profile: str
    profile_kind: str
    chat: EndpointInfo
    embed: EndpointInfo
    role_models: dict[str, str] = Field(default_factory=dict)
    """Roles that override the profile's chat model, role → model."""
    decode: dict[str, float | int]
    routing: str
    variants: dict[str, bool | str]
    """Every switch with its effective value, defaults included."""
    questions_path: str
    questions_sha256: str | None
    question_count: int
    output_path: str
    traces_dir: str
    knowledge_base: KnowledgeBaseInfo
    config_dir: str
    config_sha256: dict[str, str]
    dependencies_sha256: str | None
    answer_types: dict[str, int]
    routes: dict[str, int]
    code: CodeVersion


class GoldFileInfo(BaseModel):
    """One gold file as it was scored: which file, which content, how much of it reviewed."""

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str | None
    items: int
    reviewed: int


class EvaluationRecord(BaseModel):
    """How a report was computed: when, with which code, against which gold."""

    model_config = ConfigDict(extra="forbid")

    evaluated_at: str
    code: CodeVersion
    gold: list[GoldFileInfo]
    knowledge_base: KnowledgeBaseInfo | None = None
    prices_path: str | None = None
    prices_sha256: str | None = None
    dataset_db_path: str | None = None
    """The dataset database the SQL provenance was replayed against; None when
    no database question was scored."""
    priced_model: str | None = None
    """The model named for pricing. None means each answers file was billed at the
    chat model its own run metadata names — and not priced when it names none."""


def utc_now() -> str:
    """The current time as an ISO 8601 UTC stamp."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def public_url(url: str) -> str:
    """The URL without what never belongs in a report: userinfo, query and fragment."""
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def file_digest(path: Path) -> str | None:
    """The sha256 of a file's bytes, or None when there is no such file."""
    path = Path(path)
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_version() -> CodeVersion:
    """The version of the code that is running (see ``CodeVersion``)."""
    machine = {"python": platform.python_version(), "platform": platform.platform()}
    top = _git(PACKAGE_DIR, "rev-parse", "--show-toplevel")
    if top is not None:
        commit = _git(top, "rev-parse", "HEAD")
        if commit is not None:
            status = _git(top, "status", "--porcelain")
            return CodeVersion(
                source="git",
                commit=commit,
                dirty=bool(status),
                branch=_git(top, "rev-parse", "--abbrev-ref", "HEAD") or None,
                **machine,
            )
    from_env = os.environ.get(CODE_VERSION_ENV)
    if from_env:
        return CodeVersion(source="env", commit=from_env, **machine)
    return CodeVersion(source="unknown", **machine)


def _git(cwd: Path, *args: str) -> str | None:
    """One git command's trimmed stdout, or None when git cannot answer."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def dependency_lock_path() -> Path | None:
    """The nearest ``uv.lock`` above the package: the repo's for an editable install,
    the image's for an installed one; None when neither exists."""
    for directory in PACKAGE_DIR.parents:
        if (directory / DEPENDENCY_LOCK).is_file():
            return directory / DEPENDENCY_LOCK
    return None


def build_run_metadata(
    *,
    profile_name: str,
    models: ModelsConfig,
    routing: str,
    variants: dict[str, bool | str],
    questions_path: Path,
    question_count: int,
    output_path: Path,
    traces_dir: Path,
    config_dir: Path,
    knowledge_base: Path,
    kb_counts: dict[str, int],
    answer_types: dict[str, int],
    routes: dict[str, int],
    started_at: str,
) -> RunMetadata:
    """Assemble the record of a run from what the entry point already holds."""
    profile = models.profile(profile_name)
    config_dir = Path(config_dir)
    digests = {
        name: digest
        for name in CONFIG_DIGEST_FILES
        if (digest := file_digest(config_dir / name)) is not None
    }
    lock = dependency_lock_path()
    return RunMetadata(
        started_at=started_at,
        finished_at=utc_now(),
        profile=models.selected(profile_name),
        profile_kind=profile.kind,
        chat=EndpointInfo.of(profile.chat),
        embed=EndpointInfo.of(profile.embed),
        role_models={role: override.chat_model for role, override in models.roles.items()},
        decode=dict(models.decode.model_dump()),
        routing=routing,
        variants=dict(variants),
        questions_path=str(questions_path),
        questions_sha256=file_digest(questions_path),
        question_count=question_count,
        output_path=str(output_path),
        traces_dir=str(traces_dir),
        knowledge_base=KnowledgeBaseInfo.of(knowledge_base, kb_counts),
        config_dir=str(config_dir),
        config_sha256=digests,
        dependencies_sha256=file_digest(lock) if lock else None,
        answer_types=dict(answer_types),
        routes=dict(routes),
        code=code_version(),
    )


def run_metadata_path(answers_path: Path) -> Path:
    """The sidecar of an answers file: ``answers.jsonl`` → ``answers.run.json``."""
    answers_path = Path(answers_path)
    return answers_path.with_name(answers_path.stem + RUN_METADATA_SUFFIX)


def write_run_metadata(path: Path, metadata: RunMetadata) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_run_metadata(path: Path) -> RunMetadata:
    """Read and validate a sidecar; a broken one is an error naming the file."""
    path = Path(path)
    try:
        return RunMetadata.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise RunMetadataError(
            f"{path}: not valid run metadata ({str(exc).splitlines()[-1].strip()})"
        ) from exc


def evaluation_record(
    *,
    gold: list[GoldFileInfo],
    knowledge_base: KnowledgeBaseInfo | None,
    prices_path: Path | None,
    priced_model: str | None,
    dataset_db_path: Path | None = None,
) -> EvaluationRecord:
    """Assemble the record of one scoring pass."""
    prices_path = Path(prices_path) if prices_path else None
    return EvaluationRecord(
        evaluated_at=utc_now(),
        code=code_version(),
        gold=gold,
        knowledge_base=knowledge_base,
        prices_path=str(prices_path) if prices_path else None,
        prices_sha256=file_digest(prices_path) if prices_path else None,
        priced_model=priced_model,
        dataset_db_path=str(dataset_db_path) if dataset_db_path else None,
    )
