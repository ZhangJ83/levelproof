"""Export playable case inputs and GameDriver object metadata from the Godot host packet."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile


def project_case(fixture: dict) -> dict:
    level = fixture["level"]
    rules = level["rules"]
    return {"case_id": fixture["case"], "level_sha256": fixture["level_sha256"],
            "godot_pck_sha256": fixture["godot_pck_sha256"],
            "width": level["width"], "height": level["height"],
            **{name: rules[name] for name in ("initial_energy", "max_energy", "max_steps", "base_move_cost", "start", "goal")},
            "tiles": [{"x": tile["x"], "y": tile["y"], "type": tile["type"],
                       "move_cost": tile["move_cost"] if tile["move_cost"] is not None else 0,
                       "has_move_cost": tile["move_cost"] is not None, "allow_dir": tile["allow_dir"] or ""}
                      for tile in level["tiles"]],
            "entities": [{**entity, "amount": entity["amount"] or 0, "key_id": entity["key_id"] or ""}
                         for entity in level["entities"]],
            "zone_cells": [{"x": x, "y": y, "zone": name} for name, coords in sorted(level["zones"].items())
                           for x, y in coords]}


def metadata(case: dict) -> dict:
    cells = {(tile["x"], tile["y"]): tile for tile in case["tiles"]}
    objects = []
    for y in range(case["height"]):
        for x in range(case["width"]):
            tile = cells.get((x, y), {})
            objects.append({"name": f"LP_Cell_{x}_{y}", "tag": "LevelProofCell", "x": x, "y": y,
                            "kind": tile.get("type", "floor"), "allowed_direction": tile.get("allow_dir", ""),
                            "move_cost": tile["move_cost"] if tile.get("has_move_cost") else case["base_move_cost"]})
    objects.extend({"name": f"LP_Entity_{entity['id']}", "tag": "LevelProofEntity", **entity}
                   for entity in case["entities"])
    objects.extend({"name": f"LP_Zone_{cell['zone']}_{cell['x']}_{cell['y']}", "tag": "LevelProofZone", **cell}
                   for cell in case["zone_cells"])
    for name, tag in (("Player", "LevelProofPlayer"), ("Goal", "LevelProofGoal")):
        x, y = case["start" if name == "Player" else "goal"]
        objects.append({"name": f"LP_{name}", "tag": tag, "x": x, "y": y})
    return {"case_id": case["case_id"], "level_sha256": case["level_sha256"], "objects": objects}


def export(source: Path, out: Path) -> None:
    cases = []
    with ZipFile(source) as archive:
        index = json.loads(archive.read("manifest.json"))
        for row in index["cases"]:
            raw = archive.read(f"cases/{row['case']}.json")
            if sha256(raw).hexdigest() != row["fixture_sha256"]:
                raise ValueError(f"Changed host fixture: {row['case']}")
            cases.append(project_case(json.loads(raw)))
    write = lambda path, item: path.write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write(out / "LevelProofCases.json", {"cases": cases})
    write(out / "GameDriverObjects.json", {"host": {"name": "LevelProofHost", "tag": "LevelProofHost"},
          "source_sha256": sha256(source.read_bytes()).hexdigest(), "cases": [metadata(case) for case in cases]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    export(args.source, args.out)


if __name__ == "__main__":
    main()
