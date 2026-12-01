from __future__ import annotations
from collections import deque
from collections.abc import Iterator
from itertools import islice
import json
import time
from typing import Literal
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from agent.intent_compiler import compile_intent_to_predicates
from agent.llm_client import build_llm_client, extract_json, model_options, response_model_id
from core.engine import DIRS, GridEngine
from core.patcher import apply_patch, check_lock_violations, level_sha256, validate_patch_placement
from core.patch_ranker import rank_candidates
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


class ModelRequest(BaseModel):
    elapsed_ms: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    transport_error: str | None = None
    response_model: str | None = None
    raw_content: str | None = Field(default=None, exclude=True)
    response_schema: str = "PatchProposal"


class RepairOutput(BaseModel):
    model_config = ConfigDict(protected_namespaces=('model_validate', 'model_dump'))

    success: bool
    baseline_report: ReproBundle
    rounds: list[RoundLog]
    final_level: Level | None = None
    rejected_outputs: list[dict] = Field(default_factory=list)
    model_requests: list[ModelRequest] = Field(default_factory=list)
    candidate_search_ms: float = 0.0
    transport_error: str | None = None


def _reachable_obstacle_hints(level: Level, max_nodes: int) -> dict:
    """Find walls and one-way gates adjacent to reachable states for obstacle-deadlock guidance."""
    engine = GridEngine(level)
    init = engine.initial_state()
    seen = {init}
    queue = deque([(init, 0)])
    expanded = 0
    reachable_coords = {(init.x, init.y)}
    blocking_walls: set[tuple[int, int]] = set()
    blocking_one_ways: dict[tuple[int, int], str] = {}

    while queue:
        if expanded >= max_nodes:
            return {"status": "UNKNOWN", "expanded_nodes": expanded, "max_nodes": max_nodes}
        st, depth = queue.popleft()
        expanded += 1
        if depth >= level.rules.max_steps or (st.x, st.y) == level.rules.goal:
            continue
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
                queue.append((nxt, depth + 1))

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
        "status": "COMPLETE",
        "expanded_nodes": expanded,
        "max_nodes": max_nodes,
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
    probe_engine = GridEngine(probe)
    budget = min(max_nodes, 8000)
    obstacles = None
    diagnostics = []
    for predicate in predicates:
        if predicate.type in {"solvable", "ordered_pass", "joint_pass_zones"}:
            queries = [(predicate.referenced_zones() if predicate.type == "joint_pass_zones" else [], set(), predicate.sequence)]
        elif predicate.type in {"must_pass_zone", "exists_pass_zone", "all_win_pass_zone", "only_pass_zone"} and predicate.zone:
            queries = [([predicate.zone], set(), [])]
        elif predicate.type == "require_distinct_routes" and predicate.zone_a and predicate.zone_b:
            queries = [([predicate.zone_a], {predicate.zone_b}, []), ([predicate.zone_b], {predicate.zone_a}, [])]
        else:
            continue
        for zones, forbidden, sequence in queries:
            exclusive = predicate.type in {"only_pass_zone", "all_win_pass_zone"}
            preferred = set(level.zones) - set(zones) if exclusive else forbidden
            route = bfs_search(probe, zones, preferred, max_nodes=budget, sequence=sequence)
            expanded = route.expanded_nodes
            searches = 1
            if route.status != SearchStatus.SAT and preferred != forbidden:
                route = bfs_search(probe, zones, forbidden, max_nodes=budget, sequence=sequence)
                expanded += route.expanded_nodes
                searches += 1
            name = " → ".join(sequence) if sequence else ", ".join(zones) or "goal"
            item: dict = {"zone": name, "status_at_max_energy": route.status.value,
                          "search_budget": {"expanded_nodes": expanded, "max_nodes": budget * searches}}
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
                # For this fixed trace, a higher starting energy cannot disable a move.
                lower = min(level.rules.initial_energy, probe.rules.max_energy)
                upper = probe.rules.max_energy
                while lower < upper:
                    probe.rules.initial_energy = (lower + upper) // 2
                    if probe_engine.replay(route.actions)[-1]["error"] is None:
                        upper = probe.rules.initial_energy
                    else:
                        lower = probe.rules.initial_energy + 1
                item["minimum_start_energy_for_this_route"] = lower
                item["energy_deficit"] = max(0, lower - level.rules.initial_energy)
                probe.rules.initial_energy = probe.rules.max_energy
            elif route.status == SearchStatus.UNSAT:
                if obstacles is None:
                    obstacles = _reachable_obstacle_hints(level, budget)
                item["obstacle_analysis"] = obstacles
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


