from __future__ import annotations
from copy import deepcopy
from hashlib import sha256
import json
import re
from core.schema import ConstraintLock, Level, PatchOp, PatchProposal, Tile


def level_sha256(level: Level) -> str:
    encoded = json.dumps(level.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def _op_touched_paths(op: PatchOp) -> list[str]:
    if op.op == "set_tile" and op.x is not None and op.y is not None:
        base = f"tiles[{op.x},{op.y}]"
        return [base, f"{base}.type", f"{base}.move_cost", f"{base}.allow_dir"]
    if op.op == "set_tile_cost" and op.x is not None and op.y is not None:
        return [f"tiles[{op.x},{op.y}].move_cost"]
    if op.op == "set_rule" and op.field:
        return [f"rules.{op.field}"]
    if op.op == "remove_entity" and op.entity_id:
        return [f"entities[{op.entity_id}]"]
    if op.op == "move_entity" and op.entity_id:
        return [f"entities[{op.entity_id}]", f"entities[{op.entity_id}].pos"]
    if op.op == "add_entity" and op.entity:
        return [f"entities[{op.entity.id}]"]
    return []


def _matches_lock(touched: str, lock: str) -> bool:
    return any(touched == lock or touched.startswith(lock + sep) or lock.startswith(touched + sep)
               for sep in (".", "["))


TILE_LOCK = re.compile(r"tiles\s*\[\s*([+-]?[0-9]+)\s*,\s*([+-]?[0-9]+)\s*\](?:\s*\.\s*([A-Za-z_][A-Za-z0-9_]*))?")


def normalize_lock_paths(locked_fields: list[str]) -> tuple[list[str], list[str]]:
    paths, errors = [], []
    for raw in locked_fields:
        path = raw.strip()
        if not path:
            errors.append("锁定字段不能为空。")
            continue
        if re.match(r"tiles\s*\[", path):
            match = TILE_LOCK.fullmatch(path)
            if not match:
                errors.append(f"无效的地块锁定字段：{raw}")
                continue
            x, y, field = match.groups()
            try:
                path = f"tiles[{int(x)},{int(y)}]"
            except ValueError:
                errors.append(f"无效的地块锁定字段：{raw}")
                continue
            if field:
                path += f".{field}"
        paths.append(path)
    return list(dict.fromkeys(paths)), errors


def check_lock_violations(
    patch: PatchProposal,
    locked_fields: list[str],
    base_level: Level | None = None,
    *,
    constraints: list[ConstraintLock] | None = None,
) -> list[str]:
    """Check field locks, entity occupancy and explicit positional constraints."""
    if constraints and base_level is None:
        return ["位置约束需要原始关卡。"]
    entities = {e.id: e for e in base_level.entities} if base_level else {}
    paths, violations = normalize_lock_paths(locked_fields)

    for op in patch.operations:
        touched_paths = _op_touched_paths(op)
        # Resolve the same entity as apply_patch. Only add_entity uses the embedded object.
        entity = None
        if op.op == "add_entity":
            entity = op.entity
        elif op.op in {"move_entity", "remove_entity"}:
            entity = entities.get(op.entity_id)
        origin = dest = None
        if op.op in {"set_tile", "set_tile_cost"} and op.x is not None and op.y is not None:
            dest = op.x, op.y
        if entity is not None:
            if op.op in {"move_entity", "remove_entity"}:
                origin = entity.x, entity.y
            if op.op == "add_entity":
                dest = entity.x, entity.y
            elif op.op == "move_entity" and op.to_x is not None and op.to_y is not None:
                dest = op.to_x, op.to_y
            if dest is not None:
                touched_paths += [f"entities[{e.id}]" for e in entities.values()
                                  if (e.x, e.y) == dest and e.id != entity.id]

        for lock in paths:
            if any(_matches_lock(touched, lock) for touched in touched_paths):
                violations.append(f"{op.op} 触碰了 {lock}")
        for constraint in constraints or []:
            target = constraint.x, constraint.y
            if constraint.type == "immutable_tile_behavior" and target in (origin, dest):
                violations.append(f"{op.op} 触碰了 immutable_tile_behavior{target}")
            if (constraint.type == "no_compensate_adjacent" and entity is not None
                    and entity.type == "energy_pack" and dest is not None
                    and abs(dest[0] - target[0]) + abs(dest[1] - target[1]) <= constraint.radius):
                violations.append(f"{op.op} 触碰了 no_compensate_adjacent{target}")

        if entity is not None:
            if op.op == "remove_entity":
                entities.pop(entity.id, None)
            elif op.op in {"move_entity", "add_entity"} and dest is not None:
                entities[entity.id] = entity.model_copy(update={"x": dest[0], "y": dest[1]})

    return list(dict.fromkeys(violations))


def validate_patch_placement(level: Level, patch: PatchProposal) -> list[str]:
    """Validate coordinate bounds, wall collisions, and entity overlap before applying a patch."""
    if patch.base_level_sha256 and patch.base_level_sha256 != level_sha256(level):
        return ["CONFLICT_STALE_LEVEL"]
    errors: list[str] = []
    tile_idx = {(t.x, t.y): t.model_copy(deep=True) for t in level.tiles}
    entities = {e.id: e.model_copy(deep=True) for e in level.entities}
    occupied = {(e.x, e.y): e.id for e in entities.values()}

    def in_bounds(x: int, y: int) -> bool:
        return 0 <= x < level.width and 0 <= y < level.height

    for op in patch.operations:
        if op.op == "set_tile":
            if op.x is None or op.y is None or not op.tile_type:
                errors.append("set_tile 缺少 x、y 或 tile_type。")
                continue
            if not in_bounds(op.x, op.y):
                errors.append(f"set_tile 坐标 ({op.x},{op.y}) 越界。")
                continue
            if op.tile_type == "wall" and (op.x, op.y) in (level.rules.start, level.rules.goal):
                errors.append(f"禁止将起点或终点 ({op.x},{op.y}) 设为墙体。")
                continue
            if op.tile_type == "wall" and (op.x, op.y) in occupied:
                errors.append(f"坐标 ({op.x},{op.y}) 存在实体 {occupied[(op.x, op.y)]}，不可设为墙体。")
                continue
            if op.move_cost is not None and op.move_cost < 0:
                errors.append(f"set_tile move_cost 不能为负数 ({op.move_cost})。")
                continue
            tile_idx[(op.x, op.y)] = Tile(
                x=op.x, y=op.y, type=op.tile_type, move_cost=op.move_cost, allow_dir=op.allow_dir
            )

        elif op.op == "set_tile_cost":
            if op.x is None or op.y is None or op.move_cost is None:
                errors.append("set_tile_cost 缺少 x、y 或 move_cost。")
                continue
            if not in_bounds(op.x, op.y):
                errors.append(f"set_tile_cost 坐标 ({op.x},{op.y}) 越界。")
                continue
            if op.move_cost < 0:
                errors.append(f"set_tile_cost move_cost 不能为负数 ({op.move_cost})。")
                continue
            t = tile_idx.get((op.x, op.y), Tile(x=op.x, y=op.y))
            if t.type == "wall":
                errors.append(f"墙体 ({op.x},{op.y}) 不支持修改移动耗能。")
                continue
            t.move_cost = op.move_cost
            tile_idx[(op.x, op.y)] = t

        elif op.op == "add_entity":
            if not op.entity:
                errors.append("add_entity 缺少 entity。")
                continue
            ent = op.entity
            if not in_bounds(ent.x, ent.y):
                errors.append(f"add_entity 坐标 ({ent.x},{ent.y}) 越界。")
                continue
            if (ent.x, ent.y) in (level.rules.start, level.rules.goal):
                errors.append(f"禁止在起点或终点 ({ent.x},{ent.y}) 放置实体。")
                continue
            tile = tile_idx.get((ent.x, ent.y))
            if tile and tile.type == "wall":
                errors.append(f"禁止在墙体 ({ent.x},{ent.y}) 上放置实体 {ent.id}。")
                continue
            if ent.id in entities:
                errors.append(f"实体 ID {ent.id} 已存在，不可通过 add_entity 覆盖。")
                continue
            if (ent.x, ent.y) in occupied:
                errors.append(f"坐标 ({ent.x},{ent.y}) 已被实体 {occupied[(ent.x, ent.y)]} 占用。")
                continue
            if ent.type == "energy_pack" and (ent.amount is None or ent.amount <= 0):
                errors.append(f"能量包 {ent.id} 必须指定正整数 amount。")
                continue
            entities[ent.id] = ent.model_copy(deep=True)
            occupied[(ent.x, ent.y)] = ent.id

        elif op.op == "remove_entity":
            if not op.entity_id or op.entity_id not in entities:
                errors.append(f"remove_entity 指定的实体 {op.entity_id} 不存在。")
                continue
            ent = entities.pop(op.entity_id)
            occupied.pop((ent.x, ent.y), None)

        elif op.op == "move_entity":
            if not op.entity_id or op.to_x is None or op.to_y is None:
                errors.append("move_entity 缺少参数。")
                continue
            if op.entity_id not in entities:
                errors.append(f"move_entity 指定的实体 {op.entity_id} 不存在。")
                continue
            if not in_bounds(op.to_x, op.to_y):
                errors.append(f"move_entity 目标坐标 ({op.to_x},{op.to_y}) 越界。")
                continue
            tile = tile_idx.get((op.to_x, op.to_y))
            if tile and tile.type == "wall":
                errors.append(f"禁止将实体移动到墙体 ({op.to_x},{op.to_y})。")
                continue
            if (op.to_x, op.to_y) in occupied and occupied[(op.to_x, op.to_y)] != op.entity_id:
                errors.append(f"目标坐标 ({op.to_x},{op.to_y}) 已被实体 {occupied[(op.to_x, op.to_y)]} 占用。")
                continue
            ent = entities[op.entity_id]
            occupied.pop((ent.x, ent.y), None)
            ent.x, ent.y = op.to_x, op.to_y
            occupied[(ent.x, ent.y)] = ent.id

        elif op.op == "set_rule":
            if not op.field or op.value is None:
                errors.append("set_rule 缺少 field 或 value。")
                continue
            if op.field == "initial_energy" and not (0 <= op.value <= level.rules.max_energy):
                errors.append(f"initial_energy ({op.value}) 超出 [0, {level.rules.max_energy}]。")
            elif op.field == "max_steps" and not (1 <= op.value <= 200):
                errors.append(f"max_steps ({op.value}) 超出 [1, 200]。")

    return list(dict.fromkeys(errors))


def apply_patch(level: Level, patch: PatchProposal) -> tuple[Level, list[dict]]:
    if patch.base_level_sha256 and patch.base_level_sha256 != level_sha256(level):
        raise ValueError("CONFLICT_STALE_LEVEL")
    new_lvl = deepcopy(level)
    tile_idx = {(t.x, t.y): t for t in new_lvl.tiles}
    diffs: list[dict] = []

    for op in patch.operations:
        if op.op == "set_tile" and op.x is not None and op.y is not None and op.tile_type:
            prev = tile_idx.get((op.x, op.y))
            t = Tile(x=op.x, y=op.y, type=op.tile_type, move_cost=op.move_cost, allow_dir=op.allow_dir)
            tile_idx[(op.x, op.y)] = t
            diffs.append({
                "op": op.op,
                "at": [op.x, op.y],
                "before": prev.model_dump() if prev else {"x": op.x, "y": op.y, "type": "floor"},
                "after": t.model_dump(),
            })

        elif op.op == "set_tile_cost" and op.x is not None and op.y is not None and op.move_cost is not None:
            t = tile_idx.get((op.x, op.y), Tile(x=op.x, y=op.y))
            before = t.move_cost
            t.move_cost = op.move_cost
            tile_idx[(op.x, op.y)] = t
            diffs.append({"op": op.op, "at": [op.x, op.y], "before": before, "after": op.move_cost})

        elif op.op == "add_entity" and op.entity:
            new_lvl.entities = [e for e in new_lvl.entities if e.id != op.entity.id] + [op.entity.model_copy(deep=True)]
            diffs.append({"op": op.op, "at": [op.entity.x, op.entity.y], "after": op.entity.model_dump()})

        elif op.op == "remove_entity" and op.entity_id:
            removed = next((e for e in new_lvl.entities if e.id == op.entity_id), None)
            new_lvl.entities = [e for e in new_lvl.entities if e.id != op.entity_id]
            diffs.append({
                "op": op.op,
                "at": [removed.x, removed.y] if removed else None,
                "entity_id": op.entity_id,
            })

        elif op.op == "move_entity" and op.entity_id and op.to_x is not None and op.to_y is not None:
            for e in new_lvl.entities:
                if e.id == op.entity_id:
                    before = [e.x, e.y]
                    e.x, e.y = op.to_x, op.to_y
                    diffs.append({"op": op.op, "at": [e.x, e.y], "entity_id": e.id, "before": before, "after": [e.x, e.y]})

        elif op.op == "set_rule" and op.field and op.value is not None:
            before = getattr(new_lvl.rules, op.field)
            setattr(new_lvl.rules, op.field, op.value)
            diffs.append({"op": op.op, "field": op.field, "before": before, "after": op.value})

    new_lvl.tiles = list(tile_idx.values())
    return new_lvl, diffs
