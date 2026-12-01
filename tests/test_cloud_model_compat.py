from types import SimpleNamespace

import httpx
from openai import APIStatusError
from pydantic import BaseModel
import pytest

from agent.llm_client import MODELSCOPE_MODELS, configured_model, create_json_completion, extract_json


class Result(BaseModel):
    ok: bool


def rejected(status, message):
    response = httpx.Response(status, request=httpx.Request("POST", "https://test.invalid/v1"))
    return APIStatusError(message, response=response, body={"message": message})


def run_client(events, base_url):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        event = events.pop(0)
        if isinstance(event, Exception):
            raise event
        return event

    return SimpleNamespace(base_url=base_url, chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def test_hosted_fallback_keeps_actual_model_identity(monkeypatch):
    monkeypatch.delenv("LLM_FALLBACK_MODELS", raising=False)
    response = SimpleNamespace(model=MODELSCOPE_MODELS[1])
    client,calls = run_client([rejected(400, "Model has no provider supported"), response],
                              "https://api-inference.modelscope.cn/v1")
    assert create_json_completion(client, MODELSCOPE_MODELS[0], Result, messages=[], temperature=0) is response
    assert [call["model"] for call in calls] == list(MODELSCOPE_MODELS[:2])


def test_format_downgrade_survives_rejected_options(monkeypatch):
    monkeypatch.setenv("LLM_JSON_SCHEMA", "1")
    monkeypatch.setenv("LLM_DISABLE_THINKING", "1")
    events = [rejected(400, "Unsupported chat_template_kwargs"), rejected(400, "Unsupported json_schema"),
              rejected(422, "unsupported response_format: json_object"), 'Answer: {"ok":true}']
    client,calls = run_client(events, "https://api-inference.modelscope.cn/v1")
    output = create_json_completion(client,"primary",Result,messages=[],temperature=0)
    assert Result.model_validate(extract_json(output)).ok
    assert "extra_body" in calls[0] and "extra_body" not in calls[1]
    assert calls[1]["response_format"]["type"] == "json_schema"
    assert calls[2]["response_format"] == {"type":"json_object"}
    assert "response_format" not in calls[3]
    assert all("JSON" in call["messages"][0]["content"] for call in calls)


@pytest.mark.parametrize("status,message",[(401,"denied"),(400,"malformed messages")])
def test_auth_and_prompt_errors_are_not_retried(monkeypatch,status,message):
    monkeypatch.setenv("LLM_FALLBACK_MODELS","alternate")
    client,calls = run_client([rejected(status,message)],"https://api-inference.modelscope.cn/v1")
    with pytest.raises(APIStatusError):
        create_json_completion(client,"primary",Result,messages=[],temperature=0)
    assert len(calls)==1


@pytest.mark.parametrize("url,fallback",[
    ("http://127.0.0.1:11634/v1",None),("https://api-inference.modelscope.cn/v1","off")
])
def test_disabled_or_local_cloud_defaults_do_not_route_elsewhere(monkeypatch,url,fallback):
    if fallback is None:
        monkeypatch.delenv("LLM_FALLBACK_MODELS",raising=False)
    else:
        monkeypatch.setenv("LLM_FALLBACK_MODELS",fallback)
    client,calls = run_client([rejected(503,"unavailable")],url)
    with pytest.raises(APIStatusError):
        create_json_completion(client,"primary",Result,messages=[],temperature=0)
    assert len(calls)==1


def test_cloud_default_is_independent_of_spark_and_explicit_model(monkeypatch):
    monkeypatch.delenv("LLM_MODEL",raising=False)
    monkeypatch.delenv("LLM_BASE_URL",raising=False)
    assert configured_model()==MODELSCOPE_MODELS[0]
    monkeypatch.setenv("LLM_BASE_URL","http://model:30000/v1")
    assert configured_model()=="Qwen/Qwen3-8B"
    monkeypatch.setenv("LLM_MODEL","qwen3:8b")
    assert configured_model()=="qwen3:8b"