def _order_key_moves(probe: Level, sequence: list[str], max_nodes: int) -> Iterator[dict]:
    """Use a door-free diagnostic to locate an existing key blocking an ordered route."""
    doors = {(entity.x, entity.y): entity for entity in probe.entities if entity.type == "door"}
    if not doors:
        return
    relaxed = probe.model_copy(update={"entities": [item for item in probe.entities if item.type != "door"]})
    route = bfs_search(relaxed, sequence=sequence, max_nodes=max_nodes)
    if route.status != SearchStatus.SAT:
        return
    stopped = GridEngine(probe).replay(route.actions)[-1]
    if not (stopped["error"] or "").startswith("locked_door("):
        return
    index = stopped["step"]
    door = doors[route.coords[index]]
    keys = [entity for entity in probe.entities if entity.type == "key" and entity.key_id == door.key_id]
    if len(keys) != 1:
        return
    occupied = {(entity.x, entity.y) for entity in probe.entities}
    cells = dict.fromkeys(route.coords[1:index])
    for x, y in islice((cell for cell in cells if cell not in occupied and cell != probe.rules.start), 3):
        yield {"op": "move_entity", "entity_id": keys[0].id, "to_x": x, "to_y": y}


def _order_repair_alternatives(level: Level, predicate: Predicate, openings: list[dict],
                               max_nodes: int) -> Iterator[list[dict]]:
    """Try a connector and then block counterexamples off a known compliant route."""
    protected = {level.rules.start, level.rules.goal}
    protected.update(cell for zone in predicate.sequence for cell in level.zones.get(zone, ()))
    max_probes = 120
    for opening in [[]] + [[op] for op in openings[:40]]:
        if max_probes == 0:
            return
        probe, _ = apply_patch(level, PatchProposal(rationale="probe ordered route", operations=opening))
        probe.rules.max_steps += 2
        witness = bfs_search(probe, sequence=predicate.sequence, max_nodes=max_nodes)
        seeds = [(opening, probe, witness)]
        if witness.status == SearchStatus.UNSAT:
            seeds.clear()
            for move in _order_key_moves(probe, predicate.sequence, max_nodes):
                moved, _ = apply_patch(probe, PatchProposal(rationale="probe key position", operations=[move]))
                witness = bfs_search(moved, sequence=predicate.sequence, max_nodes=max_nodes)
                seeds.append(([*opening, move], moved, witness))
        for seed, preview, witness in seeds:
            if witness.status != SearchStatus.SAT:
                continue
            if len(witness.actions) > level.rules.max_steps:
                seed = [*seed, {"op": "set_rule", "field": "max_steps", "value": len(witness.actions)}]
            excluded = protected | set(witness.coords) | {(entity.x, entity.y) for entity in preview.entities}
            queue = deque([(seed, frozenset())])
            visited = {frozenset()}
            while queue and max_probes > 0:
                ops, cuts = queue.popleft()
                max_probes -= 1
                edited, _ = apply_patch(level, PatchProposal(rationale="probe counterexample", operations=ops))
                escape = bfs_search(edited, sequence=predicate.sequence, find_counterexample=True, max_nodes=max_nodes)
                if escape.status == SearchStatus.UNSAT and ops:
                    yield ops
                if escape.status != SearchStatus.SAT or len(cuts) >= 2:
                    continue
                for x, y in dict.fromkeys(escape.coords[1:-1]):
                    if (x, y) in excluded:
                        continue
                    next_cuts = cuts | {(x, y)}
                    if next_cuts not in visited:
                        visited.add(next_cuts)
                        queue.append(([*ops, {"op": "set_tile", "x": x, "y": y, "tile_type": "wall"}], next_cuts))


