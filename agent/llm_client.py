from __future__ import annotations
import json
import os
import re
from openai import OpenAI
from pydantic import BaseModel


def extract_json(text: str) -> dict:
    """Extract a JSON object from model output, safely stripping <think> blocks and fences."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    if "<think>" in cleaned and "</think>" not in cleaned:
        # Handle truncated reasoning before JSON if any brace appears after it
        cleaned = cleaned.split("<think>", 1)[-1].strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()

    decoder = json.JSONDecoder()
    candidates: list[dict] = []
    idx = 0
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                candidates.append(obj)
            idx = end
        except json.JSONDecodeError:
            idx = brace + 1

    if not candidates:
        raise ValueError(f"模型未返回有效 JSON：{text[:200]}")
    return candidates[-1]


def configured_model() -> str:
    return os.getenv("LLM_MODEL", "Qwen/Qwen3-8B")


def response_model_id(response) -> str | None:
    model = getattr(response, "model", None)
    return model if isinstance(model, str) and model.strip() else None


def build_llm_client() -> tuple[OpenAI, str]:
    """统一客户端：线上走魔搭/云端 API，DGX Spark 本地无缝切换 SGLang (http://model:30000/v1)。"""
    api_key = os.getenv("LLM_API_KEY")
    if not api_key:
        raise RuntimeError("请先设置 LLM_API_KEY")
    timeout = float(os.getenv("LLM_TIMEOUT", "90.0"))
    client = OpenAI(
        base_url=os.getenv("LLM_BASE_URL", "https://api-inference.modelscope.cn/v1"),
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
    )
    return client, configured_model()


def model_options(schema: type[BaseModel]) -> dict:
    """Build OpenAI-compatible structured output and reasoning options."""
    max_tokens = int(os.getenv("LLM_MAX_TOKENS", "4096"))
    options: dict = {"max_tokens": max_tokens, "response_format": {"type": "json_object"}}
    if os.getenv("LLM_JSON_SCHEMA") == "1":
        options["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "schema": schema.model_json_schema(),
            },
        }
    extra_body: dict = {}
    effort = os.getenv("LLM_REASONING_EFFORT")
    if effort:
        extra_body["reasoning_effort"] = effort
    if os.getenv("LLM_DISABLE_THINKING") == "1":
        extra_body["chat_template_kwargs"] = {"enable_thinking": False}
    if extra_body:
        options["extra_body"] = extra_body
    return options
