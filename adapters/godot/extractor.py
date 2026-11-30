"""Read the explicitly supported single-script Godot scene profile."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from core.schema import Entity, Level, Tile

GAME_SCRIPT_SHA256 = "251c40a3a8435c89c81229314aaececdb07ab7460359f1201ad94c55deb5d618"
ROOT = re.compile(r'\[node name="[A-Za-z0-9_]+" type="Node2D"\]')
MARKER = re.compile(r'\[node name="([A-Za-z0-9_]+)" type="Node" parent="\."\]')
SCENE_HEADER = '[gd_scene load_steps=2 format=3]'
SCRIPT = '[ext_resource type="Script" path="res://game.gd" id="1"]'


class ScopeInsufficient(ValueError):
    def __init__(self, reason: str):
        super().__init__(f"SCOPE_INSUFFICIENT: {reason}")


def file_hash(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def resource_path(project: Path, resource: str) -> Path:
    if not resource.startswith("res://"):
        raise ScopeInsufficient("expected a res:// path")
    path = (project / resource.removeprefix("res://")).resolve()
    if not path.is_relative_to(project.resolve()):
        raise ScopeInsufficient("resource lies outside the project")
    return path


def extract_scene(project: Path, scene: str) -> tuple[Level, dict[str, str]]:
    script = project / "game.gd"
    if not script.is_file() or sha256(script.read_text(encoding='utf-8-sig').encode('utf-8')).hexdigest() != GAME_SCRIPT_SHA256:
        raise ScopeInsufficient("game.gd is outside the verified adapter profile")
    path = resource_path(project, scene)
    contents = path.read_text(encoding="utf-8-sig").splitlines()
    lines = [line.strip() for line in contents if line.strip() and not line.lstrip().startswith(";")]
    if len(lines) < 5 or lines[:2] != [SCENE_HEADER, SCRIPT] or not ROOT.fullmatch(lines[2]) or lines[3] != 'script = ExtResource("1")':
        raise ScopeInsufficient("unsupported scene root, custom script, resource or instancing")
    if not lines[4].startswith("metadata/lp_rules = "):
        raise ScopeInsufficient("missing rules resource")
    settings_path = resource_path(project, json.loads(lines[4].split(" = ", 1)[1]))
    settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))

    markers: list[tuple[str, dict]] = []
    for line in lines[5:]:
        match = MARKER.fullmatch(line)
        if match:
            markers.append((match[1], {}))
        elif line.startswith("metadata/lp_") and " = " in line and markers:
            key, value = line.removeprefix("metadata/lp_").split(" = ", 1)
            if key in markers[-1][1]:
                raise ScopeInsufficient(f"duplicate marker property {key}")
            markers[-1][1][key] = json.loads(value)
        else:
            raise ScopeInsufficient(f"unmodelled scene entry: {line}")

    tiles, entities, zones = [], [], {}
    ids: set[str] = set()
    valid_metadata = {
        "lp_tile": {"type", "cost", "dir"},
        "lp_entity": {"type", "amount", "key"},
        "lp_zone": {"zone"},
    }
    for name, values in markers:
        group = values.pop("group", None)
        marker_id = values.pop("id", None)
        if not isinstance(marker_id, str) or not marker_id or marker_id in ids:
            raise ScopeInsufficient(f"{name} requires a unique stable lp_id")
        ids.add(marker_id)
        x, y = values.pop("x", None), values.pop("y", None)
        extras = valid_metadata.get(group)
        if (extras is None or values.keys() - extras or type(x) is not int or type(y) is not int
                or not (0 <= x < settings["width"] and 0 <= y < settings["height"])):
            raise ScopeInsufficient(f"unsupported metadata on {name}")
        if group == "lp_tile":
            tile = Tile(x=x, y=y, type=values["type"], move_cost=values.get("cost"), allow_dir=values.get("dir"))
            if (tile.type == "one_way" and tile.allow_dir is None) or (tile.move_cost is not None and tile.move_cost < 0):
                raise ScopeInsufficient(f"invalid tile {name}")
            tiles.append(tile)
        elif group == "lp_entity":
            entity = Entity(id=marker_id, x=x, y=y, type=values["type"], amount=values.get("amount"), key_id=values.get("key"))
            if (entity.type in {"key", "door"} and not entity.key_id) or (entity.type == "energy_pack" and (entity.amount or 0) <= 0):
                raise ScopeInsufficient(f"invalid entity {name}")
            entities.append(entity)
        else:
            zones.setdefault(values["zone"], []).append((x, y))
    level = Level(**settings, tiles=tiles, entities=entities, zones=zones)
    walls = {(tile.x, tile.y) for tile in tiles if tile.type == "wall"}
    if (len({(tile.x, tile.y) for tile in tiles}) != len(tiles)
            or len({(entity.x, entity.y) for entity in entities}) != len(entities)
            or any((entity.x, entity.y) in walls for entity in entities)
            or any(p in walls for p in (level.rules.start, level.rules.goal))
            or any(not (0 <= x < level.width and 0 <= y < level.height) for x, y in (level.rules.start, level.rules.goal))
            or min(level.rules.initial_energy, level.rules.max_energy, level.rules.max_steps, level.rules.base_move_cost) < 0):
        raise ScopeInsufficient("overlapping or invalid game state")
    return level, {"scene_sha256": file_hash(path), "rules_sha256": file_hash(settings_path),
                   "script_sha256": file_hash(script), "rules_resource": "res://" + settings_path.relative_to(project.resolve()).as_posix()}
