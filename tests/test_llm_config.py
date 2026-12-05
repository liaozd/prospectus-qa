import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from prospectus_qa.llm.config import (
    CHAT_BASE_URL_ENV,
    EMBED_BASE_URL_ENV,
    Endpoint,
    MissingCredentialError,
    ModelConfigError,
    ModelsConfig,
)

REPO = Path(__file__).resolve().parents[1]

BASE = """\
active_profile: main
profiles:
  main:
    kind: hosted
    chat:
      base_url: https://chat.example/v1/
      api_key_env: KEY_A
      model: big-model
      extra_body: {enable_thinking: false}
    embed:
      base_url: http://127.0.0.1:8001/v1
      model: embed-model
  cpu:
    kind: local
    chat: {base_url: http://127.0.0.1:8000/v1, model: small-model}
    embed: {base_url: http://127.0.0.1:8001/v1, model: embed-model}
roles:
  router: {chat_model: tiny-model}
"""


def write(tmp_path, text=BASE):
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_profiles_roles_and_decoding(tmp_path):
    config = ModelsConfig.load(write(tmp_path))
    main = config.profile()
    assert main.kind == "hosted"
    assert main.chat.base_url == "https://chat.example/v1"  # trailing slash removed
    assert main.chat.extra_body == {"enable_thinking": False}
    assert config.profile("cpu").chat.api_key_env is None
    assert config.decode.temperature == 0.0
    assert config.decode.seed == 42


def test_role_override_selects_the_model(tmp_path):
    config = ModelsConfig.load(write(tmp_path))
    assert config.chat_model() == "big-model"
    assert config.chat_model("answerer") == "big-model"  # no override for this role
    assert config.chat_model("router") == "tiny-model"
    assert config.chat_model("router", profile="cpu") == "tiny-model"
    assert config.chat_model(profile="cpu") == "small-model"


def test_active_profile_must_exist(tmp_path):
    with pytest.raises(ModelConfigError, match="unknown model profile 'nope'"):
        ModelsConfig.load(write(tmp_path, BASE.replace("active_profile: main", "active_profile: nope")))


def test_unknown_profile_is_rejected(tmp_path):
    config = ModelsConfig.load(write(tmp_path))
    with pytest.raises(ModelConfigError, match="known profiles: cpu, main"):
        config.profile("other")


def test_profile_selection_environment_then_default(tmp_path, monkeypatch):
    config = ModelsConfig.load(write(tmp_path))
    assert config.profile().chat.model == "big-model"  # active_profile from the file
    monkeypatch.setenv("PROSPECTUS_QA_LLM_PROFILE", "cpu")
    assert config.profile().chat.model == "small-model"  # environment wins
    assert config.profile("main").chat.model == "big-model"  # an explicit name wins over both
    monkeypatch.setenv("PROSPECTUS_QA_LLM_PROFILE", "nope")
    with pytest.raises(ModelConfigError, match="unknown model profile 'nope'"):
        config.profile()


def test_missing_credential_is_reported_by_variable_name(tmp_path, monkeypatch):
    config = ModelsConfig.load(write(tmp_path))
    monkeypatch.delenv("KEY_A", raising=False)
    with pytest.raises(MissingCredentialError, match="environment variable KEY_A is not set"):
        config.profile().chat.api_key()
    monkeypatch.setenv("KEY_A", "secret-value")
    assert config.profile().chat.api_key() == "secret-value"
    assert config.profile("cpu").chat.api_key() is None  # needs no credential


def test_base_url_must_be_http():
    with pytest.raises(ValidationError):
        Endpoint(base_url="chat.example/v1", model="m")


def test_the_environment_replaces_base_urls_without_touching_the_yaml(tmp_path, monkeypatch):
    config = ModelsConfig.load(write(tmp_path))
    monkeypatch.setenv(CHAT_BASE_URL_ENV, "https://pay-as-you-go.example/v1/")
    monkeypatch.setenv(EMBED_BASE_URL_ENV, "http://127.0.0.1:9009/v1")

    overridden = ModelsConfig.load(write(tmp_path))

    assert overridden.profile().chat.base_url == "https://pay-as-you-go.example/v1"
    assert overridden.profile("cpu").chat.base_url == "https://pay-as-you-go.example/v1"
    assert overridden.profile().embed.base_url == "http://127.0.0.1:9009/v1"
    assert config.profile().chat.base_url == "https://chat.example/v1"  # the loaded object is untouched
    assert overridden.profile().chat.model == "big-model"  # only the URL moves


def test_an_unusable_base_url_from_the_environment_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv(CHAT_BASE_URL_ENV, "not-a-url")

    with pytest.raises(ModelConfigError, match="PROSPECTUS_QA_LLM_CHAT_BASE_URL"):
        ModelsConfig.load(write(tmp_path))


def test_unreadable_or_invalid_files_are_model_config_errors(tmp_path):
    with pytest.raises(ModelConfigError, match="cannot read"):
        ModelsConfig.load(tmp_path / "missing.yaml")
    broken = write(tmp_path, "active_profile: [unterminated")
    with pytest.raises(ModelConfigError, match="invalid YAML"):
        ModelsConfig.load(broken)
    wrong_shape = write(tmp_path, "active_profile: main\nprofiles: []\n")
    with pytest.raises(ModelConfigError, match="invalid model configuration"):
        ModelsConfig.load(wrong_shape)


def test_committed_config_is_usable_and_holds_no_secret():
    path = REPO / "config" / "models.yaml"
    config = ModelsConfig.load(path)
    assert config.active_profile in config.profiles
    assert config.decode.temperature == 0.0
    for profile in config.profiles.values():
        for endpoint in (profile.chat, profile.embed):
            assert endpoint.model
        if profile.kind == "hosted":
            assert profile.chat.api_key_env  # a hosted chat endpoint names its key variable
        if profile.kind == "local":
            assert profile.chat.api_key_env is None  # local endpoints need no credential
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"sk-[0-9A-Za-z]{16,}", text)
