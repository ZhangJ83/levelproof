"""Generate the reproducible development partition, never the sealed holdout."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from eval.benchmark_v2.protocol import Manifest


NAMES = ("canal", "orchard", "pylon", "ruins", "forge", "quarry", "reef", "cathedral")


def create_dev(*, include_extension: bool = False) -> Manifest:
    levels, tasks = {}, []
    for index, name in enumerate(NAMES):
        map_id = f"dev-{name}"
        width = index + 6
        start, goal = (0, 2), (width - 1, 2)
        tiles = [{"x": x, "y": y, "type": "wall"}
                 for y in (0, 2, 4) for x in range(width) if (x, y) not in (start, goal)]
        tiles.extend([
            {"x": 2 + index % 2, "y": 1, "type": "bridge", "move_cost": 2 + index % 3},
            {"x": 1 + index % 3, "y": 3, "type": "one_way", "allow_dir": "E"},
        ])
        entities = []
        if index % 2 == 0:
            entities.extend([
                {"id": "card", "type": "key", "x": 0, "y": 3, "key_id": "amber"},
                {"id": "gate", "type": "door", "x": width - 2, "y": 3, "key_id": "amber"},
            ])
        if index % 3 != 0:
            entities.append({"id": "supply", "type": "energy_pack", "x": width - 2, "y": 1, "amount": 3 + index % 2})
        levels[map_id] = {
            "level_id": map_id, "name": name.title(), "width": width, "height": 5,
            "rules": {"start": start, "goal": goal, "initial_energy": 25,
                      "max_energy": 25, "max_steps": width + 2, "base_move_cost": 1},
            "tiles": tiles, "entities": entities,
            "zones": {"upper": [(width // 2, 1)], "lower": [(width // 2, 3)]},
        }

        def exercise(suffix, tags, intent, verdict, spec, edits=None, max_nodes=150_000):
            tasks.append({
                "task_id": f"{map_id}-{suffix}", "map_id": map_id, "tags": tags, "intent": intent,
                "expected_verdict": verdict, "predicates": [{"type": "solvable"}, *spec],
                "mutation": {"rationale": suffix, "operations": edits or []}, "max_nodes": max_nodes,
            })

        exercise("benign", ["benign_tuning_control"], "保留策划调参，上方至少留一条可通关的路线。", "PASS",
                 [{"type": "exists_pass_zone", "zone": "upper"}],
                 [{"op": "set_tile_cost", "x": 2 + index % 2, "y": 1, "move_cost": 3}])
        exercise("bypass", ["bypass_escape"], "所有通关路线都必须经过上方。", "FAIL_INTENT",
                 [{"type": "all_win_pass_zone", "zone": "upper"}])
        exercise("energy", ["compound_lock_energy"] if index % 2 == 0 else ["irreversible_trap"],
                 "即使限制可用能量，也必须还能通关。", "FAIL_DEADLOCK", [],
                 [{"op": "set_rule", "field": "initial_energy", "value": 1}])
        if index < 5:
            exercise("order", ["ordering_violation"], "所有通关路线必须先走上方，再走下方。", "FAIL_INTENT",
                     [{"type": "ordered_pass", "sequence": ["upper", "lower"], "quantifier": "all_winning"}])
        else:
            exercise("budget", ["budget_boundary_unknown"], "确认是否至少有一条通关路线。", "UNKNOWN", [], max_nodes=1)
    if include_extension:
        add_lock_fixtures(levels, tasks)
    return Manifest.model_validate({"split": "dev", "levels": levels, "tasks": tasks})



def add_lock_fixtures(levels: dict, tasks: list) -> None:
    """Small auditable repair cases with explicit locks and one known search frontier."""
    fixtures = (
        ("tile-lock", 5, 1, [{"x": 2, "y": 0, "type": "bridge", "move_cost": 1}], [],
         ["tiles[2,0]"], "保留(2,0)桥面，只在(1,0)加能量补给并恢复通关。", 1),
        ("rule-lock", 4, 1, [], [],
         ["rules.initial_energy"], "初始能量保持1，只在(1,0)放能量补给，让玩家能通关。", 1),
        ("entity-position-lock", 5, 1, [],
         [{"id": "copper_key", "type": "key", "x": 2, "y": 0, "key_id": "copper"},
          {"id": "copper_door", "type": "door", "x": 3, "y": 0, "key_id": "copper"}],
         ["entities[copper_key].pos"], "保持钥匙位置不变，只在(1,0)加能量补给，让玩家可通关。", 1),
        ("three-barriers", 7, 1,
         [{"x": x, "y": 0, "type": "wall"} for x in (2, 3, 4)], [],
         ["rules.max_steps", "tiles[1,0]"], "保持现有步数上限及(1,0)地块不变，重新连通道路使关卡可通关。", 12),
    )
    for name, width, height, tiles, entities, locks, intent, energy in fixtures:
        level_id = f"dev-{name}"
        levels[level_id] = {"level_id": level_id, "name": name, "width": width, "height": height,
            "rules": {"start": (0, 0), "goal": (width - 1, 0), "initial_energy": energy,
                      "max_energy": 12, "max_steps": width - 1},
            "tiles": tiles, "entities": entities, "zones": {}}
        tasks.append({"task_id": level_id, "map_id": level_id,
            "tags": ["irreversible_trap" if name == "three-barriers" else "compound_lock_energy"],
            "intent": intent, "expected_verdict": "FAIL_DEADLOCK",
            "predicates": [{"type": "solvable"}, {"type": "locked_fields", "paths": locks}]})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    path = parser.parse_args().out
    document = create_dev(include_extension=True).model_dump(mode="json")
    for task in document["tasks"]:
        task["tags"].sort()
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
