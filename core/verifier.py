from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from typing import Callable

from core.engine import CanonicalState, DIRS, GridEngine
from core.patcher import apply_patch, check_lock_violations, level_sha256, normalize_lock_paths, validate_patch_placement
from core.schema import (
    FailureEvent, Level, PatchProposal, Predicate, PredicateReport, ReproBundle,
    SearchResult, SearchStatus, PREDICATE_SCHEMA_VERSION, VERIFIER_ENGINE_VERSION,
)

Coord = tuple[int, int]
Edge = tuple[Coord, Coord]


@dataclass(frozen=True)
class SearchNode:
    state: CanonicalState
    depth: int = 0
    edges: frozenset[Edge] = frozenset()

    @property
    def coord(self) -> Coord:
        return self.state.x, self.state.y


def _edge(a: Coord, b: Coord) -> Edge:
    return (a, b) if a <= b else (b, a)


def bfs_search(
    level: Level,
    required_zones: list[str] | None = None,
    forbidden_zones: set[str] | None = None,
    max_nodes: int = 150_000,
    *,
    sequence: list[str] | None = None,
    route_guard: Predicate | None = None,
    find_counterexample: bool = False,
    forbidden_edges: frozenset[Edge] = frozenset(),
    forbidden_supply: int = 0,
    pair_check: Callable[[SearchNode, int], SearchResult] | None = None,
    track_edges: bool = False,
) -> SearchResult:
    zones = list(dict.fromkeys(required_zones or []))
    engine = GridEngine(level, tracked_zones=zones, sequence=sequence)
    target_mask = (1 << len(zones)) - 1
    target_stage = len(sequence or [])
    forbidden = forbidden_zones or set()
    start = SearchNode(engine.initial_state())
    goal = level.rules.goal
    expanded = 0
    parent: dict[SearchNode, tuple[SearchNode, str] | None] = {start: None}
    # The wall-only distance is a lower bound regardless of keys, energy and zones.
    # Keep breadth-first ordering on small maps and on searches that account for
    # alternative routes against a shared node budget.
    informed = level.width * level.height >= 100 and pair_check is None and not track_edges
    distance = {goal: 0}
    if informed:
        walls = {cell for cell, tile in engine.tile_map.items() if tile.type == "wall"}
        frontier = deque([goal])
        while frontier:
            x, y = frontier.popleft()
            for dx, dy in DIRS.values():
                cell = x + dx, y + dy
                if (0 <= cell[0] < level.width and 0 <= cell[1] < level.height
                        and cell not in walls and cell not in distance):
                    distance[cell] = distance[x, y] + 1
                    frontier.append(cell)
    queue = deque([start])
    order = count()
    heap = [(distance.get(start.coord, 0), next(order), start)] if informed else []
    best_failure: tuple[tuple[int, int], SearchNode, str, str, Coord] | None = None

    def path(node: SearchNode) -> tuple[list[str], list[Coord]]:
        actions: list[str] = []
        coords = [node.coord]
        while parent[node] is not None:
            node, action = parent[node]
            actions.append(action)
            coords.append(node.coord)
        return actions[::-1], coords[::-1]

    def result(status: SearchStatus, diagnostic: str, **details) -> SearchResult:
        return SearchResult(status=status, diagnostic=diagnostic, expanded_nodes=expanded,
                            max_nodes=max_nodes, **details)

    if engine.cell_all_zones.get(start.coord, set()) & forbidden or start.state.pickup_mask & forbidden_supply:
        return result(SearchStatus.UNSAT, "起点不满足路线隔离条件。")

    best_depth = {(start.state, 0, start.edges): 0}

    while heap if informed else queue:
        node = heappop(heap)[2] if informed else queue.popleft()
        key = (node.state, node.depth if route_guard else 0, node.edges)
        if node.depth != best_depth[key]:
            continue
        if expanded >= max_nodes:
            return result(SearchStatus.UNKNOWN, f"搜索节点达到上限 {max_nodes}。")
        expanded += 1
        if node.coord == goal:
            matches = node.state.zone_mask == target_mask and node.state.seq_stage == target_stage
            if route_guard:
                matches = matches and (
                    (route_guard.min_steps is None or node.depth >= route_guard.min_steps)
                    and (route_guard.max_steps is None or node.depth <= route_guard.max_steps)
                    and (route_guard.max_remaining_energy is None or node.state.energy <= route_guard.max_remaining_energy)
                )
            if matches != find_counterexample:
                if pair_check:
                    other = pair_check(node, max_nodes - expanded)
                    expanded += other.expanded_nodes
                    if other.status == SearchStatus.UNKNOWN:
                        return result(SearchStatus.UNKNOWN, "双路线隔离检查用尽共享搜索预算。")
                    if other.status != SearchStatus.SAT:
                        continue
                actions, coords = path(node)
                return result(SearchStatus.SAT, f"找到合法通关轨迹，步数={node.depth}，剩余能量={node.state.energy}。",
                              actions=actions, coords=coords)
            # The first visit to the goal ends play, including a nonconforming win.
            continue
        if node.depth >= level.rules.max_steps:
            continue

        for action, (dx, dy) in DIRS.items():
            destination = node.coord[0] + dx, node.coord[1] + dy
            edge = _edge(node.coord, destination)
            if edge in forbidden_edges:
                continue
            state, error = engine.step(node.state, action, forbidden_zones=forbidden)
            if state is None:
                if error and not error.startswith(("out_of_bounds", "wall", "forbidden_zone")):
                    score = (abs(node.coord[0] - goal[0]) + abs(node.coord[1] - goal[1]),
                             abs(destination[0] - goal[0]) + abs(destination[1] - goal[1]))
                    if best_failure is None or score < best_failure[0]:
                        best_failure = score, node, action, error, destination
                continue
            if state.pickup_mask & forbidden_supply:
                continue
            edges = node.edges | {edge} if track_edges else node.edges
            child = SearchNode(state, node.depth + 1, edges)
            key = (state, child.depth if route_guard else 0, edges)
            if best_depth.get(key, child.depth + 1) <= child.depth:
                continue
            best_depth[key] = child.depth
            parent[child] = (node, action)
            if informed:
                heappush(heap, (child.depth + distance.get(child.coord, 0), next(order), child))
            else:
                queue.append(child)

    if best_failure:
        _, node, action, reason, destination = best_failure
        actions, coords = path(node)
        return result(SearchStatus.UNSAT, f"穷举无解。诊断阻塞点 {node.coord}：{reason}",
                      actions=actions, coords=coords, blocked_at=node.coord,
                      terminal_failure_event=FailureEvent(step=len(actions) + 1, from_coord=node.coord,
                                                          attempted_action=action, to_coord=destination, reason=reason))
    return result(SearchStatus.UNSAT, "在步数与规则限制内穷举无满足条件的通关路径。")


