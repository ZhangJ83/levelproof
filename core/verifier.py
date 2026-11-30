from __future__ import annotations
from collections import deque
from core.engine import CanonicalState, DIRS, GridEngine
from core.patcher import check_lock_violations
from core.schema import (
    Level,
    PatchProposal,
    Predicate,
    PredicateReport,
    ReproBundle,
    SearchResult,
    SearchStatus,
)


def bfs_search(
    level: Level,
    required_zones: list[str] | None = None,
    forbidden_zones: set[str] | None = None,
    max_nodes: int = 150_000,
) -> SearchResult:
    req = required_zones or []
    forb = forbidden_zones or set()
    engine = GridEngine(level, tracked_zones=req)
    target_zmask = (1 << len(req)) - 1

    start_coord = level.rules.start
    if forb and (engine.cell_all_zones.get(start_coord, set()) & forb):
        return SearchResult(
            status=SearchStatus.UNSAT,
            expanded_nodes=0,
            max_nodes=max_nodes,
            diagnostic="起点位于禁止区域内，无合法解。",
        )

    init = engine.initial_state()
    goal = level.rules.goal
    if (init.x, init.y) == goal and (init.zone_mask & target_zmask) == target_zmask:
        return SearchResult(
            status=SearchStatus.SAT,
            expanded_nodes=1,
            max_nodes=max_nodes,
            actions=[],
            coords=[start_coord],
            diagnostic="起点即满足目标条件。",
        )

    parent: dict[CanonicalState, tuple[CanonicalState | None, str | None]] = {init: (None, None)}
    queue: deque[tuple[CanonicalState, int]] = deque([(init, 0)])
    expanded = 0

    # 记录最接近终点的失败阻塞点（优先朝向终点迈步失败的方向）
    best_fail: tuple[int, int, CanonicalState, str, str] | None = None

    def reconstruct(st: CanonicalState) -> tuple[list[str], list[tuple[int, int]]]:
        acts, coords = [], []
        cur: CanonicalState | None = st
        while cur is not None:
            coords.append((cur.x, cur.y))
            prev, act = parent[cur]
            if act is not None:
                acts.append(act)
            cur = prev
        acts.reverse()
        coords.reverse()
        return acts, coords

    while queue:
        if expanded >= max_nodes:
            return SearchResult(
                status=SearchStatus.UNKNOWN,
                expanded_nodes=expanded,
                max_nodes=max_nodes,
                diagnostic=f"搜索节点达到上限 {max_nodes}，无法判定可解性（UNKNOWN）。",
            )
        state, depth = queue.popleft()
        expanded += 1

        if depth >= level.rules.max_steps:
            continue

        for action in DIRS:
            nxt, err = engine.step(state, action, forbidden_zones=forb)
            if nxt is None:
                if err and not err.startswith(("out_of_bounds", "wall", "forbidden_zone")):
                    dx, dy = DIRS[action]
                    next_dist = abs((state.x + dx) - goal[0]) + abs((state.y + dy) - goal[1])
                    dist = abs(state.x - goal[0]) + abs(state.y - goal[1])
                    score = (dist, next_dist)
                    if best_fail is None or score < best_fail[:2]:
                        best_fail = (dist, next_dist, state, err, action)
                continue

            if nxt in parent:
                continue
            parent[nxt] = (state, action)

            if (nxt.x, nxt.y) == goal and (nxt.zone_mask & target_zmask) == target_zmask:
                acts, coords = reconstruct(nxt)
                return SearchResult(
                    status=SearchStatus.SAT,
                    expanded_nodes=expanded,
                    max_nodes=max_nodes,
                    actions=acts,
                    coords=coords,
                    diagnostic=f"找到合法通关轨迹，步数={len(acts)}，剩余能量={nxt.energy}。",
                )
            queue.append((nxt, depth + 1))

    if best_fail is not None:
        _, _, fail_state, reason, failed_action = best_fail
        acts, coords = reconstruct(fail_state)
        return SearchResult(
            status=SearchStatus.UNSAT,
            expanded_nodes=expanded,
            max_nodes=max_nodes,
            actions=acts + [failed_action],
            coords=coords,
            blocked_at=(fail_state.x, fail_state.y),
            diagnostic=f"穷举无解（UNSAT）。最远到达 ({fail_state.x},{fail_state.y})，阻塞原因：{reason}",
        )
    return SearchResult(
        status=SearchStatus.UNSAT,
        expanded_nodes=expanded,
        max_nodes=max_nodes,
        diagnostic="穷举无解（UNSAT）：在步数与规则限制内不存在合法通关路径。",
    )


