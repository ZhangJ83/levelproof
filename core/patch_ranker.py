"""Compare verified patches within the explicitly evaluated candidate set."""
from __future__ import annotations

from collections import defaultdict, deque

from core.engine import CanonicalState, DIRS, GridEngine
from core.patcher import level_sha256
from core.schema import Level, PatchProposal, Predicate, SearchResult, SearchStatus
from core.verifier import Coord, Edge, bfs_search


def zone_witnesses(level: Level, max_nodes: int) -> dict[str, SearchResult]:
    return {zone: bfs_search(level, required_zones=[zone], max_nodes=max_nodes) for zone in sorted(level.zones)}


def winning_edges(engine: GridEngine, max_nodes: int) -> set[Edge] | None:
    """Project bounded winning plays onto directed grid edges. None means incomplete."""
    rules = engine.level.rules
    start = engine.initial_state()
    depth = {start: 0}
    queue = deque([start])
    reverse: dict[CanonicalState, list[CanonicalState]] = defaultdict(list)
    goals = []
    expanded = 0
    while queue:
        if expanded >= max_nodes:
            return None
        state = queue.popleft()
        expanded += 1
        if (state.x, state.y) == rules.goal:
            goals.append(state)
            continue
        if depth[state] >= rules.max_steps:
            continue
        for action in DIRS:
            child, _ = engine.step(state, action)
            if child is None:
                continue
            reverse[child].append(state)
            if child not in depth:
                depth[child] = depth[state] + 1
                queue.append(child)

    # All goals are terminal. A shortest prefix and suffix through a transition
    # can be combined because the canonical state captures every game resource.
    remaining = dict.fromkeys(goals, 0)
    queue = deque(goals)
    edges: set[Edge] = set()
    while queue:
        child = queue.popleft()
        suffix = remaining[child] + 1
        for state in reverse[child]:
            if depth[state] + suffix > rules.max_steps:
                continue
            edges.add(((state.x, state.y), (child.x, child.y)))
            if state not in remaining:
                remaining[state] = suffix
                queue.append(state)
    return edges


def rank_candidates(base: Level, candidates: list[tuple], predicates: list[Predicate], max_nodes: int) -> list[tuple]:
    if not candidates:
        return []
    previous = zone_witnesses(base, max_nodes)
    previous_goal = bfs_search(base, max_nodes=max_nodes)
    previous_edges = winning_edges(GridEngine(base), max_nodes)
    base_hash = level_sha256(base)
    intended = {zone for pred in predicates for zone in pred.referenced_zones()}
    intended_cells = {cell for zone in intended for cell in base.zones.get(zone, ())}
    ranked = []
    for patch, level, diff, report in candidates:
        if (not report.overall_passed or report.patch_applied != patch or
                report.base_level_sha256 != base_hash or report.patched_level_sha256 != level_sha256(level)):
            continue
        score, details = _rank(base, level, patch, diff, previous, previous_goal, previous_edges, intended, intended_cells, max_nodes)
        ranked.append((score, patch, level, diff, report, details))
    ranked.sort(key=lambda row: row[0])
    result = []
    for _, patch, level, diff, report, details in ranked:
        details["optimality"] = f"BEST_AMONG_CANDIDATES (N={len(ranked)})"
        result.append((patch, level, diff, report.model_copy(update={"blast_radius_summary": details})))
    return result


def route_survives(engine: GridEngine, actions: list[str]) -> bool:
    trace = engine.replay(actions)
    last = trace[-1]
    return (not last["error"] and len(actions) <= engine.level.rules.max_steps
            and (last["x"], last["y"]) == engine.level.rules.goal)


def impact_priority(details: dict) -> tuple[int, ...]:
    goal = details.get("goal_witness", {})
    topology = details.get("winning_topology", {})
    return (
        len(details["unverified_zones"]) + int(bool(goal.get("unverified"))) + int(bool(topology.get("unverified"))),
        len(details["new_unintended_routes_opened"]),
        len(topology.get("new_edges_outside_intended_zones") or ()),
        len(details["broken_legacy_solutions"]) + int(goal.get("legacy_witness_preserved") is False),
        len(topology.get("removed_edges") or ()),
        int(bool(goal.get("shorter_winning_route"))),
        len(details["touched_zones"]),
    )


def _rank(base: Level, level: Level, patch: PatchProposal, diff: list[dict], previous: dict[str, SearchResult],
          previous_goal: SearchResult, previous_edges: set[Edge] | None, intended: set[str],
          intended_cells: set[Coord], max_nodes: int) -> tuple[tuple, dict]:
    current = zone_witnesses(level, max_nodes)
    opened, lost, unverified = [], [], []
    engine = GridEngine(level)
    for zone, old in previous.items():
        new = current[zone]
        if SearchStatus.UNKNOWN in (old.status, new.status):
            unverified.append(zone)
        if old.status == SearchStatus.UNSAT and new.status == SearchStatus.SAT and zone not in intended:
            opened.append(zone)
        if old.status == SearchStatus.SAT and not route_survives(engine, old.actions):
            lost.append(zone)

    current_goal = bfs_search(level, max_nodes=max_nodes)
    baseline_steps = len(previous_goal.actions) if previous_goal.status == SearchStatus.SAT else None
    candidate_steps = len(current_goal.actions) if current_goal.status == SearchStatus.SAT else None
    goal = {
        "baseline_status": previous_goal.status.value, "candidate_status": current_goal.status.value,
        "baseline_steps": baseline_steps, "candidate_steps": candidate_steps,
        "legacy_witness_preserved": route_survives(engine, previous_goal.actions) if baseline_steps is not None else None,
        "shorter_winning_route": candidate_steps < baseline_steps if None not in (candidate_steps, baseline_steps) else None,
        "unverified": SearchStatus.UNKNOWN in (previous_goal.status, current_goal.status),
    }

    current_edges = winning_edges(engine, max_nodes) if previous_edges is not None else None
    if previous_edges is None or current_edges is None:
        topology = {"unverified": True, "new_edges_outside_intended_zones": None, "removed_edges": None}
    else:
        topology = {
            "unverified": False,
            "new_edges_outside_intended_zones": sorted(edge for edge in current_edges - previous_edges
                                                       if intended_cells.isdisjoint(edge)),
            "removed_edges": sorted(previous_edges - current_edges),
        }

    changed_cells = {tuple(item["at"]) for item in diff if item.get("at") is not None}
    changed_cells.update(tuple(item["before"]) for item in diff if item["op"] == "move_entity")
    zones_touched = sorted(zone for zone, coords in base.zones.items() if changed_cells.intersection(coords))
    edit_cost = sum(op.edit_cost for op in patch.operations)
    global_edits = [item for item in diff if item["op"] == "set_rule"]
    relative_change = sum(abs(item["after"] - item["before"]) / max(1, abs(item["before"])) for item in global_edits)
    details = {
        "new_unintended_routes_opened": opened,
        "broken_legacy_solutions": lost,
        "touched_zones": zones_touched,
        "unverified_zones": unverified,
        "goal_witness": goal,
        "winning_topology": topology,
        "operation_count": len(patch.operations),
        "edit_cost": edit_cost,
        "global_rule_edits": len(global_edits),
        "coverage": "Bounded directed edges on winning plays, shortest goal witness, and one recorded witness per named zone",
    }
    score = (*impact_priority(details), len(patch.operations), edit_cost, relative_change, len(global_edits))
    return score, details