def candidate_repairs(
    level: Level,
    predicates: list[Predicate],
    hints: list[dict],
    max_nodes: int,
    *,
    telemetry: dict[str, int] | None = None,
):
    """Bounded verified-candidate search used only as optional fallback after CEGIS rounds."""
    locked = [p for predicate in predicates if predicate.type == "locked_fields" for p in predicate.paths]
    constraints = [lock for pred in predicates if pred.type == "locked_fields" for lock in pred.constraint_locks]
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

    # Counterexamples identify candidate cells where a local edit can close a forbidden route.
    baseline = verify_level(level, predicates, max_nodes=min(max_nodes, 8000))
    bypass_cells = {
        cell for verdict in baseline.predicate_results if verdict.evidence_kind == "BYPASS_COUNTEREXAMPLE"
        for cell in verdict.escape_coords[1:-1]
    } - existing - wall_coords
    close_bypass = [
        {"op": "set_tile", "x": x, "y": y, "tile_type": "wall"}
        for x, y in sorted(bypass_cells)[:16]
    ]
    alternatives: list[list[dict]] = [[op] for op in (close_bypass + supplies_a + tile_edits + settings)]
    for i, op_a in enumerate(supplies_a):
        ax, ay = op_a["entity"]["x"], op_a["entity"]["y"]
        for op_b in supplies_b[i + 1:]:
            if (op_b["entity"]["x"], op_b["entity"]["y"]) != (ax, ay):
                alternatives.append([op_a, op_b])
    alternatives.extend([[setting, op_a] for setting in settings for op_a in supplies_a])

    accepted = []
    base_hash = level_sha256(level)
    def verify_operations(ops):
        patch = PatchProposal(rationale="在已验证的候选中按影响范围排序", operations=ops, base_level_sha256=base_hash)
        if validate_patch_placement(level, patch):
            return
        if telemetry is not None:
            telemetry["structural_candidates"] = telemetry.get("structural_candidates", 0) + 1
        if check_lock_violations(patch, locked, base_level=level, constraints=constraints):
            if telemetry is not None:
                telemetry["lock_conflicts"] = telemetry.get("lock_conflicts", 0) + 1
            return
        edited, diff = apply_patch(level, patch)
        report = verify_level(edited, predicates, patch=patch, base_level=level, max_nodes=min(max_nodes, 8000))
        if report.overall_passed:
            accepted.append((patch, edited, diff, report))

    for ops in alternatives[:300]:
        verify_operations(ops)
    ordered = next((row.predicate for row in baseline.predicate_results
                    if row.predicate.type == "ordered_pass" and row.evidence_kind == "BYPASS_COUNTEREXAMPLE"), None)
    if not accepted and ordered is not None:
        for ops in islice(_order_repair_alternatives(level, ordered, tile_edits, min(max_nodes, 8000)), 40):
            verify_operations(ops)
    if not accepted:
        required_zone = next((row for row in baseline.predicate_results
                              if row.predicate.type in {"all_win_pass_zone", "only_pass_zone"}
                              and row.evidence_kind == "BYPASS_COUNTEREXAMPLE"), None)
        if required_zone is not None:
            zone_cells = set(level.zones.get(required_zone.predicate.zone, []))
            targets = [cell for cell in required_zone.escape_coords[1:-1]
                       if cell not in existing and cell not in wall_coords][:16]
            key_ids = sorted({item.key_id for item in level.entities
                              if item.type == "key" and item.key_id and (item.x, item.y) in zone_cells})
            for key_id in key_ids[:4]:
                doors = [item for item in level.entities if item.type == "door" and item.key_id == key_id]
                if doors:
                    for door in doors[:4]:
                        for x, y in targets:
                            verify_operations([{"op": "move_entity", "entity_id": door.id, "to_x": x, "to_y": y}])
                else:
                    door_id = unique_id("repair_route_door")
                    for x, y in targets:
                        verify_operations([{"op": "add_entity", "entity": {
                            "id": door_id, "type": "door", "x": x, "y": y, "key_id": key_id,
                        }}])

        if any(not row.passed and row.predicate.type == "require_distinct_routes"
               for row in baseline.predicate_results):
            directional = [tile for tile in level.tiles if tile.type == "one_way"]
            for tile in directional[:16]:
                for direction in DIRS:
                    if direction != tile.allow_dir:
                        verify_operations([{"op": "set_tile", "x": tile.x, "y": tile.y, "tile_type": "one_way",
                                            "move_cost": tile.move_cost, "allow_dir": direction}])
        blocked = next((row for row in baseline.predicate_results if row.predicate.type == "solvable"
                        and row.terminal_failure_event and row.terminal_failure_event.reason.startswith("locked_door(")), None)
        if blocked is not None:
            door_cell = blocked.terminal_failure_event.to_coord
            door = next((item for item in level.entities if item.type == "door" and (item.x, item.y) == door_cell), None)
            if door and door.key_id:
                matching_keys = [item for item in level.entities if item.type == "key" and item.key_id == door.key_id]
                targets = [cell for cell in dict.fromkeys(blocked.witness_coords[1:])
                           if cell not in existing and cell not in wall_coords and cell != level.rules.goal][:16]
                for key in matching_keys[:4]:
                    for x, y in targets:
                        verify_operations([{"op": "move_entity", "entity_id": key.id, "to_x": x, "to_y": y}])
    return rank_candidates(level, accepted, predicates, min(max_nodes, 8000))



