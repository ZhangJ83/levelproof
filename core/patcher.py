# === core/patcher.py ===
from __future__ import annotations
from copy import deepcopy
from core.schema import Level, PatchOp, PatchProposal, Tile


def _op_touched_paths(op: PatchOp) -> list[str]:
    if op.op == "set_tile" and op.x is not None and op.y is not None:
        base = f"tiles[{op.x},{op.y}]"
        return [base, f"{base}.type", f"{base}.move_cost", f"{base}.allow_dir"]
    if op.op == "set_tile_cost" and op.x is not None and op.y is not None:
        return [f"tiles[{op.x},{op.y}].move_cost"]
    if op.op == "set_rule" and op.field:
        return [f"rules.{op.field}"]
    if op.op in ("remove_entity", "move_entity") and op.entity_id:
        return [f"entities[{op.entity_id}]"]
    if op.op == "add_entity" and op.entity:
        return [f"entities[{op.entity.id}]"]
    return []


def check_lock_violations(patch: PatchProposal, locked_fields: list[str]) -> list[str]:
    violations: list[str] = []
    for op in patch.operations:
        for touched in _op_touched_paths(op):
            for lock in locked_fields:
                if touched == lock or touched.startswith(lock + ".") or lock.startswith(touched + "."):
                    violations.append(f"{op.op} 触碰了 {lock}")
    return violations


def apply_patch(level: Level, patch: PatchProposal) -> tuple[Level, list[dict]]:
    new_lvl = deepcopy(level)
    tile_idx = {(t.x, t.y): t for t in new_lvl.tiles}
    diffs: list[dict] = []

    for op in patch.operations:
        if op.op == "set_tile" and op.x is not None and op.y is not None and op.tile_type:
            t = Tile(x=op.x, y=op.y, type=op.tile_type, move_cost=op.move_cost, allow_dir=op.allow_dir)
            tile_idx[(op.x, op.y)] = t
            diffs.append({"op": op.op, "at": [op.x, op.y], "after": t.model_dump()})

        elif op.op == "set_tile_cost" and op.x is not None and op.y is not None and op.move_cost is not None:
            t = tile_idx.get((op.x, op.y), Tile(x=op.x, y=op.y))
            before = t.move_cost
            t.move_cost = op.move_cost
            tile_idx[(op.x, op.y)] = t
            diffs.append({"op": op.op, "at": [op.x, op.y], "before": before, "after": op.move_cost})

        elif op.op == "add_entity" and op.entity:
            new_lvl.entities = [e for e in new_lvl.entities if e.id != op.entity.id] + [op.entity]
            diffs.append({"op": op.op, "at": [op.entity.x, op.entity.y], "after": op.entity.model_dump()})

        elif op.op == "remove_entity" and op.entity_id:
            new_lvl.entities = [e for e in new_lvl.entities if e.id != op.entity_id]
            diffs.append({"op": op.op, "entity_id": op.entity_id})

        elif op.op == "move_entity" and op.entity_id and op.to_x is not None and op.to_y is not None:
            for e in new_lvl.entities:
                if e.id == op.entity_id:
                    before = [e.x, e.y]
                    e.x, e.y = op.to_x, op.to_y
                    diffs.append({"op": op.op, "entity_id": e.id, "before": before, "after": [e.x, e.y]})

        elif op.op == "set_rule" and op.field and op.value is not None:
            before = getattr(new_lvl.rules, op.field)
            setattr(new_lvl.rules, op.field, op.value)
            diffs.append({"op": op.op, "field": op.field, "before": before, "after": op.value})

    new_lvl.tiles = list(tile_idx.values())
    return new_lvl, diffs
