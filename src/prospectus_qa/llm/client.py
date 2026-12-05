"""OpenAI-compatible model access built from a profile.

Chat goes through pydantic-ai's OpenAI model, embeddings through the OpenAI SDK
directly. Both use the profile's endpoint, the deterministic decoding settings
and a bounded number of retries, and both feed one per-question usage meter.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from openai import AsyncOpenAI, OpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage

from prospectus_qa.llm.config import DecodeSettings, Endpoint, Profile

DEFAULT_MAX_RETRIES = 2
DEFAULT_TIMEOUT_SECONDS = 60.0
# Local endpoints that need no credential still require a non-empty key value.
NO_KEY = "not-needed"


@dataclass(frozen=True)
class Embedded:
    vectors: list[list[float]]
    input_tokens: int


class EmbeddingClient:
    """Embeddings from one OpenAI-compatible endpoint."""

    def __init__(self, endpoint: Endpoint, *, max_retries: int, timeout: float) -> None:
        self.model = endpoint.model
        self._client = OpenAI(
            base_url=endpoint.base_url,
            api_key=endpoint.api_key() or NO_KEY,
            max_retries=max_retries,
            timeout=timeout,
        )

    def embed(self, texts: Sequence[str]) -> Embedded:
        if not texts:
            return Embedded([], 0)
        response = self._client.embeddings.create(model=self.model, input=list(texts))
        vectors = [item.embedding for item in sorted(response.data, key=lambda item: item.index)]
        return Embedded(vectors, response.usage.prompt_tokens if response.usage else 0)


@dataclass(frozen=True)
class TokenUsage:
    """The ``tokens`` object of the output schema."""

    input_tokens: int
    output_tokens: int

    def as_json(self) -> dict[str, int]:
        return {"input": self.input_tokens, "output": self.output_tokens}


@dataclass
class UsageMeter:
    """Token meter for one question, shared by every model call of that question.

    ``run`` is handed to each pydantic-ai run, which accumulates chat usage into
    it; embedding tokens are added explicitly.
    """

    run: RunUsage = field(default_factory=RunUsage)
    embedding_tokens: int = 0

    def add_embedding(self, input_tokens: int) -> None:
        self.embedding_tokens += input_tokens

    @property
    def totals(self) -> TokenUsage:
        return TokenUsage(self.run.input_tokens + self.embedding_tokens, self.run.output_tokens)

    @property
    def requests(self) -> int:
        return self.run.requests

    @property
    def tool_calls(self) -> int:
        return self.run.tool_calls


class ModelClients:
    """Chat and embedding clients for one profile."""

    def __init__(
        self,
        profile: Profile,
        decode: DecodeSettings,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.profile = profile
        self.settings = _model_settings(profile, decode)
        # One client shared by every chat model of the profile, so switching the
        # model for a role reuses the connection pool.
        self._provider = OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url=profile.chat.base_url,
                api_key=profile.chat.api_key() or NO_KEY,
                max_retries=max_retries,
                timeout=timeout,
            )
        )
        self.chat = self.chat_model(profile.chat.model)
        self.embeddings = EmbeddingClient(profile.embed, max_retries=max_retries, timeout=timeout)

    def chat_model(self, model_name: str) -> OpenAIChatModel:
        """A chat model on this profile's endpoint; other names serve role overrides."""
        return OpenAIChatModel(model_name, provider=self._provider)


def _model_settings(profile: Profile, decode: DecodeSettings) -> ModelSettings:
    settings: dict[str, Any] = {"temperature": decode.temperature, "seed": decode.seed}
    if profile.chat.extra_body:
        settings["extra_body"] = profile.chat.extra_body
    return ModelSettings(**settings)