def repair_counterexamples(level: Level, baseline: ReproBundle, hints: list[dict], max_nodes: int) -> list[dict]:
    engine = GridEngine(level)
    limit = min(max_nodes, 3000)
    details = []
    for failure in baseline.predicate_results:
        pred = failure.predicate
        if failure.passed or pred.type not in {"ordered_pass", "all_win_pass_zone", "only_pass_zone"}:
            continue
        trace = failure.escape_coords
        if not trace:
            continue
        zones = pred.sequence if pred.type == "ordered_pass" else [pred.zone]
        wanted = {cell for zone in zones for cell in level.zones.get(zone, ())}
        item = {"predicate": pred.type, "required_order_or_zone": zones,
                "counterexample": trace, "entry_events": [
                    {"step": i, "cell": cell, "zones": sorted(engine.cell_all_zones.get(cell, ()))}
                    for i, cell in enumerate(trace) if cell in wanted
                ]}
        relevant = next((hint for hint in hints if hint["zone"] == " → ".join(zones)), {})
        lawful = relevant.get("path", [])
        if lawful:
            item["lawful_route"] = lawful
            item["lawful_route_energy_deficit"] = relevant.get("energy_deficit", 0)
        occupied = {(entity.x, entity.y) for entity in level.entities}
        item["shortcut_only_cells"] = [
            cell for cell in dict.fromkeys(trace[1:-1])
            if cell not in lawful and cell not in wanted and cell not in occupied
        ][:10]
        item["shortcut_mechanisms"] = [
            {"cell": cell, "entrance": trace[i-1], "direction": engine.tile_map[cell].allow_dir}
            for i, cell in enumerate(trace[1:], 1)
            if cell in engine.tile_map and engine.tile_map[cell].type == "one_way"
        ]
        if pred.type == "ordered_pass" and not lawful and relevant.get("status_at_max_energy") == "UNSAT":
            probe = level.model_copy(deep=True)
            probe.rules.max_steps += 2
            probe.rules.initial_energy = probe.rules.max_energy
            longer = bfs_search(probe, sequence=pred.sequence, max_nodes=limit)
            if longer.status == SearchStatus.SAT:
                item["longer_ordered_route"] = {"steps": len(longer.actions), "coords": longer.coords,
                                                 "original_step_cap": level.rules.max_steps}
                lawful = longer.coords
            else:
                door_free = probe.model_copy(update={"entities": [
                    entity for entity in probe.entities if entity.type != "door"
                ]})
                doors = {(entity.x, entity.y): entity for entity in probe.entities if entity.type == "door"}
                connectors = relevant.get("obstacle_analysis", {}).get("loop_closing_walls", [])
                probes = []
                for connector in connectors[:32]:
                    cell = (connector["x"], connector["y"])
                    if cell in occupied:
                        continue
                    opening = PatchProposal(rationale="connectivity diagnostic",
                        operations=[{"op": "set_tile", "x": cell[0], "y": cell[1], "tile_type": "floor"}])
                    relaxed, _ = apply_patch(door_free, opening)
                    path = bfs_search(relaxed, sequence=pred.sequence, max_nodes=min(limit, 2000))
                    if path.status != SearchStatus.SAT or cell not in path.coords:
                        continue
                    actual, _ = apply_patch(probe, opening)
                    stopped = GridEngine(actual).replay(path.actions)[-1]
                    first_visit = path.coords.index(cell)
                    preview = {"separator": cell, "entry_direction": path.actions[first_visit-1],
                               "steps": len(path.actions), "coords": path.coords,
                               "original_step_cap": level.rules.max_steps}
                    if (stopped["error"] or "").startswith("locked_door"):
                        index = stopped["step"]
                        at = path.coords[index]
                        door = doors[at]
                        preview["door_block"] = {
                            "at": at, "door_id": door.id, "key_id": door.key_id,
                            "key_entities": [{"id": entity.id, "at": (entity.x, entity.y)} for entity in level.entities
                                             if entity.type == "key" and entity.key_id == door.key_id],
                            "free_route_cells_before_door": list(dict.fromkeys(
                                pos for pos in path.coords[1:index] if pos not in occupied and pos != cell
                            ))[:5],
                        }
                    probes.append(preview)
                probes.sort(key=lambda preview: (bool(preview.get("door_block")), preview["steps"]))
                if probes:
                    item["ordered_connector_probes"] = probes[:3]
                    lawful = probes[0]["coords"]
                item["blocked_one_ways"] = relevant.get("obstacle_analysis", {}).get("blocked_one_ways", [])[:8]
        if pred.type == "ordered_pass":
            item["cut_reference_route"] = lawful
            corridors = []
            for zone in dict.fromkeys(pred.sequence):
                shortcut = bfs_search(level, forbidden_zones={zone}, max_nodes=limit)
                if shortcut.status == SearchStatus.SAT:
                    choices = [pos for pos in dict.fromkeys(shortcut.coords[1:-1])
                               if pos not in lawful and pos not in occupied and pos not in wanted]
                    corridors.append({"omits": zone, "path": shortcut.coords, "unshared_cut_cells": choices[:6]})
            item["separate_shortcut_corridors"] = corridors
        details.append(item)
    return details