def _overall_status(reports: list[PredicateReport], structural_errors: list[str]) -> str:
    if any(r.status == SearchStatus.UNKNOWN for r in reports):
        return "UNKNOWN"
    if structural_errors:
        return "FAIL_PATCH_INVALID"
    if all(r.passed for r in reports):
        return "PASS"
    failed_types = {r.predicate.type for r in reports if not r.passed}
    if "locked_fields" in failed_types:
        return "FAIL_LOCK"
    if "max_edit_cost" in failed_types:
        return "FAIL_BUDGET"
    if "solvable" in failed_types:
        return "FAIL_DEADLOCK"
    return "FAIL_INTENT"


def verify_level(
    level: Level,
    predicates: list[Predicate],
    patch: PatchProposal | None = None,
    lock_violations: list[str] | None = None,
    structural_errors: list[str] | None = None,
    base_level: Level | None = None,
    max_nodes: int = 150_000,
) -> ReproBundle:
    reports: list[PredicateReport] = []
    total_expanded = 0
    struct_errs = list(structural_errors or [])

    for pred in predicates:
        if pred.type == "locked_fields":
            viols = check_lock_violations(patch, pred.paths, base_level=base_level) if patch else []
            viols = list(dict.fromkeys(viols + (lock_violations or [])))
            passed = len(viols) == 0
            reports.append(PredicateReport(
                predicate=pred,
                passed=passed,
                status=SearchStatus.SAT if passed else SearchStatus.UNSAT,
                diagnostic="未触碰锁定字段。" if passed else f"非法修改锁定字段：{', '.join(viols)}",
            ))

        elif pred.type == "max_edit_cost":
            cost = sum(op.edit_cost for op in (patch.operations if patch else []))
            budget = pred.budget or 0
            passed = cost <= budget
            reports.append(PredicateReport(
                predicate=pred,
                passed=passed,
                status=SearchStatus.SAT if passed else SearchStatus.UNSAT,
                diagnostic=f"编辑代价 {cost} / 预算 {budget}。",
            ))

        elif pred.type == "solvable":
            if struct_errs:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=f"补丁存在结构冲突：{'；'.join(struct_errs)}",
                ))
                continue
            res = bfs_search(level, max_nodes=max_nodes)
            total_expanded += res.expanded_nodes
            reports.append(PredicateReport(
                predicate=pred,
                passed=res.status == SearchStatus.SAT,
                status=res.status,
                diagnostic=res.diagnostic,
                witness_actions=res.actions,
                witness_coords=res.coords,
            ))

        elif pred.type == "must_pass_zone" and pred.zone:
            if struct_errs:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=f"补丁存在结构冲突：{'；'.join(struct_errs)}",
                ))
                continue
            res = bfs_search(level, required_zones=[pred.zone], max_nodes=max_nodes)
            total_expanded += res.expanded_nodes
            reports.append(PredicateReport(
                predicate=pred,
                passed=res.status == SearchStatus.SAT,
                status=res.status,
                diagnostic=res.diagnostic,
                witness_actions=res.actions,
                witness_coords=res.coords,
            ))

        elif pred.type == "only_pass_zone" and pred.zone:
            if struct_errs:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=f"补丁存在结构冲突：{'；'.join(struct_errs)}",
                ))
                continue
            res_with = bfs_search(level, required_zones=[pred.zone], max_nodes=max_nodes)
            res_without = bfs_search(level, forbidden_zones={pred.zone}, max_nodes=max_nodes)
            total_expanded += res_with.expanded_nodes + res_without.expanded_nodes

            if res_with.status == SearchStatus.UNKNOWN or res_without.status == SearchStatus.UNKNOWN:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNKNOWN,
                    diagnostic=f"验证 {pred.zone} 唯一性时触发节点上限（UNKNOWN），拒绝通过。",
                ))
            elif res_with.status != SearchStatus.SAT:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=f"经由目标区域 {pred.zone} 无解：{res_with.diagnostic}",
                    witness_actions=res_with.actions,
                    witness_coords=res_with.coords,
                ))
            elif res_without.status == SearchStatus.SAT:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=(
                        f"发现绕开 {pred.zone} 的逃逸通关路径（步数={len(res_without.actions)}），"
                        f"坐标序列={res_without.coords}，不满足唯一路线要求。"
                    ),
                    witness_actions=res_with.actions,
                    witness_coords=res_with.coords,
                    escape_actions=res_without.actions,
                    escape_coords=res_without.coords,
                ))
            else:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=True,
                    status=SearchStatus.SAT,
                    diagnostic=f"已证明 {pred.zone} 存在通关解，且穷举排除所有不经过 {pred.zone} 的逃逸路径。",
                    witness_actions=res_with.actions,
                    witness_coords=res_with.coords,
                ))

        elif pred.type == "require_distinct_routes" and pred.zone_a and pred.zone_b:
            if struct_errs:
                reports.append(PredicateReport(
                    predicate=pred,
                    passed=False,
                    status=SearchStatus.UNSAT,
                    diagnostic=f"补丁存在结构冲突：{'；'.join(struct_errs)}",
                ))
                continue
            res_a = bfs_search(level, required_zones=[pred.zone_a], forbidden_zones={pred.zone_b}, max_nodes=max_nodes)
            res_b = bfs_search(level, required_zones=[pred.zone_b], forbidden_zones={pred.zone_a}, max_nodes=max_nodes)
            total_expanded += res_a.expanded_nodes + res_b.expanded_nodes

            if res_a.status == SearchStatus.UNKNOWN or res_b.status == SearchStatus.UNKNOWN:
                status, passed = SearchStatus.UNKNOWN, False
                diag = "双路线独立性搜索触及上限（UNKNOWN）。"
            elif res_a.status == SearchStatus.SAT and res_b.status == SearchStatus.SAT:
                status, passed = SearchStatus.SAT, True
                diag = f"两条独立路线均已验证：{pred.zone_a}({len(res_a.actions)}步) 与 {pred.zone_b}({len(res_b.actions)}步)。"
            else:
                status, passed = SearchStatus.UNSAT, False
                diag = f"{pred.zone_a}={res_a.status.value} ({res_a.diagnostic}) | {pred.zone_b}={res_b.status.value} ({res_b.diagnostic})"

            reports.append(PredicateReport(
                predicate=pred,
                passed=passed,
                status=status,
                diagnostic=diag,
                witness_actions=res_a.actions if res_a.status == SearchStatus.SAT else res_b.actions,
                witness_coords=res_a.coords if res_a.status == SearchStatus.SAT else res_b.coords,
                secondary_actions=res_b.actions if (res_a.status == SearchStatus.SAT and res_b.status == SearchStatus.SAT) else [],
                secondary_coords=res_b.coords if (res_a.status == SearchStatus.SAT and res_b.status == SearchStatus.SAT) else [],
            ))

        else:
            raise ValueError(f"谓词缺少必要参数：{pred.type}")

    engine = GridEngine(level)
    init_st = engine.initial_state()
    overall_passed = (not struct_errs) and all(r.passed for r in reports)
    return ReproBundle(
        level_id=level.level_id,
        random_seed=level.random_seed,
        initial_state=engine.decode_state(init_st),
        search_budget={"max_nodes": max_nodes, "expanded_nodes": total_expanded},
        overall_passed=overall_passed,
        overall_status=_overall_status(reports, struct_errs),
        predicate_results=reports,
    )
