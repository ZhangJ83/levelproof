from __future__ import annotations

from itertools import zip_longest

from core.engine import GridEngine
from core.schema import Level


def expected_trace(level: Level, actions: list[str]) -> list[dict]:
    trace = GridEngine(level).replay(actions)
    doors = set()
    door_at = {(item.x, item.y): item.id for item in level.entities if item.type == "door"}
    result = []
    for row in trace:
        pos = row["x"], row["y"]
        if not row["error"] and pos in door_at:
            doors.add(door_at[pos])
        result.append(dict(step=row["step"], action=row.get("action"), pos=list(pos), energy=row["energy"],
                           keys=sorted(row["keys"]), pickups=sorted(row["pickups"]), opened_doors=sorted(doors),
                           goal_reached=pos == level.rules.goal, blocked_reason=row["error"]))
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
