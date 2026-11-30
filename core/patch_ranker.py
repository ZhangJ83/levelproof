"""Compare verified patches within the explicitly evaluated candidate set."""
from __future__ import annotations

from core.engine import GridEngine
from core.schema import Level, PatchProposal, Predicate, ReproBundle, SearchResult, SearchStatus
from core.verifier import bfs_search


def zone_witnesses(level: Level, max_nodes: int) -> dict[str, SearchResult]:
    return {zone: bfs_search(level, required_zones=[zone], max_nodes=max_nodes) for zone in sorted(level.zones)}


def rank_candidates(base: Level, candidates: list[tuple], predicates: list[Predicate], max_nodes: int) -> list[tuple]:
    if not candidates:
        return []
    previous = zone_witnesses(base, max_nodes)
    intended = {zone for pred in predicates for zone in pred.referenced_zones()}
    ranked = []
    for patch, level, diff, report in candidates:
        if not report.overall_passed or report.patch_applied != patch:
            continue
        score, details = _rank(base, level, patch, diff, report, previous, intended, max_nodes)
        ranked.append((score, patch, level, diff, report, details))
    ranked.sort(key=lambda row: row[0])
    result = []
    for _, patch, level, diff, report, details in ranked:
        details["optimality"] = f"BEST_AMONG_CANDIDATES (N={len(ranked)})"
        result.append((patch, level, diff, report.model_copy(update={"blast_radius_summary": details})))
    return result


def _rank(base: Level, level: Level, patch: PatchProposal, diff: list[dict], report: ReproBundle,
          previous: dict[str, SearchResult], intended: set[str], max_nodes: int) -> tuple[tuple, dict]:
    current = zone_witnesses(level, max_nodes)
    opened, lost, unverified = [], [], []
    engine = GridEngine(level)
    for zone, old in previous.items():
        new = current[zone]
        if SearchStatus.UNKNOWN in (old.status, new.status):
            unverified.append(zone)
        if old.status == SearchStatus.UNSAT and new.status == SearchStatus.SAT and zone not in intended:
            opened.append(zone)
        if old.status == SearchStatus.SAT:
            trace = engine.replay(old.actions)
            if (trace[-1]["error"] or len(old.actions) > level.rules.max_steps
                    or (trace[-1]["x"], trace[-1]["y"]) != level.rules.goal):
                lost.append(zone)

    changed_cells = {tuple(item["at"]) for item in diff if item.get("at") is not None}
    changed_cells.update(tuple(item["before"]) for item in diff if item["op"] == "move_entity")
    zones_touched = sorted(zone for zone, coords in base.zones.items() if changed_cells.intersection(coords))
    edit_cost = sum(op.edit_cost for op in patch.operations)
    global_edits = [item for item in diff if item["op"] == "set_rule"]
    relative_change = sum(abs(item["after"] - item["before"]) / max(1, abs(item["before"])) for item in global_edits)
    score = (len(unverified), len(opened), len(lost), len(zones_touched),
             len(patch.operations), edit_cost, relative_change, len(global_edits))
    return score, {
        "new_unintended_routes_opened": opened,
        "broken_legacy_solutions": lost,
        "touched_zones": zones_touched,
        "unverified_zones": unverified,
        "operation_count": len(patch.operations),
        "edit_cost": edit_cost,
        "global_rule_edits": len(global_edits),
        "coverage": "Named-zone reachability and one recorded baseline witness per zone",
    }
