# === agent/repair_loop.py ===
from __future__ import annotations
import json
import os
import re
from openai import OpenAI
from pydantic import BaseModel, Field
from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations
from core.schema import Level, PatchProposal, Predicate, ReproBundle, SearchStatus
from core.verifier import bfs_search, verify_level


def _extract_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"模型未返回有效 JSON：{text[:200]}")
    return json.loads(m.group(0))


def build_llm_client() -> tuple[OpenAI, str]:
    """统一客户端：线上走魔搭/云端 API，DGX Spark 本地无缝切换 SGLang (http://sglang-llm:30000/v1)。"""
    if not os.getenv("LLM_API_KEY"):
        raise RuntimeError("请先设置 LLM_API_KEY")
    client = OpenAI(
        base_url=os.getenv("LLM_BASE_URL", "https://api-inference.modelscope.cn/v1"),
        api_key=os.environ["LLM_API_KEY"],
        timeout=90.0,
        max_retries=0,
    )
    model = os.getenv("LLM_MODEL", "Qwen/Qwen3-8B")
    return client, model


def model_options(schema: type[BaseModel]) -> dict:
    options = {"max_tokens": 1536, "response_format": {"type": "json_object"}}
    if os.getenv("LLM_JSON_SCHEMA") == "1":
        options["response_format"] = {"type": "json_schema", "json_schema": {
            "name": schema.__name__, "schema": schema.model_json_schema(),
        }}
    effort = os.getenv("LLM_REASONING_EFFORT")
    if effort:
        options["extra_body"] = {"reasoning_effort": effort}
    return options


class CompiledIntent(BaseModel):
    predicates: list[Predicate]


