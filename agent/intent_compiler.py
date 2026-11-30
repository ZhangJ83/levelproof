from __future__ import annotations
import json
from pydantic import BaseModel, ValidationError
from agent.llm_client import build_llm_client, extract_json, model_options
from core.schema import Level, Predicate


class CompiledIntent(BaseModel):
    predicates: list[Predicate]


BEHAVIORAL_PREDICATES = {
    "solvable", "exists_pass_zone", "all_win_pass_zone", "only_pass_zone",
    "ordered_pass", "joint_pass_zones", "require_distinct_routes", "route_budget_guard",
}


def validate_behavioral_predicates(level: Level, predicates: list[Predicate], *, allow_legacy: bool = False) -> list[Predicate]:
    behavioral = []
    for pred in predicates:
        if pred.type in {"locked_fields", "max_edit_cost"}:
            continue
        if pred.type not in BEHAVIORAL_PREDICATES and not (allow_legacy and pred.type == "must_pass_zone"):
            raise ValueError(f"无效验收谓词：{pred.type}，请重新编译。")
        missing = set(pred.referenced_zones()) - level.zones.keys()
        if missing:
            raise ValueError(f"谓词 {pred.type} 引用了未知区域：{sorted(missing)}")
        if pred.type != "solvable":
            behavioral.append(pred)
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
        "使用 v2.0 行为谓词，区域名严格从输入的 zones 选取。不要输出 locked_fields/max_edit_cost/must_pass_zone。\n"
        "'至少有一条走下路的路线' -> {\"type\":\"exists_pass_zone\",\"zone\":\"lower_route\"}。\n"
        "'必须经过下路'或'只能走下路' -> {\"type\":\"all_win_pass_zone\",\"zone\":\"lower_route\"}。"
        "存在一条走下路的解不能排除其他绕路。\n"
        "'所有路线都要同时经过 A 和 B' -> {\"type\":\"joint_pass_zones\",\"zones\":[\"A\",\"B\"],\"quantifier\":\"all_winning\"}。"
        "同一条路线必须满足全部区域，不能拆成多个存在谓词。\n"
        "'拿完钥匙后经西侧密道返回' -> {\"type\":\"ordered_pass\",\"sequence\":[\"key_route\",\"west_passage\"],\"quantifier\":\"all_winning\"}。"
        "若策划只要求至少一种顺序可行，使用 quantifier=exists。\n"
        "'两条路线各自可通关' -> require_distinct_routes(zone_a, zone_b, isolation_mode)。"
        "默认 zone_exclusive；明确要求不共用通道边或补给时使用 edge_disjoint 或 supply_independent。\n"
        "通关步数和剩余能量约束用 route_budget_guard(min_steps, max_steps, max_remaining_energy, quantifier)，仅填写适用的边界。\n"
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
            behavioral = validate_behavioral_predicates(level, compiled.predicates)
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
