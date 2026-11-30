from __future__ import annotations
from collections import deque
import json
import time
from pydantic import BaseModel, Field, ValidationError
from agent.intent_compiler import compile_intent_to_predicates
from agent.llm_client import build_llm_client, extract_json, model_options
from core.engine import DIRS, GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate, ReproBundle, SearchStatus
from core.verifier import bfs_search, verify_level

# Keep backwards-compatible alias for existing imports
_extract_json = extract_json


class RoundLog(BaseModel):
    round_idx: int
    proposal: PatchProposal
    diffs: list[dict]
    report: ReproBundle
    verify_ms: float = 0.0
    source: str = "model_proposal"


class RepairOutput(BaseModel):
    success: bool
    baseline_report: ReproBundle
    rounds: list[RoundLog]
    final_level: Level | None = None
    rejected_outputs: list[dict] = Field(default_factory=list)


def _reachable_obstacle_hints(level: Level) -> dict:
    """Find walls and one-way gates adjacent to reachable states for obstacle-deadlock guidance."""
    engine = GridEngine(level)
    init = engine.initial_state()
    seen = {init}
    queue = deque([init])
    reachable_coords = {(init.x, init.y)}
    blocking_walls: set[tuple[int, int]] = set()
    blocking_one_ways: dict[tuple[int, int], str] = {}

    while queue:
        st = queue.popleft()
        for act, (dx, dy) in DIRS.items():
            nx, ny = st.x + dx, st.y + dy
            if not (0 <= nx < level.width and 0 <= ny < level.height):
                continue
            nxt, err = engine.step(st, act)
            if nxt is None:
                if err == "wall":
                    blocking_walls.add((nx, ny))
                elif err and err.startswith("one_way_blocked"):
                    blocking_one_ways[(nx, ny)] = err
                continue
            if nxt not in seen:
                seen.add(nxt)
                reachable_coords.add((nxt.x, nxt.y))
                queue.append(nxt)

    # Highlight walls that sit directly adjacent to BOTH reachable cells and unreached walkable cells
    all_walls = {(t.x, t.y) for t in level.tiles if t.type == "wall"}
    bridging_walls = []
    for wx, wy in sorted(blocking_walls):
        unreached_neighbors = []
        for dx, dy in DIRS.values():
            ax, ay = wx + dx, wy + dy
            if (
                0 <= ax < level.width
                and 0 <= ay < level.height
                and (ax, ay) not in all_walls
                and (ax, ay) not in reachable_coords
            ):
                unreached_neighbors.append([ax, ay])
        if unreached_neighbors:
            bridging_walls.append({"x": wx, "y": wy, "opens_into": unreached_neighbors})

    # Also detect walls adjacent only to reachable cells (potential loop-closing shortcuts like west_passage)
    loop_walls = []
    for wx, wy in sorted(blocking_walls):
        adj_reachable = []
        for dx, dy in DIRS.values():
            ax, ay = wx + dx, wy + dy
            if (ax, ay) in reachable_coords:
                adj_reachable.append([ax, ay])
        if len(adj_reachable) >= 2:
            loop_walls.append({
                "x": wx,
                "y": wy,
                "connects_reachable_cells": adj_reachable,
                "in_zones": sorted(engine.cell_all_zones.get((wx, wy), set())),
            })

    return {
        "reachable_cells": sorted([list(c) for c in reachable_coords]),
        "bridging_walls": bridging_walls,
        "loop_closing_walls": loop_walls,
        "blocked_one_ways": [
            {"x": x, "y": y, "reason": reason} for (x, y), reason in sorted(blocking_one_ways.items())
        ],
    }


def route_diagnostics(level: Level, predicates: list[Predicate], max_nodes: int) -> list[dict]:
    """Probe routes with additional energy and structural obstacle analysis."""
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
            route = bfs_search(probe, [zone], preferred, max_nodes=min(max_nodes, 8000))
            if route.status != SearchStatus.SAT and preferred != forbidden:
                route = bfs_search(probe, [zone], forbidden, max_nodes=min(max_nodes, 8000))
            item: dict = {"zone": zone, "status_at_max_energy": route.status.value}
            if route.status == SearchStatus.SAT:
                original = engine.replay(route.actions)
                existing = {(e.x, e.y) for e in level.entities}
                item.update(
                    path=route.coords,
                    actions=route.actions,
                    candidate_pickup_cells=[
                        [step["x"], step["y"]]
                        for step in original[1:]
                        if not step["error"] and (step["x"], step["y"]) not in existing
                        and (step["x"], step["y"]) not in (level.rules.start, level.rules.goal)
                    ],
                    original_failure=original[-1]["error"],
                )
                for energy in range(level.rules.initial_energy, probe.rules.max_energy + 1):
                    probe.rules.initial_energy = energy
                    if GridEngine(probe).replay(route.actions)[-1]["error"] is None:
                        item["minimum_start_energy_for_this_route"] = energy
                        item["energy_deficit"] = max(0, energy - level.rules.initial_energy)
                        break
                probe.rules.initial_energy = probe.rules.max_energy
            else:
                item["obstacle_analysis"] = _reachable_obstacle_hints(level)
            diagnostics.append(item)
    return diagnostics


