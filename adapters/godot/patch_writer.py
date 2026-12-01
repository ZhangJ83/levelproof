"""Render a reviewable Godot diff in an isolated, explicitly named checkout."""
from __future__ import annotations

from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path

from adapters.godot.extractor import extract_scene, file_hash, resource_path
from core.patcher import apply_patch, level_sha256, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level


def _marker(group: str, marker_id: str, x: int, y: int, **fields) -> dict:
    props = {"group": group, "id": marker_id, "x": x, "y": y, **fields}
    return {key: value for key, value in props.items() if value is not None}


def _render_scene(level: Level, source: str) -> str:
    header, *nodes = source.strip().split("\n\n")
    originals = {}
    tile_ids, zone_ids = {}, {}
    for block in nodes:
        title, *lines = block.splitlines()
        attrs = {}
        for line in lines:
            name, value = line.removeprefix("metadata/lp_").split(" = ", 1)
            attrs[name] = json.loads(value)
        originals[attrs["id"]] = (title, block, attrs)
        coord = attrs["x"], attrs["y"]
        if attrs["group"] == "lp_tile":
            tile_ids[coord] = attrs["id"]
        elif attrs["group"] == "lp_zone":
            zone_ids[(*coord, attrs["zone"])] = attrs["id"]

    changed = {}
    for tile in level.tiles:
        marker_id = tile_ids.get((tile.x, tile.y), f"tile@{tile.x},{tile.y}")
        changed[marker_id] = _marker("lp_tile", marker_id, tile.x, tile.y, type=tile.type, cost=tile.move_cost, dir=tile.allow_dir)
    for entity in level.entities:
        changed[entity.id] = _marker("lp_entity", entity.id, entity.x, entity.y, type=entity.type, amount=entity.amount, key=entity.key_id)
    for zone, coords in level.zones.items():
        for x, y in coords:
            marker_id = zone_ids[x, y, zone]
            changed[marker_id] = _marker("lp_zone", marker_id, x, y, zone=zone)

    blocks = [header]
    for marker_id in dict.fromkeys([*originals, *changed]):
        if marker_id not in changed:
            continue
        attrs = changed[marker_id]
        title, block, previous = originals.get(marker_id, (None, None, None))
        if attrs == previous:
            blocks.append(block)
            continue
        if title is None:
            name = "Marker_" + sha256(marker_id.encode("utf-8")).hexdigest()
            title = f'[node name="{name}" type="Node" parent="."]'
        blocks.append("\n".join([title, *(f"metadata/lp_{key} = {json.dumps(value, ensure_ascii=False)}"
                                           for key, value in attrs.items())]))
    return "\n\n".join(blocks) + "\n"


def write_review_copy(project: Path, scene: str, checkout: Path, patch: PatchProposal,
                      predicates: list[Predicate], expected_scene_hash: str, expected_rules_hash: str, *,
                      approved_script_sha256: str | None = None) -> str:
    """Create a diff in a pre-copied checkout. The original project is read-only here."""
    if project.resolve() == checkout.resolve():
        raise ValueError("a separate review checkout is required")
    base, identity = extract_scene(project, scene, approved_script_sha256=approved_script_sha256)
    if (identity["scene_sha256"] != expected_scene_hash or identity["rules_sha256"] != expected_rules_hash
            or patch.base_level_sha256 != level_sha256(base)):
        raise ValueError("CONFLICT_STALE_LEVEL")
    _, copy_identity = extract_scene(checkout, scene, approved_script_sha256=approved_script_sha256)
    if copy_identity != identity:
        raise ValueError("CONFLICT_STALE_LEVEL")
    errors = validate_patch_placement(base, patch)
    if errors:
        raise ValueError("; ".join(errors))
    changed, _ = apply_patch(base, patch)
    verdict = verify_level(changed, predicates, patch=patch, base_level=base)
    if not predicates or not verdict.overall_passed:
        raise ValueError(f"patch cannot enter review: {verdict.overall_status}")

    old_scene = resource_path(project, scene)
    old_rules = resource_path(project, identity["rules_resource"])
    source = old_scene.read_text(encoding="utf-8")
    rules_source = old_rules.read_text(encoding="utf-8")
    settings = json.loads(rules_source)
    settings["rules"] = changed.rules.model_dump(mode="json")
    new_rules = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
    new_scene = _render_scene(changed, source)
    result = []
    for resource, old, new in ((scene, source, new_scene), (identity["rules_resource"], rules_source, new_rules)):
        target = resource_path(checkout, resource)
        if resource == scene and file_hash(old_scene) != expected_scene_hash:
            raise ValueError("CONFLICT_STALE_LEVEL")
        if resource != scene and file_hash(old_rules) != expected_rules_hash:
            raise ValueError("CONFLICT_STALE_LEVEL")
        target.write_text(new, encoding="utf-8")
        relative = resource.removeprefix("res://")
        result.extend(unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                   fromfile=f"a/{relative}", tofile=f"b/{relative}"))

    imported, _ = extract_scene(checkout, scene, approved_script_sha256=approved_script_sha256)
    if level_sha256(imported) != level_sha256(changed):
        raise ValueError("exported patch changed the extracted rule semantics")
    return "".join(result)
