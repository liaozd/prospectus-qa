"""Credentials in .env must never leak into any other file of the repository."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
IGNORED_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "artifacts",
    "bs_challenge_financial_14b_dataset",
}
MIN_SECRET_LENGTH = 12


def repo_files():
    for path in REPO.rglob("*"):
        if path.is_file() and not set(path.relative_to(REPO).parts) & IGNORED_DIRS:
            yield path


def secrets_in_env_file() -> list[bytes]:
    values = []
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            value = line.split("=", 1)[1].strip().strip("\"'").encode()
            if len(value) >= MIN_SECRET_LENGTH:
                values.append(value)
    return values


@pytest.fixture
def secrets() -> list[bytes]:
    if not (REPO / ".env").exists():
        pytest.skip(".env is not present on this machine")
    return secrets_in_env_file()


def test_env_file_is_ignored_by_git():
    if not (REPO / ".env").exists():
        pytest.skip(".env is not present on this machine")
    assert "\n.env\n" in (REPO / ".gitignore").read_text(encoding="utf-8")


def test_no_secret_appears_outside_the_env_file(secrets):
    assert secrets, ".env holds no credential to check"
    offenders = [
        str(path.relative_to(REPO))
        for path in repo_files()
        if path.name != ".env" and any(secret in path.read_bytes() for secret in secrets)
    ]
    assert offenders == []


def test_tracked_configuration_names_credentials_instead_of_holding_them():
    for name in ("settings.yaml", "models.yaml", "dataset_manifest.yaml"):
        text = (REPO / "config" / name).read_text(encoding="utf-8")
        assert "api_key:" not in text and "sk-" not in text
