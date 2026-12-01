"""Bounded topology diagnosis. Only the full verifier can accept a repair."""

from heapq import heappop, heappush
from itertools import count

from core.engine import DIRS, GridEngine
from core.patcher import check_lock_violations
from core.schema import Level, PatchProposal, Predicate


def topology_diagnosis(level: Level, predicates: list[Predicate], *, node_limit: int = 3500) -> dict:
    """Find a low-edit witness in a relaxation of doors, walls and energy."""
    ordered = next((p.sequence for p in predicates if p.type == "ordered_pass"), [])
    engine = GridEngine(level, sequence=ordered)
    locks = [field for p in predicates if p.type == "locked_fields" for field in p.paths]
    positional = [lock for p in predicates if p.type == "locked_fields" for lock in p.constraint_locks]
    budget = min([p.budget for p in predicates if p.type == "max_edit_cost"] or [6])
    start, goal = level.rules.start, level.rules.goal
    occupied = {(e.x, e.y) for e in level.entities}
    keys = {(e.x, e.y): e.key_id for e in engine.keys}
    existing_ids = {e.id for e in level.entities}

    def allowed(op):
        return not check_lock_violations(PatchProposal(rationale="topology", operations=[op]),
                                         locks, level, constraints=positional)

    def metric(cell):
        return abs(cell[0] - goal[0]) + abs(cell[1] - goal[1])

    def stage(cell, previous):
        return previous + int(previous < len(ordered) and ordered[previous] in engine.cell_all_zones.get(cell, ()))

    # States carry the visited key types, current ordered stage and distinct
    # blocking cells already encountered. Waypoint order matches GridEngine.
    serial = count()
    first = (start, frozenset([keys[start]]) if start in keys else frozenset(),
             stage(start, 0), frozenset())
    queue = [(0, metric(start), next(serial), first, (), (start,))]
    depth = {first: 0}
    found = []
    expanded = 0
    while queue and expanded < node_limit and len(found) < 5:
        _, _, _, state, actions, cells = heappop(queue)
        if depth[state] != len(actions):
            continue
        expanded += 1
        cell, inventory, ordinal, edits = state
        if cell == goal:
            if ordinal == len(ordered):
                found.append((actions, cells, edits))
            continue
        if len(actions) >= level.rules.max_steps:
            continue
        for action, (dx, dy) in DIRS.items():
            target = cell[0] + dx, cell[1] + dy
            if not (0 <= target[0] < level.width and 0 <= target[1] < level.height):
                continue
            tile = engine.tile_map.get(target)
            next_edits = edits
            if tile and (tile.type == "wall" or tile.type == "one_way" and tile.allow_dir != action):
                next_edits |= {("wall" if tile.type == "wall" else "one_way", target)}
            door = engine.door_at.get(target)
            supplied = any(kind == "key:" + door for kind, _ in next_edits) if door else False
            if door and door not in inventory and not supplied:
                next_edits |= {("key:" + door, target)}
            if len(next_edits) > budget:
                continue
            next_state = (target, inventory | {keys[target]} if target in keys else inventory,
                          stage(target, ordinal), next_edits)
            steps = len(actions) + 1
            if steps >= depth.get(next_state, steps + 1):
                continue
            depth[next_state] = steps
            heappush(queue, (len(next_edits), steps + metric(target), next(serial),
                            next_state, (*actions, action), (*cells, target)))

    paths = []
    edit_sets = []
    for actions, cells, edits in found:
        facts = []
        choices = []
        spent = engine.initial_state().energy
        collected = set()
        energy_break = None
        free = []
        for index, (action, cell) in enumerate(zip(actions, cells[1:]), 1):
            x, y = cell
            tile = engine.tile_map.get(cell)
            if (("wall", cell) in edits or ("one_way", cell) in edits) and not any(f["at"] == cell for f in facts):
                kind = tile.type
                op = dict(op="set_tile", x=x, y=y, tile_type="floor", move_cost=tile.move_cost)
                legal = allowed(op)
                facts.append(dict(at=cell, from_cell=cells[index - 1], required_direction=action, blocker=kind,
                                  actual_direction=tile.allow_dir, editable=legal))
                choices.append((f"{kind}@{x},{y}", [[op]] if legal else []))
            for kind, where in sorted(edits):
                if where != cell or not kind.startswith("key:"):
                    continue
                key_id = kind[4:]
                existing = [entity.id for entity in engine.keys if entity.key_id == key_id]
                slots = [pos for pos in dict.fromkeys(cells[1:index])
                         if pos not in occupied and pos not in {start, goal}]
                new_id = next(f"route_key_{i}" for i in range(len(existing_ids) + 1)
                              if f"route_key_{i}" not in existing_ids)
                alternatives = [dict(op="move_entity", entity_id=id_, to_x=pos[0], to_y=pos[1])
                                for id_ in existing for pos in slots]
                if not existing:
                    alternatives = [dict(op="add_entity", entity=dict(id=new_id, type="key", key_id=key_id,
                                      x=pos[0], y=pos[1])) for pos in slots]
                alternatives = [[op] for op in alternatives if allowed(op)]
                facts.append(dict(at=cell, from_cell=cells[index - 1], blocker="locked_door",
                                  missing_key_type=key_id, existing_key_ids=existing, spaces_before_door=slots[:6]))
                choices.append((f"key:{key_id}@{x},{y}", alternatives[:6]))
            cost = tile.move_cost if tile and tile.move_cost is not None else level.rules.base_move_cost
            if energy_break is None and spent < cost:
                energy_break = dict(at=cell, from_cell=cells[index - 1], energy_before=spent,
                                    cost=cost, empty_reachable_cells=free[:6], reached_before_failure=cells[1:index])
            if energy_break is None:
                spent -= cost
                if cell in engine.pickup_at and cell not in collected:
                    collected.add(cell)
                    spent = min(level.rules.max_energy, spent + (engine.pickup_at[cell][1].amount or 0))
                if cell not in occupied and cell not in {start, goal}:
                    free.append(cell)
        if energy_break:
            needed = sum((engine.tile_map[pos].move_cost
                          if pos in engine.tile_map and engine.tile_map[pos].move_cost is not None
                          else level.rules.base_move_cost) for pos in cells[1:])
            energy_break["conservative_supply_amount"] = min(needed, level.rules.max_energy)
            new_id = next(f"route_supply_{i}" for i in range(len(existing_ids) + 1)
                          if f"route_supply_{i}" not in existing_ids)
            def supply(cell):
                return dict(op="add_entity", entity=dict(id=new_id, type="energy_pack", x=cell[0], y=cell[1],
                            amount=energy_break["conservative_supply_amount"]))

            alternatives = [[supply(cell)] for cell in free if allowed(supply(cell))]
            relocation = []
            if not alternatives:
                for idx, cell in enumerate(cells[1:-1], 1):
                    if cell not in energy_break["reached_before_failure"] or cell not in keys:
                        continue
                    key = next(item for item in engine.keys if (item.x, item.y) == cell)
                    door_index = next((j for j in range(idx + 1, len(cells))
                                       if engine.door_at.get(cells[j]) == key.key_id), len(cells) - 1)
                    for dest in dict.fromkeys(cells[idx + 1:door_index]):
                        if dest in occupied or dest in {start, goal}:
                            continue
                        move = dict(op="move_entity", entity_id=key.id, to_x=dest[0], to_y=dest[1])
                        pack = supply(cell)
                        combined = PatchProposal(rationale="Keep the key before its door", operations=[move, pack])
                        if not check_lock_violations(combined, locks, level, constraints=positional):
                            alternatives.append([move, pack])
                            relocation.append({"key_id": key.key_id, "entity_id": key.id, "current_cell": cell,
                                               "later_empty_cell_before_door": dest})
            if relocation:
                energy_break["reachable_cell_blocked_by_key"] = relocation[:4]
            choices.append(("early_energy", alternatives[:6]))
        paths.append(dict(steps=len(actions), cells=cells, blocking_segments=facts, energy_break=energy_break))
        edit_sets.append(choices)
    return {"relaxed_witnesses": paths, "expanded": expanded,
            "search_exhausted": not queue, "edit_budget": budget, "requirements": edit_sets}


