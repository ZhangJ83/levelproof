"""Read the explicitly supported single-script Godot scene profile."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from core.schema import Entity, Level, Tile

GAME_SCRIPT_SHA256 = "ccffcf67a1244a3d23099314fd31cbfd918c746470f4a2cfad283c5d88ec0a37"
LEGACY_PILOT_SHA256 = "251c40a3a8435c89c81229314aaececdb07ab7460359f1201ad94c55deb5d618"
LEGACY_RUNTIME_PROFILES = {LEGACY_PILOT_SHA256, "4e4d3b1ee6700d5ab094d89ef5e331ac225b2ad809530f66b5d66164ccce1083"}
ROOT = re.compile(r'\[node name="[A-Za-z0-9_]+" type="Node2D"\]')
MARKER = re.compile(r'\[node name="([A-Za-z0-9_]+)" type="Node" parent="\."\]')
SCENE_HEADER = '[gd_scene load_steps=2 format=3]'
SCRIPT = '[ext_resource type="Script" path="res://game.gd" id="1"]'


class ScopeInsufficient(ValueError):
    def __init__(self, reason: str, locations: list[dict] | None = None):
        super().__init__(f"SCOPE_INSUFFICIENT: {reason}")
        self.locations = locations or []

    def as_report(self) -> dict:
        return {"status": "SCOPE_INSUFFICIENT", "diagnostic": str(self), "unsupported_nodes": self.locations}


def scope_location(resource: str, number: int, code: str, *, node_path: str | None = None,
                   node_type: str | None = None) -> dict:
    return {"resource": resource, "line": number, "code": code, "node_path": node_path, "node_type": node_type}


def check_declarations(scene: str, lines: list[tuple[int, str]]) -> None:
    locations = []
    root_seen = False
    for number, line in lines:
        if line.startswith("[node "):
            first = not root_seen
            root_seen = True
            if (first and ROOT.fullmatch(line)) or (not first and MARKER.fullmatch(line)):
                continue
            attrs = dict(re.findall(r'(?:^|\s)(name|parent|type)="([^"]*)"', line))
            name = attrs.get("name")
            parent = attrs.get("parent")
            node_path = name if parent in (None, ".") or name is None else f"{parent}/{name}"
            code = "UNSUPPORTED_ROOT" if first else "UNSUPPORTED_NODE"
            locations.append(scope_location(scene, number, code, node_path=node_path, node_type=attrs.get("type")))
        elif line.startswith(("[ext_resource", "[sub_resource", "[connection", "[editable")) and line != SCRIPT:
            location = scope_location(scene, number, "UNMODELLED_SCENE_DECLARATION")
            script_ref = re.search(r'type="Script".*?path="([^"]+)"', line)
            if script_ref:
                location["declared_script"] = script_ref[1]
            locations.append(location)
    if locations:
        subjects = ", ".join(dict.fromkeys(item["node_type"] or item["code"] for item in locations))
        raise ScopeInsufficient(f"scene declares nodes or resources outside the verified profile: {subjects}", locations)



def file_hash(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def resource_path(project: Path, resource: str) -> Path:
    if not resource.startswith("res://"):
        raise ScopeInsufficient("expected a res:// path")
    path = (project / resource.removeprefix("res://")).resolve()
    if not path.is_relative_to(project.resolve()):
        raise ScopeInsufficient("resource lies outside the project")
    return path


def suggested_marker_id(scene: str, node_path: str) -> str:
    return "lp-" + sha256(f"{scene}/{node_path}".encode("utf-8")).hexdigest()[:24]


def extract_scene(project: Path, scene: str, *, approved_script_sha256: str | None = None,
                  scene_bytes: bytes | None = None) -> tuple[Level, dict[str, str]]:
    script = resource_path(project, "res://game.gd")
    trusted = GAME_SCRIPT_SHA256 if approved_script_sha256 is None else approved_script_sha256
    if not re.fullmatch(r"[0-9a-f]{64}", trusted):
        raise ScopeInsufficient("Approved runtime digest must be a lowercase SHA-256")
    config = resource_path(project, "res://project.godot").read_text(encoding="utf-8-sig")
    for number, line in enumerate(config.splitlines(), 1):
        if line.strip() == "[autoload]":
            location = scope_location("res://project.godot", number, "UNSUPPORTED_AUTOLOAD")
            raise ScopeInsufficient("Grid runtime does not model autoloads", [location])
    path = resource_path(project, scene)
    source = path.read_bytes() if scene_bytes is None else scene_bytes
    contents = source.decode("utf-8-sig").splitlines()
    numbered = [(number, line.strip()) for number, line in enumerate(contents, 1)
                if line.strip() and not line.lstrip().startswith(";")]
    check_declarations(scene, numbered)
    actual = sha256(script.read_text(encoding="utf-8-sig").encode("utf-8")).hexdigest() if script.is_file() else None
    allowed = {trusted, LEGACY_PILOT_SHA256} if approved_script_sha256 is None else {trusted}
    if actual not in allowed:
        location = scope_location("res://game.gd", 1, "RUNTIME_PROFILE_MISMATCH")
        raise ScopeInsufficient("game.gd is outside the verified adapter profile", [location])
    lines = [line for _, line in numbered]
    if len(lines) < 5 or lines[:2] != [SCENE_HEADER, SCRIPT] or not ROOT.fullmatch(lines[2]) or lines[3] != 'script = ExtResource("1")':
        raise ScopeInsufficient("unsupported scene root, custom script, resource or instancing")
    if not lines[4].startswith("metadata/lp_rules = "):
        raise ScopeInsufficient("missing rules resource")
    settings_path = resource_path(project, json.loads(lines[4].split(" = ", 1)[1]))
    settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))

    markers: list[tuple[str, dict]] = []
    marker_positions = {}
    for number, line in numbered[5:]:
        match = MARKER.fullmatch(line)
        if match:
            markers.append((match[1], {}))
            marker_positions[match[1]] = number
        elif line.startswith("metadata/lp_") and " = " in line and markers:
            key, value = line.removeprefix("metadata/lp_").split(" = ", 1)
            if key in markers[-1][1]:
                raise ScopeInsufficient(f"duplicate marker property {key}")
            markers[-1][1][key] = json.loads(value)
        else:
            location = scope_location(scene, number, "UNMODELLED_SCENE_PROPERTY",
                                      node_path=markers[-1][0] if markers else None)
            raise ScopeInsufficient(f"unmodelled scene entry: {line}", [location])

    tiles, entities, zones = [], [], {}
    ids: set[str] = set()
    valid_metadata = {
        "lp_tile": {"type", "cost", "dir"},
        "lp_entity": {"type", "amount", "key"},
        "lp_zone": {"zone"},
    }
    for name, values in markers:
        group = values.pop("group", None)
        missing_id = "id" not in values
        marker_id = values.pop("id", None)
        if not isinstance(marker_id, str) or not marker_id or marker_id in ids:
            location = scope_location(scene, marker_positions[name], "MISSING_OR_DUPLICATE_STABLE_ID", node_path=name,
                                      node_type="Node")
            if missing_id:
                location["suggested_lp_id"] = suggested_marker_id(scene, name)
            raise ScopeInsufficient(f"{name} requires a unique stable lp_id", [location])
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
    return level, {"scene_sha256": sha256(source).hexdigest(), "rules_sha256": file_hash(settings_path),
                   "script_sha256": file_hash(script), "runtime_profile_sha256": actual, "rules_resource": "res://" + settings_path.relative_to(project.resolve()).as_posix()}
