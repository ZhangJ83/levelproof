from __future__ import annotations

from itertools import zip_longest

from core.engine import GridEngine
from core.schema import Level


TRIGGER_TRACE_PROTOCOL = "state+triggers-v1"


def expected_trace(level: Level, actions: list[str], *, include_triggers: bool = True) -> list[dict]:
    engine = GridEngine(level)
    doors, keys, pickups = set(), set(), set()
    door_at = {(item.x, item.y): item.id for item in level.entities if item.type == "door"}
    result = []
    for row in engine.replay(actions):
        pos = row["x"], row["y"]
        fired = []
        if not row["error"]:
            if row["step"]:
                tile = engine.tile_map.get(pos)
                cost = tile.move_cost if tile and tile.move_cost is not None else level.rules.base_move_cost
                fired.append(f"tile_cost:{cost}")
            fired.extend(f"key:{item}" for item in sorted(set(row["keys"]) - keys))
            fired.extend(f"pickup:{item}" for item in sorted(set(row["pickups"]) - pickups))
            if pos in door_at and door_at[pos] not in doors:
                doors.add(door_at[pos])
                fired.append(f"door:{door_at[pos]}")
            fired.extend(f"enter:{zone}" for zone in sorted(engine.cell_all_zones.get(pos, ())))
            if pos == level.rules.goal:
                fired.append("goal_reached")
        keys, pickups = set(row["keys"]), set(row["pickups"])
        snapshot = dict(step=row["step"], action=row.get("action"), pos=list(pos), energy=row["energy"],
                        keys=sorted(keys), pickups=sorted(pickups), opened_doors=sorted(doors),
                        goal_reached=pos == level.rules.goal, blocked_reason=row["error"])
        if include_triggers:
            snapshot["triggers_fired"] = fired
        result.append(snapshot)
    return result


def first_divergence(expected: list[dict], actual: list[dict]) -> dict | None:
    for index, (left, right) in enumerate(zip_longest(expected, actual)):
        if left is None or right is None:
            return {"status": "PARITY_MISMATCH", "step": index, "field": "length",
                    "expected": len(expected), "actual": len(actual)}
        for field, value in left.items():
            if field not in right or right[field] != value:
                return {"status": "PARITY_MISMATCH", "step": index, "field": field,
                        "expected": value, "actual": right.get(field), "action": left["action"]}
    return None