def _ordered_edit_choices(level: Level, detail: dict, predicates: list[Predicate]) -> dict:
    """Translate measured topology into independent edit choices, without validating a full combination."""
    probes = detail.get("ordered_connector_probes") or []
    if not probes:
        return {}
    probe = probes[0]
    x, y = probe["separator"]
    roles = {"connect_passages": [{"op": "set_tile", "x": x, "y": y, "tile_type": "one_way",
                                    "allow_dir": probe["entry_direction"]}]}
    if probe["steps"] > level.rules.max_steps:
        roles["fit_witness_length"] = [{"op": "set_rule", "field": "max_steps", "value": probe["steps"]}]
    door = probe.get("door_block")
    if door:
        roles["make_required_key_reachable"] = [
            {"op": "move_entity", "entity_id": key["id"], "to_x": x, "to_y": y}
            for key in door["key_entities"] for x, y in door["free_route_cells_before_door"][:2]
        ]
    for corridor in detail["separate_shortcut_corridors"]:
        roles["cut_route_without_" + corridor["omits"]] = [
            {"op": "set_tile", "x": x, "y": y, "tile_type": "wall"}
            for x, y in corridor["unshared_cut_cells"][:2]
        ]
    locks = [path for pred in predicates if pred.type == "locked_fields" for path in pred.paths]
    positional = [lock for pred in predicates if pred.type == "locked_fields" for lock in pred.constraint_locks]
    return {goal: [op for op in options if not check_lock_violations(
        PatchProposal(rationale="diagnostic atom", operations=[op]), locks, level, constraints=positional
    )] for goal, options in roles.items()}