def _route_pair(level: Level, pred: Predicate, max_nodes: int) -> tuple[SearchResult, SearchResult | None]:
    first_zone, second_zone = pred.referenced_zones()
    options_a = dict(required_zones=[first_zone], forbidden_zones={second_zone})
    options_b = dict(required_zones=[second_zone], forbidden_zones={first_zone})
    if pred.isolation_mode == "zone_exclusive":
        return bfs_search(level, **options_a, max_nodes=max_nodes), bfs_search(level, **options_b, max_nodes=max_nodes)
    second = None

    def pair_check(node: SearchNode, remaining: int) -> SearchResult:
        nonlocal second
        second = bfs_search(
            level, **options_b, max_nodes=remaining,
            forbidden_edges=node.edges,
            forbidden_supply=node.state.pickup_mask if pred.isolation_mode == "supply_independent" else 0,
        )
        return second

    first = bfs_search(level, **options_a, max_nodes=max_nodes, pair_check=pair_check,
                       track_edges=pred.isolation_mode == "edge_disjoint")
    # The first result already counts the shared search budget spent on route B.
    return first, second.model_copy(update={"expanded_nodes": 0}) if second and first.status == SearchStatus.SAT else None


def _overall_status(reports: list[PredicateReport], errors: list[str]) -> str:
    if any(r.status == SearchStatus.UNKNOWN for r in reports):
        return "UNKNOWN"
    if errors:
        return "CONFLICT_STALE_LEVEL" if "CONFLICT_STALE_LEVEL" in errors else "FAIL_PATCH_INVALID"
    failed_types = {r.predicate.type for r in reports if not r.passed}
    for kind, status in (("locked_fields", "FAIL_LOCK"), ("max_edit_cost", "FAIL_BUDGET"), ("solvable", "FAIL_DEADLOCK")):
        if kind in failed_types:
            return status
    return "FAIL_INTENT" if failed_types else "PASS"


def _path_evidence(pred: Predicate, witness: SearchResult, escape: SearchResult | None = None,
                   secondary: SearchResult | None = None) -> PredicateReport:
    compared = [r for r in (witness, escape, secondary) if r is not None]
    if any(r.status == SearchStatus.UNKNOWN for r in compared):
        return PredicateReport(predicate=pred, passed=False, status=SearchStatus.UNKNOWN,
                               diagnostic="搜索达到节点上限，拒绝通过。", evidence_kind="UNKNOWN_EXHAUSTED")
    bypass = escape is not None and escape.status == SearchStatus.SAT
    blocked = next((r for r in (witness, secondary) if r is not None and r.status == SearchStatus.UNSAT), None)
    passed = blocked is None and not bypass
    diagnostic = witness.diagnostic
    kind = "WIN_WITNESS"
    if bypass:
        diagnostic = f"发现不满足 {pred.type} 的通关反例（{len(escape.actions)} 步）。"
        kind = "BYPASS_COUNTEREXAMPLE"
    elif blocked:
        diagnostic = blocked.diagnostic
        kind = "DEADLOCK_BLOCKED"
    if pred.type == "require_distinct_routes":
        diagnostic = f"{pred.isolation_mode}: {diagnostic}"
    return PredicateReport(
        predicate=pred, passed=passed, status=SearchStatus.SAT if passed else SearchStatus.UNSAT,
        diagnostic=diagnostic, evidence_kind=kind,
        witness_actions=witness.actions, witness_coords=witness.coords,
        secondary_actions=secondary.actions if secondary and secondary.status == SearchStatus.SAT else [],
        secondary_coords=secondary.coords if secondary and secondary.status == SearchStatus.SAT else [],
        escape_actions=escape.actions if bypass else [], escape_coords=escape.coords if bypass else [],
        terminal_failure_event=witness.terminal_failure_event if not bypass else None,
    )