def compile_intent_to_predicates(
    level: Level,
    user_intent: str,
    locked_fields: list[str],
    edit_budget: int = 3,
) -> list[Predicate]:
    client, model = build_llm_client()
    sys_prompt = (
        "你是关卡验收条件编译器。根据关卡区域列表和策划自然语言意图，"
        "输出 JSON 对象 {\"predicates\": [...]}，仅允许使用以下类型："
        "每项有 type 字段；must_pass_zone 和 only_pass_zone 使用 zone；"
        "require_distinct_routes 使用 zone_a、zone_b。"
        "只允许某区通关使用 only_pass_zone，两条路线各自通关使用 require_distinct_routes。"
        "区域名必须与输入一致，仅输出 JSON。"
        '示例：输入区域 east,west，意图“东西路线各自可以独立通关”，'
        '输出 {"predicates":[{"type":"require_distinct_routes","zone_a":"east","zone_b":"west"}]}。' 
    )
    user_prompt = json.dumps(
        {"zones": list(level.zones.keys()), "intent": user_intent},
        ensure_ascii=False,
    )
    resp = client.chat.completions.create(
        model=model,
        temperature=0.0,
        **model_options(CompiledIntent),
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    data = _extract_json(resp.choices[0].message.content or "{}")
    preds = [Predicate.model_validate(p) for p in data.get("predicates", [])]
    if not any(p.type == "solvable" for p in preds):
        preds.insert(0, Predicate(type="solvable"))
    if locked_fields:
        preds.append(Predicate(type="locked_fields", paths=locked_fields))
    preds.append(Predicate(type="max_edit_cost", budget=edit_budget))
    return preds


class RoundLog(BaseModel):
    round_idx: int
    proposal: PatchProposal
    diffs: list[dict]
    report: ReproBundle
    source: str = "model_proposal"


class RepairOutput(BaseModel):
    success: bool
    baseline_report: ReproBundle
    rounds: list[RoundLog]
    final_level: Level | None = None
    rejected_outputs: list[dict] = Field(default_factory=list)


def route_diagnostics(level: Level, predicates: list[Predicate], max_nodes: int) -> list[dict]:
    """Probe routes with additional energy and replay them at the original budget."""
    probe = level.model_copy(deep=True)
    probe.rules.initial_energy = probe.rules.max_energy
    engine = GridEngine(level)
    diagnostics = []
    for predicate in predicates:
        if predicate.type in ("must_pass_zone", "only_pass_zone") and predicate.zone:
            queries = [(predicate.zone, set())]
        elif predicate.type == "require_distinct_routes" and predicate.zone_a and predicate.zone_b:
            queries = [(predicate.zone_a, {predicate.zone_b}), (predicate.zone_b, {predicate.zone_a})]
        else:
            continue
        for zone, forbidden in queries:
            preferred = forbidden or (set(level.zones) - {zone} if predicate.type == "only_pass_zone" else set())
            route = bfs_search(probe, [zone], preferred, max_nodes=min(max_nodes, 5000))
            if route.status != SearchStatus.SAT and preferred != forbidden:
                route = bfs_search(probe, [zone], forbidden, max_nodes=min(max_nodes, 5000))
            item = {"zone": zone, "status_at_max_energy": route.status.value}
            if route.status == SearchStatus.SAT:
                original = engine.replay(route.actions)
                item.update(
                    path=route.coords,
                    actions=route.actions,
                    candidate_pickup_cells=[[step["x"], step["y"]] for step in original[1:] if not step["error"]],
                    original_failure=original[-1]["error"],
                )
                for energy in range(level.rules.initial_energy, probe.rules.max_energy + 1):
                    probe.rules.initial_energy = energy
                    if GridEngine(probe).replay(route.actions)[-1]["error"] is None:
                        item["minimum_start_energy_for_this_route"] = energy
                        break
                probe.rules.initial_energy = probe.rules.max_energy
            diagnostics.append(item)
    return diagnostics


class CandidateChoice(BaseModel):
    candidate: int


def candidate_repairs(level, predicates, hints, max_nodes):
    """Find a bounded set of energy edits; every offered edit passes the real verifier."""
    locked = [p for predicate in predicates if predicate.type == "locked_fields" for p in predicate.paths]
    existing = {(entity.x, entity.y) for entity in level.entities}
    supply_id = "repair_supply"
    while any(entity.id == supply_id for entity in level.entities):
        supply_id += "_"
    cells = sorted({tuple(cell) for hint in hints for cell in hint.get("candidate_pickup_cells", [])}
                   - existing - {level.rules.start, level.rules.goal})[:12]
    minimums = sorted({hint["minimum_start_energy_for_this_route"] for hint in hints
                       if hint.get("minimum_start_energy_for_this_route", 0) > level.rules.initial_energy})[:4]
    shortages = sorted({energy - level.rules.initial_energy for energy in minimums})
    supplies = [{"op": "add_entity", "entity": {
        "id": supply_id, "type": "energy_pack", "x": x, "y": y, "amount": amount,
    }} for x, y in cells for amount in shortages]
    settings = [{"op": "set_rule", "field": "initial_energy", "value": energy} for energy in minimums]
    alternatives = [[op] for op in supplies + settings] + [
        [setting, supply] for setting in settings for supply in supplies
    ]
    accepted = []
    for ops in alternatives[:160]:
        patch = PatchProposal(rationale="模型从通过验证的候选中选择", operations=ops)
        if check_lock_violations(patch, locked):
            continue
        edited, diff = apply_patch(level, patch)
        report = verify_level(edited, predicates, patch=patch, max_nodes=min(max_nodes, 5000))
        if report.overall_passed:
            accepted.append((patch, edited, diff, report))
            if len(accepted) == 4:
                break
    return accepted


def run_cegis_repair(
    broken_level: Level,
    predicates: list[Predicate],
    user_intent: str,
    max_rounds: int = 3,
    max_nodes: int = 150_000,
) -> RepairOutput:
    locked_fields = [p for pred in predicates if pred.type == "locked_fields" for p in pred.paths]
    baseline = verify_level(broken_level, predicates, max_nodes=max_nodes)
    if baseline.overall_passed:
        return RepairOutput(success=True, baseline_report=baseline, rounds=[], final_level=broken_level)

    client, model = build_llm_client()
    sys_prompt = (
        "你是确定性关卡修复 Agent。请输出严格符合 PatchProposal Schema 的 JSON："
        "{\"rationale\": \"...\", \"operations\": [...] }。\n"
        "每步使用 op 字段。set_tile 需要 x,y,tile_type；set_tile_cost 需要 x,y,move_cost；"
        "add_entity 需要 entity 对象（id,type,x,y，能量包另需 amount）；"
        "remove_entity 需要 entity_id；move_entity 需要 entity_id,to_x,to_y；"
        "set_rule 需要 field,value，仅支持 initial_energy 和 max_steps。"
        "未指定地块默认可走，除非墙或被门阻挡；移动先扣目标格费用，再拾取目标格物品。"
        "两条独立路线分别禁止经过另一条路线的特征区。"
        "route_diagnostics 给出原规则下可达的补给位置和该轨迹最少起始能量。"
        "若路线缺能，考虑在欠能之前放置至少能覆盖差额的能量包；不能进入的格子放补给没有用。"
        "若只允许一条路线，避免同时给其他路径补能。不要把补给放在墙上。仅输出 JSON。\n"
        "严禁修改 locked_fields；尽量用最少操作满足所有谓词。若验证器返回逃逸路径或失败诊断，请根据反例修正。"
    )

    hints = route_diagnostics(broken_level, predicates, max_nodes)
    messages = [
        {"role": "system", "content": sys_prompt},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "intent": user_intent,
                    "locked_fields": locked_fields,
                    "predicates": [p.model_dump(exclude_none=True) for p in predicates],
                    "level": broken_level.model_dump(exclude_none=True),
                    "route_diagnostics": hints,
                    "baseline_failure": [p.model_dump(exclude_defaults=True) for p in baseline.predicate_results if not p.passed],
                },
                ensure_ascii=False,
            ),
        },
    ]

    rounds: list[RoundLog] = []
    rejected_outputs: list[dict] = []
    for r in range(1, max_rounds + 1):
        resp = client.chat.completions.create(
            model=model,
            temperature=0.2,
            **model_options(PatchProposal),
            messages=messages,
        )
        raw = resp.choices[0].message.content or "{}"
        try:
            proposal = PatchProposal.model_validate(_extract_json(raw))
        except ValueError as error:
            diagnostic = str(error)[:500]
            rejected_outputs.append({"round_idx": r, "diagnostic": diagnostic})
            messages.extend([
                {"role": "assistant", "content": raw[:4000]},
                {"role": "user", "content": f"JSON 提案未通过格式校验：{diagnostic}。请从原图重新给出完整提案。"},
            ])
            continue

        lock_viols = check_lock_violations(proposal, locked_fields)
        patched_level, diffs = apply_patch(broken_level, proposal)
        report = verify_level(
            patched_level,
            predicates,
            patch=proposal,
            lock_violations=lock_viols,
            max_nodes=max_nodes,
        )
        rounds.append(RoundLog(round_idx=r, proposal=proposal, diffs=diffs, report=report))

        if report.overall_passed:
            return RepairOutput(
                success=True,
                baseline_report=baseline,
                rounds=rounds,
                final_level=patched_level,
                rejected_outputs=rejected_outputs,
            )

        # 将确定性反例（含逃逸路径、锁冲突或卡死坐标）注入下一轮 CEGIS
        failed_feedback = [
            pr.model_dump(exclude_none=True) for pr in report.predicate_results if not pr.passed
        ]
        messages.append({"role": "assistant", "content": raw})
        messages.append(
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "verifier_verdict": "REJECTED",
                        "failed_predicates": failed_feedback,
                        "instruction": "请基于上述确定性反例重新提出完整补丁（基于原始坏关卡），不可累积上一轮错误修改。",
                    },
                    ensure_ascii=False,
                ),
            }
        )

    candidates = candidate_repairs(broken_level, predicates, hints, max_nodes)
    if candidates:
        response = client.chat.completions.create(
            model=model,
            temperature=0,
            **model_options(CandidateChoice),
            messages=[
                {"role": "system", "content": '选择最贴合策划意图的候选。仅返回 {"candidate": 候选编号}，编号从 1 开始。'},
                {"role": "user", "content": json.dumps({
                    "intent": user_intent,
                    "candidates": [{"candidate": i, "operations": patch.model_dump(exclude_none=True)["operations"]}
                                   for i, (patch, _, _, _) in enumerate(candidates, 1)],
                }, ensure_ascii=False)},
            ],
        )
        try:
            choice = CandidateChoice.model_validate(_extract_json(response.choices[0].message.content or "")).candidate
            if not 1 <= choice <= len(candidates):
                raise ValueError("候选编号不在范围内")
        except ValueError as error:
            rejected_outputs.append({"round_idx": max_rounds + 1, "diagnostic": str(error)[:500]})
        else:
            patch, level, diff, report = candidates[choice - 1]
            rounds.append(RoundLog(round_idx=max_rounds + 1, proposal=patch, diffs=diff,
                                   report=report, source="model_selected_verified_candidate"))
            return RepairOutput(success=True, baseline_report=baseline, rounds=rounds,
                                final_level=level, rejected_outputs=rejected_outputs)

    return RepairOutput(success=False, baseline_report=baseline, rounds=rounds, final_level=None, rejected_outputs=rejected_outputs)
