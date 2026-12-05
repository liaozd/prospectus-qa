"""Model access: profiles, the OpenAI-compatible client and per-question usage."""

from prospectus_qa.llm.client import (
    Embedded,
    EmbeddingClient,
    ModelClients,
    TokenUsage,
    UsageMeter,
)
from prospectus_qa.llm.config import (
    MODELS_FILENAME,
    DecodeSettings,
    Endpoint,
    MissingCredentialError,
    ModelConfigError,
    ModelsConfig,
    Profile,
    RoleOverride,
)

__all__ = [
    "MODELS_FILENAME",
    "DecodeSettings",
    "Embedded",
    "EmbeddingClient",
    "Endpoint",
    "MissingCredentialError",
    "ModelClients",
    "ModelConfigError",
    "ModelsConfig",
    "Profile",
    "RoleOverride",
    "TokenUsage",
    "UsageMeter",
]
