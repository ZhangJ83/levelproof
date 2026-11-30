from __future__ import annotations
import json
from pydantic import BaseModel, ValidationError
from agent.llm_client import build_llm_client, extract_json, model_options
from core.schema import Level, Predicate


class CompiledIntent(BaseModel):
    predicates: list[Predicate]


_ALLOWED_BEHAVIORAL = {"solvable", "must_pass_zone", "only_pass_zone", "require_distinct_routes"}


def _validate_compiled_predicates(level: Level, raw_preds: list[Predicate]) -> list[Predicate]:
    behavioral: list[Predicate] = []
    for p in raw_preds:
        if p.type not in _ALLOWED_BEHAVIORAL:
            continue
        if p.type in ("must_pass_zone", "only_pass_zone"):
            if not p.zone or p.zone not in level.zones:
                raise ValueError(f"谓词 {p.type} 引用了未知区域 {p.zone!r}，可选区域：{list(level.zones)}")
        elif p.type == "require_distinct_routes":
            if (
                not p.zone_a
                or not p.zone_b
                or p.zone_a not in level.zones
                or p.zone_b not in level.zones
                or p.zone_a == p.zone_b
            ):
                raise ValueError(
                    f"谓词 require_distinct_routes 区域无效 ({p.zone_a!r}, {p.zone_b!r})，可选区域：{list(level.zones)}"
                )
        if p.type != "solvable":
            behavioral.append(p)
    return behavioral


def compile_intent_to_predicates(
    level: Level,
    user_intent: str,
    locked_fields: list[str],
    edit_budget: int = 3,
) -> list[Predicate]:
    """Compile natural-language designer intent into verifiable LevelProof predicates."""
    client, model = build_llm_client()
    sys_prompt = (
        "你是关卡验收条件编译器。根据关卡区域列表和策划自然语言意图，"
        "输出 JSON 对象 {\"predicates\": [...]}。\n"
        "仅允许输出以下行为谓词：\n"
        "1) {\"type\": \"only_pass_zone\", \"zone\": \"区域名\"} — 仅允许经由某区域通关，禁止旁路；\n"
        "2) {\"type\": \"require_distinct_routes\", \"zone_a\": \"区域A\", \"zone_b\": \"区域B\"} — 两条路线各自可独立通关；\n"
        "3) {\"type\": \"must_pass_zone\", \"zone\": \"区域名\"} — 必须经过某区域通关。\n"
        "区域名必须严格从输入的 zones 中选取，不要编造不存在的区域，也不要输出 locked_fields/max_edit_cost。\n"
        "示例1：zones=['bridge_route','lower_route','north_corridor']，意图'两条路线各自独立通关' -> "
        "{\"predicates\":[{\"type\":\"require_distinct_routes\",\"zone_a\":\"bridge_route\",\"zone_b\":\"lower_route\"}]}\n"
        "示例2：zones=['bridge_route','lower_route']，意图'让下路成为唯一可通关路线' -> "
        "{\"predicates\":[{\"type\":\"only_pass_zone\",\"zone\":\"lower_route\"}]}\n"
        "示例3：zones=['key_route','west_passage']，意图'拿完钥匙后经西侧密道返回通关' -> "
        "{\"predicates\":[{\"type\":\"must_pass_zone\",\"zone\":\"key_route\"},{\"type\":\"only_pass_zone\",\"zone\":\"west_passage\"}]}\n"
        "仅输出 JSON。"
    )
    messages = [
        {"role": "system", "content": sys_prompt},
        {
            "role": "user",
            "content": "请将下列策划意图编译为 {\"predicates\": [...]} JSON，不要原样返回输入字段：\n"
            + json.dumps(
                {"level_id": level.level_id, "zones": list(level.zones.keys()), "intent": user_intent},
                ensure_ascii=False,
            ),
        },
    ]

    behavioral: list[Predicate] = []
    last_err: Exception | None = None
    for attempt in range(2):
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            **model_options(CompiledIntent),
            messages=messages,
        )
        raw = resp.choices[0].message.content or "{}"
        try:
            compiled = CompiledIntent.model_validate(extract_json(raw))
            behavioral = _validate_compiled_predicates(level, compiled.predicates)
            last_err = None
            break
        except (ValueError, ValidationError) as err:
            last_err = err
            if attempt == 0:
                messages.append({"role": "assistant", "content": raw[:2000]})
                messages.append({
                    "role": "user",
                    "content": f"编译结果校验失败：{err}。请严格使用合法区域名 {list(level.zones.keys())} 重新输出 JSON。",
                })
    if last_err is not None:
        raise ValueError(f"意图编译未生成有效谓词：{last_err}")

    preds = [Predicate(type="solvable"), *behavioral]
    if locked_fields:
        preds.append(Predicate(type="locked_fields", paths=locked_fields))
    preds.append(Predicate(type="max_edit_cost", budget=edit_budget))
    return preds