def run_cegis_repair(
    broken_level: Level,
    predicates: list[Predicate],
    user_intent: str,
    max_rounds: int = 3,
    max_nodes: int = 150_000,
    allow_fallback: bool = True,
    *,
    use_feedback: bool = True,
    retain_failed_requests: bool = False,
    capture_responses: bool = False,
) -> RepairOutput:
    base_hash = level_sha256(broken_level)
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
        "- set_tile: x, y, tile_type ('floor'|'wall'|'bridge'|'one_way'|'swamp'), 仅当 tile_type='one_way' 时填写 allow_dir('N'|'S'|'E'|'W')；禁止无变化的重复操作或改动锁定坐标；未锁定的平地可以改墙以切断违规捷径。\n"
        "- set_tile_cost: x, y, move_cost（禁止对 locked_fields 中的坐标调用）\n"
        "- remove_entity: entity_id\n"
        "- move_entity: entity_id, to_x, to_y\n"
        "- set_rule: field('initial_energy'|'max_steps'), value（注意 set_rule 代价为 2，其余操作代价为 1）\n"
        "物理规则：四邻接，N=(0,-1)、E=(1,0)。坐标从零开始。进入 one_way 只允许指定移动方向，离开不受限制。先检查墙、目标格单向标记及目标格门是否已经持有同 key_id 的钥匙，再扣目标格费用，最后拾取一次性物品。默认费用是 rules.base_move_cost。先到终点即结束且受 max_steps 限制。\n"
        "修复策略（严格遵守）：\n"
        "1. operations 只包含需要新增或修改的操作，不要把本就存在且已锁定的格子/实体再写进 operations！严禁触碰 locked_fields，总代价不超过 max_edit_cost。\n"
        "2. 若某条路径在 route_diagnostics 中显示 energy_deficit > 0，直接在该路径的 candidate_pickup_cells 中选一个空格放置 amount = energy_deficit 的 energy_pack（无需 set_tile）。\n"
        "3. 若存在 require_distinct_routes(zone_a, zone_b)，需保证两条路径各自独立满足（如分别为每条缺能路线在各自的 candidate_pickup_cells 放置 energy_pack）。\n"
        "4. 若存在 only_pass_zone(zone)，切勿提高 initial_energy 导致旁路/桥路逃逸，也不要封堵 locked_fields 里的格子，仅在目标路线定点补给或打通对应密道。\n"
        "5. 若某路线 status_at_max_energy=UNSAT 且给出 obstacle_analysis.loop_closing_walls，优先用 set_tile 将其中 in_zones 包含目标区域的墙体改为 floor（或对应方向的 one_way）。\n"
        "6. 对 all_win_pass_zone：找出绕过目标区的路，保留合法路径并切断绕路。可把违规分支的空地变成墙，或让分支需要目标区已有的钥匙。\n"
        "7. 对 ordered_pass：同时保证存在正确顺序的路线，以及不存在错误顺序的通关路线。若诊断给出 ordered_connector_probes，优先选择一个 connector；按 entry_direction 设单向，若带 door_block，把该钥匙移到给出的门前空格；若 steps 超出原步数且规则未锁，调整 max_steps。分别处理 separate_shortcut_corridors，按证据封闭每个独立违规分支的空格，勿封合法路线使用的格。将必要操作合为一个补丁，不要重复写现有墙或原规则值。\n"
        "8. 若验证器打回，必须依据 failed_predicates 实质性修改（例如删掉违规的 set_tile、增加不足的 amount、或改开目标区域的墙），禁止重复相同操作。仅输出 JSON。"
    )

    hints = route_diagnostics(broken_level, predicates, max_nodes) if use_feedback or allow_fallback else []
    counterexamples = repair_counterexamples(broken_level, baseline, hints, max_nodes) if use_feedback else []
    ordered = next((item for item in counterexamples if item.get("ordered_connector_probes")), None)
    ordered_choices = _ordered_edit_choices(broken_level, ordered, predicates) if ordered else {}
    menu = {}
    menu_by_id = {}
    for index, (role, operations) in enumerate(ordered_choices.items(), 1):
        options = []
        for i, operation in enumerate(operations, 1):
            option_id = f"E{index}.{i}"
            menu_by_id[option_id] = operation
            options.append({"id": option_id, **operation})
        if options:
            menu[role] = options
    response_schema = PatchProposal
    if menu:
        # Each field is an independent choice. Only the complete model output is verified.
        response_schema = create_model(
            "OrderedEditSelection", __config__=ConfigDict(extra="forbid"),
            **{role: (Literal[tuple(option["id"] for option in options)], ...) for role, options in menu.items()},
        )
        sys_prompt = (
            "Choose one listed option ID for each role. Return a JSON object with the exact role names as keys "
            "and an ID from that role as its value. Every role is required. No comments or arrays. "
            "Your combined choices are checked on the original map. If rejected, revise at least one selectable role."
        )
    general_context = {
        "ascii_grid": _ascii_map(broken_level),
        "level": broken_level.model_dump(exclude_none=True, exclude={"tiles"}),
        "non_floor_tile_rules": [
            tile.model_dump(exclude_none=True) for tile in broken_level.tiles if tile.type != "wall"
        ],
        "route_diagnostics": hints if use_feedback else [],
    }
    context = {
        "edit_choices": menu,
        "order": ordered["required_order_or_zone"] if ordered else [],
        "required_route": ordered["cut_reference_route"] if ordered else [],
    } if menu else general_context
    messages = [
        {"role": "system", "content": sys_prompt},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "intent": user_intent,
                    "locked_fields": locked_fields,
                    "predicates": [p.model_dump(exclude_none=True) for p in predicates],
                    **context,
                    "structured_counterexamples": counterexamples if not menu else [
                        {"predicate": ordered["predicate"], "counterexample": ordered["counterexample"],
                         "shortcut_only_cells": ordered["shortcut_only_cells"]}
                    ],
                    "baseline_failure": [
                        p.model_dump(exclude_defaults=True) for p in baseline.predicate_results
                        if use_feedback and not menu and not p.passed
                    ],
                },
                ensure_ascii=False,
            ),
        },
    ]

    rounds: list[RoundLog] = []
    rejected_outputs: list[dict] = []
    model_requests: list[ModelRequest] = []
    prev_ops_json: str | None = None
    temps = (0.2, 0.45, 0.7)

    for r in range(1, max_rounds + 1):
        temp = temps[min(r - 1, len(temps) - 1)]
        request_start = time.perf_counter()
        try:
            resp = client.chat.completions.create(
                model=model,
                temperature=temp,
                **model_options(response_schema),
                messages=messages,
            )
        except OpenAIError as error:
            if not retain_failed_requests:
                raise
            reason = type(error).__name__
            model_requests.append(ModelRequest(elapsed_ms=(time.perf_counter() - request_start) * 1000,
                                               transport_error=reason))
            return RepairOutput(success=False, baseline_report=baseline, rounds=rounds,
                                rejected_outputs=rejected_outputs, model_requests=model_requests,
                                transport_error=reason)
        raw = resp.choices[0].message.content or "{}"
        usage = getattr(resp, "usage", None)
        model_requests.append(ModelRequest(
            elapsed_ms=(time.perf_counter() - request_start) * 1000,
            prompt_tokens=getattr(usage, "prompt_tokens", None), completion_tokens=getattr(usage, "completion_tokens", None),
            response_model=response_model_id(resp), raw_content=raw if capture_responses else None,
            response_schema=response_schema.__name__,
        ))
        try:
            decoded = extract_json(raw)
            if menu:
                selected = response_schema.model_validate(decoded).model_dump()
                proposal = PatchProposal(rationale="Model selected spatial edits for ordered route",
                                         operations=[menu_by_id[selected[role]] for role in menu])
            else:
                proposal = PatchProposal.model_validate(decoded)
            if proposal.base_level_sha256 is None:
                proposal = proposal.model_copy(update={"base_level_sha256": base_hash})
        except (ValueError, ValidationError) as error:
            diagnostic = str(error)[:500]
            rejected_outputs.append({"round_idx": r, "diagnostic": diagnostic})
            if use_feedback:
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
            model_identity={"provider": "openai-compatible", "model": model, "temperature": temp, "prompt_version": "repair-2.2"},
        )
        verify_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        rounds.append(RoundLog(round_idx=r, proposal=proposal, diffs=diffs, report=report, verify_ms=verify_ms))

        if report.overall_passed:
            report = rank_candidates(broken_level, [(proposal, patched_level, diffs, report)], predicates,
                                     min(max_nodes, 8000))[0][3]
            rounds[-1].report = report
            return RepairOutput(
                success=True,
                baseline_report=baseline,
                rounds=rounds,
                final_level=patched_level,
                rejected_outputs=rejected_outputs, model_requests=model_requests,
            )

        if not use_feedback:
            continue

        cur_ops_json = json.dumps([op.model_dump(exclude_none=True) for op in proposal.operations], sort_keys=True)
        repeated = cur_ops_json == prev_ops_json
        prev_ops_json = cur_ops_json

        failed_feedback = [
            pr.model_dump(exclude_none=True, include={"predicate", "evidence_kind", "escape_coords",
                                                     "terminal_failure_event"} if menu else None)
            for pr in report.predicate_results if not pr.passed
        ]
        instruction = "请基于上述确定性反例重新提出完整补丁（基于原始坏关卡），不可累积上一轮错误修改。"
        if repeated:
            instruction = "警告：你本轮提出了与上一轮完全相同的操作！请必须改变坐标、操作类型或数值，禁止重复。"

        messages.append({"role": "assistant", "content": raw if menu else
                         json.dumps(proposal.model_dump(exclude_none=True), ensure_ascii=False)})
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

    candidate_search_ms = 0.0
    if allow_fallback:
        candidate_start = time.perf_counter()
        candidates = candidate_repairs(broken_level, predicates, hints, max_nodes)
        candidate_search_ms = (time.perf_counter() - candidate_start) * 1000
        if candidates:
            patch, level, diff, report = candidates[0]
            rounds.append(RoundLog(
                round_idx=max_rounds + 1, proposal=patch, diffs=diff, report=report,
                verify_ms=0.0, source="ranked_verified_candidate",
            ))
            return RepairOutput(success=True, baseline_report=baseline, rounds=rounds,
                                final_level=level, rejected_outputs=rejected_outputs, model_requests=model_requests,
                                candidate_search_ms=candidate_search_ms)

    return RepairOutput(
        success=False,
        baseline_report=baseline,
        rounds=rounds,
        final_level=None,
        rejected_outputs=rejected_outputs, model_requests=model_requests,
        candidate_search_ms=candidate_search_ms,
    )