def solve_local_requirements(diagnosis: dict):
    """Solve local repair constraints; return proposals and route-local UNSAT cores."""
    try:
        from z3 import Bool, BoolVal, Context, Implies, Not, Or, PbLe, PbEq, Solver, is_true, sat, unsat
    except ImportError:
        return [], [], False
    context = Context()
    proposals = []
    unsat_cores = []
    for requirements in diagnosis["requirements"]:
        solver = Solver(ctx=context)
        solver.set(timeout=750)
        atoms = []
        groups = []
        weighted = []
        for index, (label, options) in enumerate(requirements):
            enabled = Bool(f"required_{index}", ctx=context)
            options = [(Bool(f"edit_{index}_{j}", ctx=context), ops) for j, ops in enumerate(options)]
            groups.append((enabled, label))
            atoms.extend(options)
            weighted.extend((symbol, sum(2 if op["op"] == "set_rule" else 1 for op in ops))
                            for symbol, ops in options)
            solver.add(Implies(enabled, PbEq([(symbol, 1) for symbol, _ in options], 1) if options else BoolVal(False, ctx=context)))
        if weighted:
            solver.add(PbLe(weighted, diagnosis["edit_budget"]))
        assumptions = [symbol for symbol, _ in groups]
        for attempt in range(8):
            result = solver.check(*assumptions)
            if result == sat:
                assignment = solver.model()
                selected = [(symbol, ops) for symbol, ops in atoms if is_true(assignment.eval(symbol))]
                if not selected:
                    break
                proposals.append([op for _, operations in selected for op in operations])
                solver.add(Or(*(Not(symbol) for symbol, _ in selected)))
            elif result == unsat:
                if attempt == 0:
                    core = list(solver.unsat_core())
                    for symbol in list(core):
                        reduced = [item for item in core if not item.eq(symbol)]
                        if solver.check(*reduced) == unsat:
                            core = reduced
                    unsat_cores.append([label for item, label in groups if any(item.eq(symbol) for symbol in core)])
                break
            else:
                break
    return proposals, unsat_cores, True
