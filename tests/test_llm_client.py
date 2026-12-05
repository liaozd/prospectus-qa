import pytest
from openai_stub import OpenAIStub
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError

from prospectus_qa.llm.client import ModelClients, UsageMeter
from prospectus_qa.llm.config import DecodeSettings, Endpoint, Profile


@pytest.fixture
def stub():
    server = OpenAIStub().start()
    try:
        yield server
    finally:
        server.stop()


def make_profile(stub: OpenAIStub) -> Profile:
    return Profile(
        kind="local",
        chat=Endpoint(base_url=stub.base_url, model="stub-chat", extra_body={"enable_thinking": False}),
        embed=Endpoint(base_url=stub.base_url, model="stub-embed"),
    )


def run(clients: ModelClients, model=None) -> UsageMeter:
    meter = UsageMeter()
    Agent(model or clients.chat).run_sync("hello", model_settings=clients.settings, usage=meter.run)
    return meter


def test_chat_is_non_streaming_with_deterministic_settings(stub):
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=0)
    agent = Agent(clients.chat)
    meter = UsageMeter()
    result = agent.run_sync("hello", model_settings=clients.settings, usage=meter.run)

    assert result.output == "pong"
    path, body = stub.requests[-1]
    assert path == "/v1/chat/completions"
    assert body.get("stream", False) is False  # no streaming: usage comes back in full
    assert body["temperature"] == 0.0
    assert body["seed"] == 42
    assert body["enable_thinking"] is False  # the profile's extra_body reaches the request
    assert body["model"] == "stub-chat"
    assert meter.totals.as_json() == {"input": 11, "output": 3}
    assert meter.requests == 1


def test_role_models_share_the_endpoint(stub):
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=0)
    run(clients, model=clients.chat_model("small-model"))
    assert stub.chat_requests()[-1]["model"] == "small-model"


def test_embeddings_keep_input_order_and_report_tokens(stub):
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=0)
    embedded = clients.embeddings.embed(["abc", "a"])
    assert embedded.vectors == [[3.0, 1.0], [1.0, 1.0]]  # restored to the order of the input
    assert embedded.input_tokens == 4
    assert clients.embeddings.embed([]).vectors == []
    assert clients.embeddings.embed([]).input_tokens == 0


def test_usage_sums_across_chat_runs_and_embeddings(stub):
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=0)
    meter = UsageMeter()
    agent = Agent(clients.chat)
    agent.run_sync("first", model_settings=clients.settings, usage=meter.run)
    agent.run_sync("second", model_settings=clients.settings, usage=meter.run)
    meter.add_embedding(clients.embeddings.embed(["abcd"]).input_tokens)
    assert meter.totals.as_json() == {"input": 11 + 11 + 4, "output": 3 + 3}
    assert meter.requests == 2


def test_two_server_errors_then_success(stub):
    stub.failures_left = 2
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=2)
    meter = run(clients)
    assert len(stub.chat_requests()) == 3
    assert meter.requests == 1  # failed attempts are not counted as answered requests


def test_persistent_failure_stops_after_the_retry_budget(stub):
    stub.failures_left = 10**6
    clients = ModelClients(make_profile(stub), DecodeSettings(), max_retries=2)
    with pytest.raises(ModelHTTPError):
        run(clients)
    assert len(stub.chat_requests()) == 3  # one attempt plus two retries, then it gives up
