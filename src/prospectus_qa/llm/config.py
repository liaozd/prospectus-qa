"""Model access profiles.

Every backend speaks the OpenAI-compatible API, so one profile schema covers both
the hosted service used during development and the local server on the target
machine. Credentials are never stored in configuration: an endpoint only names
the environment variable that holds its key.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

MODELS_FILENAME = "models.yaml"
PROFILE_ENV = "PROSPECTUS_QA_LLM_PROFILE"
CHAT_BASE_URL_ENV = "PROSPECTUS_QA_LLM_CHAT_BASE_URL"
EMBED_BASE_URL_ENV = "PROSPECTUS_QA_LLM_EMBED_BASE_URL"
"""Environment replaces a base_url of every profile, without touching the tracked YAML."""


class ModelConfigError(Exception):
    """The model configuration cannot be used as written."""


class MissingCredentialError(ModelConfigError):
    """An endpoint needs a key that the environment does not provide."""


class Endpoint(BaseModel):
    """One OpenAI-compatible endpoint and the model it serves."""

    base_url: str
    model: str
    # Environment variable holding the API key; None when no credential is needed.
    api_key_env: str | None = None
    # Merged into every request body, for example {"enable_thinking": false}.
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # True when an environment variable replaced ``base_url`` (see
    # ``_apply_base_url_env``): that address is the operator's own and is
    # reported only by digest.
    from_environment: bool = False

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError(f"base_url must be an http(s) URL: {value!r}")
        return value.rstrip("/")

    def api_key(self) -> str | None:
        """The key for this endpoint, read from the environment; None if none is needed."""
        if self.api_key_env is None:
            return None
        value = os.environ.get(self.api_key_env)
        if not value:
            raise MissingCredentialError(
                f"environment variable {self.api_key_env} is not set; it must hold the API key "
                f"for {self.base_url} (put it in .env)"
            )
        return value


class Profile(BaseModel):
    """A chat model and an embedding model, each on its own endpoint."""

    kind: Literal["hosted", "local"]
    chat: Endpoint
    embed: Endpoint


class RoleOverride(BaseModel):
    """Model used by one role; roles without an override use the profile's model."""

    chat_model: str


class DecodeSettings(BaseModel):
    """Deterministic decoding: no sampling, a fixed seed where the backend accepts one."""

    temperature: float = 0.0
    seed: int = 42


class ModelsConfig(BaseModel):
    active_profile: str
    profiles: dict[str, Profile]
    roles: dict[str, RoleOverride] = Field(default_factory=dict)
    decode: DecodeSettings = DecodeSettings()

    @classmethod
    def load(cls, path: Path) -> ModelsConfig:
        try:
            with open(path, encoding="utf-8") as handle:
                data = yaml.safe_load(handle)
        except OSError as exc:
            raise ModelConfigError(f"cannot read model configuration {path}: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ModelConfigError(f"invalid YAML in model configuration {path}: {exc}") from exc
        try:
            config = cls.model_validate(data)
        except ValidationError as exc:
            raise ModelConfigError(f"invalid model configuration {path}: {exc}") from exc
        _apply_base_url_env(config)
        config.profile()  # the active profile must exist
        return config

    def selected(self, override: str | None = None) -> str:
        """Return the profile in effect.

        Priority: an explicit name, then ``$PROSPECTUS_QA_LLM_PROFILE``, then the
        configured ``active_profile``.
        """
        name = override or os.environ.get(PROFILE_ENV) or self.active_profile
        if name not in self.profiles:
            known = ", ".join(sorted(self.profiles)) or "none"
            raise ModelConfigError(f"unknown model profile {name!r}; known profiles: {known}")
        return name

    def profile(self, name: str | None = None) -> Profile:
        """Return the named profile, or the one in effect. Unknown names are an error."""
        return self.profiles[self.selected(name)]

    def chat_model(self, role: str | None = None, profile: str | None = None) -> str:
        """Return the chat model for ``role``: its override if it has one, else the profile's."""
        override = self.roles.get(role or "")
        return override.chat_model if override else self.profile(profile).chat.model


def _apply_base_url_env(config: ModelsConfig) -> None:
    """Replace base_urls from the environment, e.g. a paid endpoint instead of the YAML's."""
    for field, env in (("chat", CHAT_BASE_URL_ENV), ("embed", EMBED_BASE_URL_ENV)):
        value = os.environ.get(env)
        if not value:
            continue
        for profile in config.profiles.values():
            endpoint: Endpoint = getattr(profile, field)
            try:
                replaced = endpoint.model_validate(
                    {**endpoint.model_dump(), "base_url": value.rstrip("/"), "from_environment": True}
                )
            except ValidationError as exc:
                raise ModelConfigError(f"{env} is not a usable base_url: {exc}") from exc
            setattr(profile, field, replaced)