def verify_level(
    level: Level,
    predicates: list[Predicate],
    patch: PatchProposal | None = None,
    lock_violations: list[str] | None = None,
    structural_errors: list[str] | None = None,
    base_level: Level | None = None,
    max_nodes: int = 150_000,
    *,
    build_id: str = "abstract-only",
    model_identity: dict | None = None,
) -> ReproBundle:
    reports: list[PredicateReport] = []
    warnings: list[str] = []
    total_expanded = 0
    errors = list(structural_errors or [])
    base_hash = level_sha256(base_level or level)
    if patch and patch.base_level_sha256 and patch.base_level_sha256 != base_hash:
        errors.append("CONFLICT_STALE_LEVEL")
    if patch and base_level is not None and not errors:
        errors.extend(validate_patch_placement(base_level, patch))
        if not errors and level_sha256(apply_patch(base_level, patch)[0]) != level_sha256(level):
            errors.append("PATCH_RESULT_MISMATCH")

    for pred in predicates:
        missing = set(pred.referenced_zones()) - level.zones.keys()
        if missing:
            raise ValueError(f"谓词 {pred.type} 引用了未知区域：{sorted(missing)}")
        if pred.schema_version == "1.0":
            warnings.append("legacy_existential: must_pass_zone 仅检验存在性，请迁移至明确的 v2 谓词。"
                            if pred.type == "must_pass_zone" else "检测到历史 1.0 谓词。")

        if pred.type in {"locked_fields", "max_edit_cost"}:
            if pred.type == "locked_fields":
                violations = list(lock_violations or [])
                if patch:
                    violations.extend(check_lock_violations(patch, pred.paths, base_level=base_level,
                                                           constraints=pred.constraint_locks))
                else:
                    _, malformed = normalize_lock_paths(pred.paths)
                    violations.extend(malformed)
                passed = not violations
                diagnostic = "未触碰锁定约束。" if passed else f"非法修改锁定约束：{', '.join(dict.fromkeys(violations))}"
            else:
                cost = sum(op.edit_cost for op in patch.operations) if patch else 0
                passed = cost <= pred.budget
                diagnostic = f"编辑代价 {cost} / 预算 {pred.budget}。"
            reports.append(PredicateReport(predicate=pred, passed=passed, diagnostic=diagnostic,
                                           status=SearchStatus.SAT if passed else SearchStatus.UNSAT))
            continue

        if errors:
            reports.append(PredicateReport(predicate=pred, passed=False, status=SearchStatus.UNSAT,
                                           diagnostic="补丁验证失败：" + "、".join(errors)))
            continue

        escape = secondary = None
        if pred.type == "require_distinct_routes":
            witness, secondary = _route_pair(level, pred, max_nodes)
        else:
            checks = dict(required_zones=pred.referenced_zones() if pred.type != "ordered_pass" else [],
                          sequence=pred.sequence, route_guard=pred if pred.type == "route_budget_guard" else None,
                          max_nodes=max_nodes)
            witness = bfs_search(level, **checks)
            if pred.type in {"all_win_pass_zone", "only_pass_zone"}:
                escape = bfs_search(level, forbidden_zones={pred.zone}, max_nodes=max_nodes)
            elif pred.type in {"ordered_pass", "joint_pass_zones", "route_budget_guard"} and pred.quantifier == "all_winning":
                escape = bfs_search(level, **checks, find_counterexample=True)
        total_expanded += sum(r.expanded_nodes for r in (witness, escape, secondary) if r is not None)
        reports.append(_path_evidence(pred, witness, escape, secondary))

    status = _overall_status(reports, errors)
    engine = GridEngine(level)
    return ReproBundle(
        bundle_version="2.0", verifier_engine_version=VERIFIER_ENGINE_VERSION,
        predicate_schema_version=PREDICATE_SCHEMA_VERSION, build_id=build_id, model_identity=model_identity,
        base_level_sha256=base_hash, patched_level_sha256=level_sha256(level),
        patch_applied=patch if status == "PASS" else None, warnings=list(dict.fromkeys(warnings)),
        level_id=level.level_id, random_seed=level.random_seed, initial_state=engine.decode_state(engine.initial_state()),
        search_budget={"max_nodes": max_nodes, "expanded_nodes": total_expanded},
        overall_passed=status == "PASS", overall_status=status, predicate_results=reports,
    )