def _ascii_map(level: Level) -> list[str]:
    """Render a compact ASCII map for accurate spatial reasoning by small LLMs."""
    tiles = {(t.x, t.y): t for t in level.tiles}
    ents = {(e.x, e.y): e for e in level.entities}
    rows = []
    for y in range(level.height):
        chars = []
        for x in range(level.width):
            if (x, y) == level.rules.start:
                chars.append("S")
            elif (x, y) == level.rules.goal:
                chars.append("G")
            elif (x, y) in ents:
                e = ents[(x, y)]
                chars.append({"energy_pack": "+", "key": "K", "door": "D"}.get(e.type, "E"))
            elif (x, y) in tiles:
                t = tiles[(x, y)]
                if t.type == "wall":
                    chars.append("#")
                elif t.type == "bridge":
                    chars.append("B")
                elif t.type == "swamp":
                    chars.append("~")
                elif t.type == "one_way":
                    chars.append({"N": "^", "S": "v", "E": ">", "W": "<"}.get(t.allow_dir or "", "O"))
                else:
                    chars.append(".")
            else:
                chars.append(".")
        rows.append(f"y={y}: " + " ".join(chars))
    return rows


class CandidateChoice(BaseModel):
    candidate: int


def candidate_repairs(
    level: Level,
    predicates: list[Predicate],
    hints: list[dict],
    max_nodes: int,
):
    """Bounded verified-candidate search used only as optional fallback after CEGIS rounds."""
    locked = [p for predicate in predicates if predicate.type == "locked_fields" for p in predicate.paths]
    existing = {(entity.x, entity.y) for entity in level.entities}
    wall_coords = {(t.x, t.y) for t in level.tiles if t.type == "wall"}

    def unique_id(base: str) -> str:
        name = base
        idx = 1
        existing_ids = {e.id for e in level.entities}
        while name in existing_ids:
            idx += 1
            name = f"{base}_{idx}"
        return name

    cells = sorted(
        {tuple(cell) for hint in hints for cell in hint.get("candidate_pickup_cells", [])}
        - existing - wall_coords - {level.rules.start, level.rules.goal}
    )[:16]
    minimums = sorted({
        hint["minimum_start_energy_for_this_route"]
        for hint in hints
        if hint.get("minimum_start_energy_for_this_route", 0) > level.rules.initial_energy
    })[:4]
    shortages = sorted({energy - level.rules.initial_energy for energy in minimums})

    id_a = unique_id("repair_supply_a")
    id_b = unique_id("repair_supply_b")
    supplies_a = [
        {"op": "add_entity", "entity": {"id": id_a, "type": "energy_pack", "x": x, "y": y, "amount": amount}}
        for x, y in cells
        for amount in shortages
    ]
    supplies_b = [
        {"op": "add_entity", "entity": {"id": id_b, "type": "energy_pack", "x": x, "y": y, "amount": amount}}
        for x, y in cells
        for amount in shortages
    ]
    settings = [{"op": "set_rule", "field": "initial_energy", "value": energy} for energy in minimums]

    # Also consider opening loop-closing or bridging walls for logic/one-way levels
    tile_edits = []
    seen_wall_coords: set[tuple[int, int]] = set()
    for hint in hints:
        obs = hint.get("obstacle_analysis") or {}
        for item in obs.get("loop_closing_walls", []) + obs.get("bridging_walls", []):
            wx, wy = item["x"], item["y"]
            if (wx, wy) in seen_wall_coords:
                continue
            seen_wall_coords.add((wx, wy))
            tile_edits.append({"op": "set_tile", "x": wx, "y": wy, "tile_type": "floor"})
            for direction in ("S", "W", "E", "N"):
                tile_edits.append({"op": "set_tile", "x": wx, "y": wy, "tile_type": "one_way", "allow_dir": direction})

    alternatives: list[list[dict]] = [[op] for op in (supplies_a + tile_edits + settings)]
    for i, op_a in enumerate(supplies_a):
        ax, ay = op_a["entity"]["x"], op_a["entity"]["y"]
        for op_b in supplies_b[i + 1:]:
            if (op_b["entity"]["x"], op_b["entity"]["y"]) != (ax, ay):
                alternatives.append([op_a, op_b])
    alternatives.extend([[setting, op_a] for setting in settings for op_a in supplies_a])

    accepted = []
    for ops in alternatives[:300]:
        patch = PatchProposal(rationale="模型从通过验证的候选中选择", operations=ops)
        if check_lock_violations(patch, locked, base_level=level):
            continue
        if validate_patch_placement(level, patch):
            continue
        edited, diff = apply_patch(level, patch)
        report = verify_level(edited, predicates, patch=patch, base_level=level, max_nodes=min(max_nodes, 8000))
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
    allow_fallback: bool = True,
) -> RepairOutput:
    locked_fields = [p for pred in predicates if pred.type == "locked_fields" for p in pred.paths]
    baseline = verify_level(broken_level, predicates, base_level=broken_level, max_nodes=max_nodes)
    if baseline.overall_passed:
        return RepairOutput(success=True, baseline_report=baseline, rounds=[], final_level=broken_level)

    client, model = build_llm_client()
    sys_prompt = (
        "你是确定性关卡修复 Agent。请输出严格符合 PatchProposal Schema 的 JSON："
        "{\"rationale\": \"...\", \"operations\": [...] }。\n"
        "允许操作 op（操作越少越好，通常只需 1–2 个操作）：\n"
        "- add_entity: entity={id, type('energy_pack'|'key'|'door'), x, y, amount}（补能量首选此操作！禁止放在墙#、起点S、终点G或已有实体上；不要随意新增多余钥匙）\n"
        "- set_tile: x, y, tile_type ('floor'|'wall'|'bridge'|'one_way'|'swamp'), 仅当 tile_type='one_way' 时填写 allow_dir('N'|'S'|'E'|'W')；禁止对已经是平地('.')的格子或 locked_fields 中的坐标调用 set_tile！\n"
        "- set_tile_cost: x, y, move_cost（禁止对 locked_fields 中的坐标调用）\n"
        "- remove_entity: entity_id\n"
        "- move_entity: entity_id, to_x, to_y\n"
        "- set_rule: field('initial_energy'|'max_steps'), value（注意 set_rule 代价为 2，其余操作代价为 1）\n"
        "物理规则：未指定地块默认可走(move_cost=1)；移动先扣目标格费用，再拾取目标格物品。\n"
        "修复策略（严格遵守）：\n"
        "1. operations 只包含需要新增或修改的操作，不要把本就存在且已锁定的格子/实体再写进 operations！严禁触碰 locked_fields，总代价不超过 max_edit_cost。\n"
        "2. 若某条路径在 route_diagnostics 中显示 energy_deficit > 0，直接在该路径的 candidate_pickup_cells 中选一个空格放置 amount = energy_deficit 的 energy_pack（无需 set_tile）。\n"
        "3. 若存在 require_distinct_routes(zone_a, zone_b)，需保证两条路径各自独立满足（如分别为每条缺能路线在各自的 candidate_pickup_cells 放置 energy_pack）。\n"
        "4. 若存在 only_pass_zone(zone)，切勿提高 initial_energy 导致旁路/桥路逃逸，也不要封堵 locked_fields 里的格子，仅在目标路线定点补给或打通对应密道。\n"
        "5. 若某路线 status_at_max_energy=UNSAT 且给出 obstacle_analysis.loop_closing_walls，优先用 set_tile 将其中 in_zones 包含目标区域的墙体改为 floor（或对应方向的 one_way）。\n"
        "6. 若验证器打回，必须依据 failed_predicates 实质性修改（例如删掉违规的 set_tile、增加不足的 amount、或改开目标区域的墙），禁止重复相同操作。仅输出 JSON。"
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
                    "ascii_grid": _ascii_map(broken_level),
                    "level": broken_level.model_dump(exclude_none=True),
                    "route_diagnostics": hints,
                    "baseline_failure": [
                        p.model_dump(exclude_defaults=True) for p in baseline.predicate_results if not p.passed
                    ],
                },
                ensure_ascii=False,
            ),
        },
    ]

    rounds: list[RoundLog] = []
    rejected_outputs: list[dict] = []
    prev_ops_json: str | None = None
    temps = (0.2, 0.45, 0.7)

    for r in range(1, max_rounds + 1):
        temp = temps[min(r - 1, len(temps) - 1)]
        resp = client.chat.completions.create(
            model=model,
            temperature=temp,
            **model_options(PatchProposal),
            messages=messages,
        )
        raw = resp.choices[0].message.content or "{}"
        try:
            proposal = PatchProposal.model_validate(extract_json(raw))
        except (ValueError, ValidationError) as error:
            diagnostic = str(error)[:500]
            rejected_outputs.append({"round_idx": r, "diagnostic": diagnostic})
            messages.extend([
                {"role": "assistant", "content": raw[:4000]},
                {"role": "user", "content": f"JSON 提案未通过格式校验：{diagnostic}。请从原图重新给出合法 PatchProposal JSON。"},
            ])
            continue

        lock_viols = check_lock_violations(proposal, locked_fields, base_level=broken_level)
        struct_errs = validate_patch_placement(broken_level, proposal)
        patched_level, diffs = apply_patch(broken_level, proposal) if not struct_errs else (broken_level, [])

        t0 = time.perf_counter()
        report = verify_level(
            patched_level,
            predicates,
            patch=proposal,
            lock_violations=lock_viols,
            structural_errors=struct_errs,
            base_level=broken_level,
            max_nodes=max_nodes,
        )
        verify_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        rounds.append(RoundLog(round_idx=r, proposal=proposal, diffs=diffs, report=report, verify_ms=verify_ms))

        if report.overall_passed:
            return RepairOutput(
                success=True,
                baseline_report=baseline,
                rounds=rounds,
                final_level=patched_level,
                rejected_outputs=rejected_outputs,
            )

        cur_ops_json = json.dumps([op.model_dump(exclude_none=True) for op in proposal.operations], sort_keys=True)
        repeated = cur_ops_json == prev_ops_json
        prev_ops_json = cur_ops_json

        failed_feedback = [
            pr.model_dump(exclude_none=True) for pr in report.predicate_results if not pr.passed
        ]
        instruction = "请基于上述确定性反例重新提出完整补丁（基于原始坏关卡），不可累积上一轮错误修改。"
        if repeated:
            instruction = "警告：你本轮提出了与上一轮完全相同的操作！请必须改变坐标、操作类型或数值，禁止重复。"

        messages.append({"role": "assistant", "content": json.dumps(proposal.model_dump(exclude_none=True), ensure_ascii=False)})
        messages.append(
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "verifier_verdict": "REJECTED",
                        "overall_status": report.overall_status,
                        "structural_errors": struct_errs,
                        "failed_predicates": failed_feedback,
                        "instruction": instruction,
                    },
                    ensure_ascii=False,
                ),
            }
        )

    if allow_fallback:
        candidates = candidate_repairs(broken_level, predicates, hints, max_nodes)
        if candidates:
            response = client.chat.completions.create(
                model=model,
                temperature=0,
                **model_options(CandidateChoice),
                messages=[
                    {"role": "system", "content": '选择最贴合策划意图的候选。仅返回 {"candidate": 候选编号}，编号从 1 开始。'},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "intent": user_intent,
                                "candidates": [
                                    {"candidate": i, "operations": patch.model_dump(exclude_none=True)["operations"]}
                                    for i, (patch, _, _, _) in enumerate(candidates, 1)
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
            )
            try:
                choice = CandidateChoice.model_validate(extract_json(response.choices[0].message.content or "")).candidate
                if not 1 <= choice <= len(candidates):
                    raise ValueError("候选编号不在范围内")
            except (ValueError, ValidationError) as error:
                rejected_outputs.append({"round_idx": max_rounds + 1, "diagnostic": str(error)[:500]})
            else:
                patch, level, diff, report = candidates[choice - 1]
                rounds.append(
                    RoundLog(
                        round_idx=max_rounds + 1,
                        proposal=patch,
                        diffs=diff,
                        report=report,
                        verify_ms=0.0,
                        source="model_selected_verified_candidate",
                    )
                )
                return RepairOutput(
                    success=True,
                    baseline_report=baseline,
                    rounds=rounds,
                    final_level=level,
                    rejected_outputs=rejected_outputs,
                )

    return RepairOutput(
        success=False,
        baseline_report=baseline,
        rounds=rounds,
        final_level=None,
        rejected_outputs=rejected_outputs,
    )
