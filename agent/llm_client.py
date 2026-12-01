from __future__ import annotations
import json
import os
import re
from urllib.parse import urlsplit
from openai import APIConnectionError, APIStatusError, OpenAI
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


MODELSCOPE_URL = "https://api-inference.modelscope.cn/v1"
MODELSCOPE_MODELS = ("Qwen/Qwen3.8-Flash-Next", "Qwen/Qwen3.5-35B-A3B", "Qwen/Qwen3.8-27B")


def is_modelscope_endpoint(url: str) -> bool:
    return urlsplit(url).hostname == "api-inference.modelscope.cn"


def configured_model() -> str:
    default = MODELSCOPE_MODELS[0] if is_modelscope_endpoint(os.getenv("LLM_BASE_URL", MODELSCOPE_URL)) else "Qwen/Qwen3-8B"
    return os.getenv("LLM_MODEL") or default


def fallback_models(client: OpenAI, primary: str) -> list[str]:
    configured = os.getenv("LLM_FALLBACK_MODELS")
    if configured is None:
        candidates = MODELSCOPE_MODELS if is_modelscope_endpoint(str(getattr(client, "base_url", ""))) else ()
    elif configured.strip().casefold() in {"", "0", "false", "off", "none"}:
        candidates = ()
    else:
        candidates = (item.strip() for item in configured.split(","))
    return list(dict.fromkeys([primary, *(model for model in candidates if model)]))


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
        base_url=os.getenv("LLM_BASE_URL", MODELSCOPE_URL),
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
    )
    return client, configured_model()


def _strict_patch_schema(source: dict) -> dict:
    """Give constrained model decoders the exact arguments for each patch operation."""
    definitions = source["$defs"]
    operation_fields = definitions["PatchOp"]["properties"]
    entity_fields = definitions["Entity"]["properties"]

    def non_null(field: dict) -> dict:
        return next((item for item in field.get("anyOf", ()) if item.get("type") != "null"), field)

    def variant(fields: dict, discriminator: str, type_: str, required: tuple, optional: tuple = ()) -> dict:
        properties = {discriminator: {"type": "string", "const": type_}}
        properties.update({key: non_null(fields[key]) for key in required})
        properties.update({key: fields[key] for key in optional})
        return {"type": "object", "properties": properties, "additionalProperties": False,
                "required": [discriminator, *required]}

    definitions["Entity"] = {"anyOf": [
        variant(entity_fields,"type","energy_pack",("id","x","y","amount")),
        variant(entity_fields,"type","key",("id","x","y","key_id")),
        variant(entity_fields,"type","door",("id","x","y","key_id")),
    ]}
    definitions["PatchOp"] = {"anyOf": [
        variant(operation_fields,"op","set_tile",("x","y","tile_type"),("allow_dir","move_cost")),
        variant(operation_fields,"op","set_tile_cost",("x","y","move_cost")),
        variant(operation_fields,"op","add_entity",("entity",)),
        variant(operation_fields,"op","move_entity",("entity_id","to_x","to_y")),
        variant(operation_fields,"op","remove_entity",("entity_id",)),
        variant(operation_fields,"op","set_rule",("field","value")),
    ]}
    return source


def model_options(schema: type[BaseModel]) -> dict:
    """Build OpenAI-compatible structured output and reasoning options."""
    max_tokens = int(os.getenv("LLM_MAX_TOKENS", "4096"))
    options: dict = {"max_tokens": max_tokens, "response_format": {"type": "json_object"}}
    if os.getenv("LLM_JSON_SCHEMA") == "1":
        declared = schema.model_json_schema()
        if schema.__name__ == "PatchProposal":
            declared = _strict_patch_schema(declared)
        options["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "schema": declared,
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

def _can_try_next_model(error: APIStatusError) -> bool:
    if error.status_code == 429 or 500 <= error.status_code <= 599:
        return True
    description = f"{error.code} {error.message}".casefold()
    return error.status_code in {400, 404, 422} and any(marker in description for marker in (
        "model_not_found", "model_not_supported", "no provider supported", "model does not exist",
        "model is not available", "model is not supported", "model not found",
    ))


def create_json_completion(client: OpenAI, model: str, schema: type[BaseModel], *,
                           messages: list[dict], temperature: float):
    """Keep transport compatibility separate from caller-side JSON/schema validation."""
    hosted = is_modelscope_endpoint(str(getattr(client, "base_url", "")))
    options = model_options(schema)
    if hosted:
        # Some providers require the prompt to explicitly mention JSON in JSON mode.
        instruction = "Return only a valid JSON object."
        if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
            messages = [dict(messages[0], content=f"{messages[0]['content']}\n{instruction}"), *messages[1:]]
        else:
            messages = [{"role": "system", "content": instruction}, *messages]
    candidates = fallback_models(client, model)
    for index, candidate in enumerate(candidates):
        request_options = options.copy()
        while True:
            try:
                return client.chat.completions.create(
                    model=candidate, temperature=temperature, messages=messages, **request_options,
                )
            except APIConnectionError:
                if index == len(candidates) - 1:
                    raise
                break
            except APIStatusError as error:
                description = f"{error.code} {error.param} {error.message}".casefold()
                if hosted and error.status_code in {400, 422}:
                    if "extra_body" in request_options and any(marker in description for marker in (
                        "extra_body", "chat_template_kwargs", "enable_thinking", "reasoning_effort",
                    )):
                        request_options.pop("extra_body")
                        continue
                    response_format = request_options.get("response_format")
                    if response_format and any(marker in description for marker in (
                        "response_format", "json_schema", "json_object", "structured output",
                    )):
                        if response_format["type"] == "json_schema":
                            request_options["response_format"] = {"type": "json_object"}
                        else:
                            request_options.pop("response_format")
                        continue
                if index == len(candidates) - 1 or not _can_try_next_model(error):
                    raise
                break
