"""Generate unlabeled candidate inputs for independent blind benchmark reviewers."""
from __future__ import annotations

import argparse
from collections import deque
from pathlib import Path
from random import Random
import secrets

from core.patcher import level_sha256
from core.schema import Level
from eval.benchmark_v2.annotation import ReviewCorpus, sha, write_new

DIRECTIONS = ((1, 0), (0, 1), (-1, 0), (0, -1))
DIRECTION_NAMES = {(1, 0): "E", (0, 1): "S", (-1, 0): "W", (0, -1): "N"}
KINDS = ("ordering_violation", "irreversible_trap", "compound_lock_energy", "benign_tuning_control")


def neighbors(cell: tuple[int, int], cells: set[tuple[int, int]], stride: int = 1) -> list[tuple[int, int]]:
    x, y = cell
    return [(x + dx * stride, y + dy * stride) for dx, dy in DIRECTIONS if (x + dx * stride, y + dy * stride) in cells]


def maze(rng: Random, width: int, height: int) -> set[tuple[int, int]]:
    rooms = {(x, y) for y in range(1, height - 1, 2) for x in range(1, width - 1, 2)}
    start = min(rooms)
    opened, stack = {start}, [start]
    unvisited = rooms - opened
    while stack:
        cell = stack[-1]
        choices = neighbors(cell, unvisited, stride=2)
        if not choices:
            stack.pop()
            continue
        following = rng.choice(choices)
        unvisited.remove(following)
        opened.add(following)
        opened.add(((cell[0] + following[0]) // 2, (cell[1] + following[1]) // 2))
        stack.append(following)
    return opened


def distances(start, cells):
    previous = {start: None}
    queue = deque([start])
    while queue:
        point = queue.popleft()
        for following in neighbors(point, cells):
            if following not in previous:
                previous[following] = point
                queue.append(following)
    return previous


def route(previous, goal):
    points = []
    point = goal
    while point is not None:
        points.append(point)
        point = previous[point]
    return points[::-1]


def projection(cell, previous, positions):
    while cell not in positions:
        cell = previous[cell]
    return positions[cell]


def playable_shortcuts(start, goal, opened, path, primary, candidates):
    original_distance = len(path) - 1
    arrow_from, arrow = path[primary - 2:primary]
    gate = path[primary]
    requirements = [(path[3], path[5]), (path[-6], path[-4])]
    for wall in candidates:
        reachable = distances(start, (opened | {wall}) - {gate})
        if goal not in reachable:
            continue
        shortcut = route(reachable, goal)
        if len(shortcut) - 1 > original_distance + 8:
            continue
        visited = {cell: step for step, cell in enumerate(shortcut)}
        if arrow in visited and shortcut[visited[arrow] - 1] != arrow_from:
            continue
        if any(door in visited and visited.get(key, len(shortcut)) > visited[door] for key, door in requirements):
            continue
        yield wall


def generate_map(rng: Random, index: int):
    width, height = 13 + 2 * (index % 5), 11 + 2 * (index % 4)
    for _ in range(100):
        opened = maze(rng, width, height)
        start = rng.choice(sorted(opened))
        previous = distances(start, opened)
        goal = max(sorted(opened), key=lambda cell: len(route(previous, cell)))
        path = route(previous, goal)
        if len(path) < 17 or len(path) > 150:
            continue
        primary = len(path) // 2
        positions = {cell: i for i, cell in enumerate(path)}
        bridges = []
        for x in range(1, width - 1):
            for y in range(1, height - 1):
                point = x, y
                if point in opened:
                    continue
                ends = neighbors(point, opened)
                if len(ends) != 2:
                    continue
                left, right = sorted(projection(end, previous, positions) for end in ends)
                if left < primary < right:
                    bridges.append(point)
        bridges = list(playable_shortcuts(start, goal, opened, path, primary, bridges))
        side = sorted(opened - positions.keys())
        leaves = [cell for cell in side if len(neighbors(cell, opened)) == 1]
        if len(bridges) >= 2 and leaves:
            break
    else:
        raise RuntimeError(f"Could not construct candidate map {index}")

    rng.shuffle(bridges)
    gate = path[primary]
    a, b = path[primary - 2], path[primary - 1]
    reverse_direction = DIRECTION_NAMES[a[0] - b[0], a[1] - b[1]]
    original_direction = DIRECTION_NAMES[b[0] - a[0], b[1] - a[1]]
    amount = len(path) + 8
    identifier = f"review-map-{index + 1:02}"
    walls = [{"x": x, "y": y, "type": "wall"} for y in range(height) for x in range(width) if (x, y) not in opened]
    walls.append({"x": b[0], "y": b[1], "type": "one_way", "allow_dir": original_direction})
    entities = [
        {"id": tag, "type": kind, "x": cell[0], "y": cell[1], **payload}
        for tag, kind, cell, payload in (
            ("amber_key", "key", path[3], {"key_id": "amber"}),
            ("amber_door", "door", path[5], {"key_id": "amber"}),
            ("jade_key", "key", path[-6], {"key_id": "jade"}),
            ("jade_door", "door", path[-4], {"key_id": "jade"}),
            ("cache", "energy_pack", path[-3], {"amount": 8}),
        )
    ]
    level = Level.model_validate({
        "level_id": identifier, "name": f"机关试题 {index+1:02}", "width": width, "height": height,
        "random_seed": rng.randrange(2**32), "rules": {
            "start": start, "goal": goal, "initial_energy": amount, "max_energy": amount + 12, "max_steps": len(path) + 20,
        }, "tiles": walls, "entities": entities,
        "zones": {"amber_checkpoint": [path[4]], "mid_checkpoint": [gate], "exit_checkpoint": [path[-5]]},
    })

    bridge_a, bridge_b = bridges[:2]
    leaf = rng.choice(leaves)
    variants = {
        "bypass_escape": ("关卡应可通关，且所有通关路线都必须进入 mid_checkpoint。",
                          [{"op": "set_tile", "x": bridge_a[0], "y": bridge_a[1], "tile_type": "floor"}]),
        "ordering_violation": ("关卡应可通关，且玩家必须先经过 mid_checkpoint，再经过 exit_checkpoint。",
                               [{"op": "set_tile", "x": bridge_b[0], "y": bridge_b[1], "tile_type": "floor"}]),
        "irreversible_trap": ("保留这次单向机关改动，玩家至少有一条合法的通关路线。",
                              [{"op": "set_tile", "x": b[0], "y": b[1], "tile_type": "one_way", "allow_dir": reverse_direction}]),
        "compound_lock_energy": ("保留当前初始能量和中段格耗能，关卡仍应可通关，且至少有一条通关路线经过 mid_checkpoint。",
                                 [{"op": "set_rule", "field": "initial_energy", "value": len(path) // 2},
                                  {"op": "set_tile_cost", "x": gate[0], "y": gate[1], "move_cost": 3 + index % 5}]),
        "benign_tuning_control": ("保留这次地块耗能调整，仍须存在合法通关路线。",
                                  [{"op": "set_tile_cost", "x": leaf[0], "y": leaf[1], "move_cost": 2 + index % 4}]),
    }
    # Geometry-only lower bound. The budget case cannot reach the end in this many expansions.
    minimum_moves = len(route(distances(start, opened | {bridge_a}), goal)) - 1
    return level, variants, minimum_moves


def create_corpus(seed: int) -> ReviewCorpus:
    rng = Random(seed)
    levels, tasks = {}, []
    for index in range(20):
        level, variants, minimum_moves = generate_map(rng, index)
        levels[level.level_id] = level
        kinds = ["bypass_escape", *(kind for i, kind in enumerate(KINDS) if i != index % len(KINDS))]
        rng.shuffle(kinds)
        for number, kind in enumerate(kinds, 1):
            intent, operations = variants[kind]
            if kind == "irreversible_trap":
                point = operations[0]
                intent += f" 锁定单向格 ({point['x']},{point['y']}) 的方向。"
            if kind == "compound_lock_energy":
                point = operations[1]
                intent += f" 锁定格 ({point['x']},{point['y']}) 的移动耗能和初始能量。"
            if kind == "benign_tuning_control":
                point = operations[0]
                intent += f" 锁定格 ({point['x']},{point['y']}) 的移动耗能。"
            bounded = kind == "bypass_escape" and index < 12
            tasks.append({
                "task_id": f"{level.level_id}-{number}", "map_id": level.level_id,
                "tags": [kind] + (["budget_boundary_unknown"] if bounded else []), "intent": intent,
                "mutation": {"rationale": "待标注的控制改动",
                             "base_level_sha256": level_sha256(level), "operations": operations},
                "max_nodes": minimum_moves - 1 if bounded else 150_000,
            })
    return ReviewCorpus(levels=levels, tasks=tasks)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, help="Optional fixture seed; omit for privately generated review sets")
    args = parser.parse_args()
    corpus = create_corpus(args.seed if args.seed is not None else secrets.randbits(128))
    write_new(args.out, corpus.model_dump(mode="json"))
    print(f"{len(corpus.levels)} maps, {len(corpus.tasks)} unlabeled tasks, SHA-256 {sha(args.out.read_bytes())}")


if __name__ == "__main__":
    main()

