from __future__ import annotations
from collections.abc import Callable
import json
import re
from pydantic import BaseModel, ValidationError
from agent.llm_client import build_llm_client, create_json_completion, extract_json, response_model_id
from agent.protection import resolve_protection
from core.schema import ConstraintLock, Level, Predicate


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


# Deliberately narrow. Ambiguous natural language still goes through the model.
BARE_SOLVABILITY = re.compile(
    r"(?:确认(?:一下)?是否(?:至少)?有一条通关路线|(?:仍须|必须|需要)?(?:还能|可以|能够|可以正常)通关|"
    r"verify (?:that )?(?:the level is solvable|there is (?:at least )?one winning route))",
    re.IGNORECASE,
)


def normalize_compiled_behavior(level: Level, predicates: list[Predicate], intent: str) -> list[Predicate]:
    """Drop compiler placeholders while retaining meaningful designer-specified bounds."""
    if BARE_SOLVABILITY.fullmatch(intent.strip().rstrip("。.!！?？")):
        return []
    normalized = []
    # A rule-preservation request or a reduced initial balance is not a numeric
    # bound on a winning route. Require a metric and a stated numeric quantity.
    value = r"(?:\d+|[零一二两三四五六七八九十百千万]+)"
    step_bound = bool(re.search(rf"(?:(?:步数|通关步数|steps?).{{0,14}}{value}|{value}\s*步(?:以内|以上|以下|内|通关)?|{value}\s*(?:moves?|steps?))", intent, re.I))
    energy_bound = bool(re.search(rf"(?:(?:剩余能量|能量余量|remaining energy).{{0,14}}{value}|{value}.{{0,10}}(?:剩余能量|能量余量|remaining energy))", intent, re.I))
    for predicate in predicates:
        if predicate.type == "route_budget_guard":
            if not step_bound and not energy_bound:
                continue
            bounds = {"min_steps": predicate.min_steps if step_bound else None,
                      "max_steps": predicate.max_steps if step_bound else None,
                      "max_remaining_energy": predicate.max_remaining_energy if energy_bound else None}
            if all(value is None for value in bounds.values()):
                continue
            predicate = predicate.model_copy(update=bounds)
            # A stated numeric value may be a deliberate cap on future edits even if
            # the current map already enforces it. Preserve these contracts.
            values = (predicate.min_steps, predicate.max_steps, predicate.max_remaining_energy)
            stated = any(value is not None and re.search(rf"(?<!\d){value}(?!\d)", intent)
                         for value in values)
            if not stated and (predicate.min_steps is None or predicate.min_steps == 0) and (
                predicate.max_steps is None or predicate.max_steps >= level.rules.max_steps
            ) and (predicate.max_remaining_energy is None or predicate.max_remaining_energy >= level.rules.max_energy):
                continue
        normalized.append(predicate)
    return normalized


def compile_intent_to_predicates(
    level: Level,
    user_intent: str,
    locked_fields: list[str],
    edit_budget: int = 3,
    *,
    approved_baseline: Level | None = None,
    positional_locks: list[ConstraintLock] | None = None,
    observe_model: Callable[[str | None], None] | None = None,
    observe_usage: Callable[[int | None, int | None], None] | None = None,
) -> list[Predicate]:
    """Compile natural-language designer intent into verifiable LevelProof predicates."""
    locked_fields, positions = resolve_protection(
        level, user_intent, locked_fields, approved_baseline=approved_baseline, positional_locks=positional_locks,
    )
    client, model = build_llm_client()
    sys_prompt = """
你将关卡策划意图转换成 LevelProof v2.0 条件。返回 {"predicates": [...]}，只写用户实际要求的路线或难度条件。
系统始终另行检查可通关、锁字段和编辑预算。如果意图只要求仍然能通关，或者只描述调参，没有具体路线、顺序或数值边界，返回 {"predicates": []}。不要从区域列表猜测要求。

1. 路线存在性。至少有一种可通关方式经过某区域，使用 exists_pass_zone，并填 zone。
2. 路线全称性。每条通关路线都必须经过某区域、只允许经过某区域或不能绕过，使用 all_win_pass_zone，并填 zone。
3. 顺序。先经过 A 再经过 B，使用一个 ordered_pass，填 sequence=[A,B]。所有通关路线须遵守时填 quantifier=all_winning；只要求有一条时填 exists。不能拆成两个区域条件，不能把顺序写入 zones。
4. 同一路线联合条件。要求同一条路径经过 A 和 B 但没有先后时，使用一个 joint_pass_zones，填 zones=[A,B] 和 quantifier。
5. 独立路线。允许两条路线独立通关时，使用 require_distinct_routes，填 zone_a、zone_b 和 isolation_mode。默认 zone_exclusive。仅明确要求互不共用通道边或补给时，使用 edge_disjoint 或 supply_independent。
6. 数值边界。只在明确给出通关步数或剩余能量限制时，使用 route_budget_guard，填写合适的 min_steps、max_steps、max_remaining_energy 和 quantifier。

示例
- 意图“下调体力后仍须能通关”，zones=[east_room,west_room] -> {"predicates":[]}
- “至少保留一条经过东室的通关路”，zones=[east_room,west_room] -> {"predicates":[{"type":"exists_pass_zone","zone":"east_room"}]}
- “所有路线都得先拿到铜房的物品，再经过西厅”，zones=[copper_room,west_hall] -> {"predicates":[{"type":"ordered_pass","sequence":["copper_room","west_hall"],"quantifier":"all_winning"}]}
- “至少有一条路线同时经过两厅”，zones=[east_hall,west_hall] -> {"predicates":[{"type":"joint_pass_zones","zones":["east_hall","west_hall"],"quantifier":"exists"}]}

只可引用输入 zones 中的区域 ID。禁止输出已废弃的 must_pass_zone。字段只写该类型需要的参数。只输出 JSON。
""".strip()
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
        resp = create_json_completion(client, model, CompiledIntent, messages=messages, temperature=0.0)
        if observe_model is not None:
            observe_model(response_model_id(resp))
        if observe_usage is not None:
            usage = getattr(resp, "usage", None)
            observe_usage(getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))
        raw = resp.choices[0].message.content or "{}"
        try:
            compiled = CompiledIntent.model_validate(extract_json(raw))
            behavioral = normalize_compiled_behavior(
                level, validate_behavioral_predicates(level, compiled.predicates), user_intent
            )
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
    if locked_fields or positions:
        preds.append(Predicate(type="locked_fields", paths=locked_fields, constraint_locks=positions))
    preds.append(Predicate(type="max_edit_cost", budget=edit_budget))
    return preds
