"""Translate explicit designer protection and approved edits into verifier locks."""
from __future__ import annotations

import re

from core.patcher import normalize_lock_paths
from core.schema import ConstraintLock, Level

PRESERVATION = re.compile(r"(?<![不未])(?:保留|保持|锁定|不得修改|不能修改|不要改动)|\b(?:preserve|keep|lock)\b", re.I)
COORDINATE = re.compile(r"[\[(（]\s*(\d+)\s*[,，]\s*(\d+)\s*[\])）]")
COMPENSATION = re.compile(r"(?:禁(?:止)?|不得|不要|不能|不允许).{0,16}(?:相邻|附近|周围).{0,16}(?:补给|补能|补偿|能量包)")


def approved_change_locks(before: Level, after: Level) -> list[str]:
    if (before.level_id, before.width, before.height) != (after.level_id, after.width, after.height):
        raise ValueError("批准改动的基准必须是同一关卡与尺寸。")
    paths = [
        f"rules.{name}"
        for name, new in after.rules.model_dump().items()
        if new != getattr(before.rules, name)
    ]
    old_tiles = {(tile.x, tile.y): tile for tile in before.tiles}
    new_tiles = {(tile.x, tile.y): tile for tile in after.tiles}
    for x, y in sorted(old_tiles.keys() | new_tiles.keys()):
        previous, current = old_tiles.get((x, y)), new_tiles.get((x, y))
        path = f"tiles[{x},{y}]"
        if previous == current:
            continue
        if previous is None or current is None or previous.type != current.type:
            paths.append(path)
            continue
        paths.extend(f"{path}.{field}" for field in ("move_cost", "allow_dir")
                     if getattr(previous, field) != getattr(current, field))

    old_entities = {entity.id: entity for entity in before.entities}
    new_entities = {entity.id: entity for entity in after.entities}
    paths.extend(f"entities[{entity}]" for entity in sorted(old_entities.keys() | new_entities.keys())
                 if old_entities.get(entity) != new_entities.get(entity))
    if before.zones != after.zones or before.random_seed != after.random_seed:
        raise ValueError("区域或随机种子改动需要单独确认，无法按当前补丁字段表示。")
    return paths


def resolve_protection(
    level: Level, intent: str, locked_fields: list[str], *,
    approved_baseline: Level | None = None,
    positional_locks: list[ConstraintLock] | None = None,
) -> tuple[list[str], list[ConstraintLock]]:
    paths, errors = normalize_lock_paths(locked_fields)
    if errors:
        raise ValueError("；".join(errors))
    if approved_baseline is not None:
        paths.extend(approved_change_locks(approved_baseline, level))
    positions = list(positional_locks or [])
    bridges = {(tile.x, tile.y) for tile in level.tiles if tile.type == "bridge"}
    for clause in re.split(r"[。；;.!！?？\n]", intent):
        preservation = PRESERVATION.search(clause)
        protected = clause[preservation.end():] if preservation else ""
        if re.search(r"步数上限|最大步数|\b(?:max(?:imum)? steps|step limit)\b", protected, re.I):
            paths.append("rules.max_steps")
        if re.search(r"初始(?:能量|电量|体力)|\b(?:initial|starting) energy\b", protected, re.I):
            paths.append("rules.initial_energy")

        bridge_requested = bool(re.search(r"桥格(?:的)?(?:耗能|消耗)|(?:过桥|桥面)(?:的)?耗能|\bbridge (?:move |energy )?cost\b",
                                          protected, re.I))
        no_compensation = bool(COMPENSATION.search(clause))
        if not bridge_requested and not no_compensation:
            continue
        coords = {tuple(map(int, match)) for match in COORDINATE.findall(clause)}
        locked_coords = {tuple(map(int, match)) for path in paths for match in COORDINATE.findall(path)
                         if path.startswith("tiles[")}
        if not coords:
            candidates = bridges if bridge_requested else (locked_coords or bridges)
            coords = (candidates & locked_coords) or candidates
        if len(coords) != 1:
            options = "、".join(f"tiles[{x},{y}]" for x, y in sorted(coords)) or "地块坐标，例如 (2,1)"
            raise ValueError(f"请确认要保护的地块：{options}。请提供明确坐标。")
        x, y = next(iter(coords))
        if not (0 <= x < level.width and 0 <= y < level.height):
            raise ValueError(f"请确认要保护的地块：({x},{y}) 不在关卡内。")
        if bridge_requested:
            cell = f"tiles[{x},{y}]"
            if not any(path == cell or path.startswith(cell + ".") for path in paths):
                paths.append(cell)
        if no_compensation:
            positions.append(ConstraintLock(type="no_compensate_adjacent", x=x, y=y))
    unique = {(item.type, item.x, item.y, item.radius): item for item in positions}
    return list(dict.fromkeys(paths)), list(unique.values())
