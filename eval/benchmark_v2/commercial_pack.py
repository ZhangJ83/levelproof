"""Build the shared commercial-comparison scenarios from the existing Godot pilot.

Participant artifacts contain the playable build and intent. Keep the separate
facilitator directory outside the participants' distribution package.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import re
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from adapters.godot.extractor import extract_scene, file_hash, resource_path
from adapters.godot.patch_writer import _render_scene
from adapters.godot.replay import RUNNER, _check_evidence, _export_pack
from core.patcher import apply_patch, validate_patch_placement
from core.schema import PatchProposal, Predicate
from core.verifier import verify_level
from eval.benchmark_v2.compare import contract_digest


def energy(value: int) -> dict:
    return {"op": "set_rule", "field": "initial_energy", "value": value}


def steps(value: int) -> dict:
    return {"op": "set_rule", "field": "max_steps", "value": value}


def tile(x: int, y: int, kind: str, direction: str | None = None) -> dict:
    return {"op": "set_tile", "x": x, "y": y, "tile_type": kind, "allow_dir": direction}


CASES = (
    ("amber-catwalk", "amber", "bypass_escape", "每条通关路线必须经过猫道（catwalk）。",
     {"type": "all_win_pass_zone", "zone": "catwalk"}, [energy(5), energy(7), energy(6), energy(9)]),
    ("amber-power", "amber", "compound_lock_energy", "当前初始能量须保留，同时关卡应存在合法通关路线。",
     None, [energy(7), energy(3), energy(5), energy(1)]),
    ("crosswind-south", "crosswind", "bypass_escape", "每条通关路线都必须经过南岸步道（south_towpath）。",
     {"type": "all_win_pass_zone", "zone": "south_towpath"},
     [tile(3, 1, "wall"), tile(3, 1, "floor"), tile(5, 1, "wall"), tile(5, 1, "floor")]),
    ("crosswind-isolation", "crosswind", "irreversible_trap", "南北步道各保留一条可通关路线，两条路线不共享移动边。",
     {"type": "require_distinct_routes", "zone_a": "north_towpath", "zone_b": "south_towpath", "isolation_mode": "edge_disjoint"},
     [tile(3, 3, "one_way", "E"), tile(3, 3, "one_way", "W"), tile(3, 3, "floor"), tile(3, 3, "wall")]),
    ("lockgate-key", "lockgate", "bypass_escape", "每条通关路线都必须经过钥匙室（key_chamber）。",
     {"type": "all_win_pass_zone", "zone": "key_chamber"},
     [None, {"op": "remove_entity", "entity_id": "E_5_1"}, energy(14),
      {"op": "move_entity", "entity_id": "E_5_1", "to_x": 3, "to_y": 3}]),
    ("lockgate-power", "lockgate", "compound_lock_energy", "当前初始能量须保留，玩家应仍能开门通关。",
     None, [energy(13), energy(8), energy(10), energy(9)]),
    ("sluice-order", "sluice", "ordering_violation", "玩家必须先进入钥匙室（key_chamber），再经过回流槽（return_chute），才能通关。",
     {"type": "ordered_pass", "sequence": ["key_chamber", "return_chute"], "quantifier": "all_winning"},
     [None, {"op": "remove_entity", "entity_id": "E_5_3"}, energy(16),
      {"op": "move_entity", "entity_id": "E_5_3", "to_x": 4, "to_y": 1}]),
    ("sluice-direction", "sluice", "irreversible_trap", "单向门按现方向工作时，仍须存在合法通关路线。",
     None, [tile(7, 2, "one_way", "S"), tile(7, 2, "one_way", "N"), tile(7, 2, "floor"), tile(7, 2, "wall")]),
    ("vault-power", "vault", "compound_lock_energy", "当前初始能量须保留，玩家仍须可取得钥匙并通关。",
     {"type": "exists_pass_zone", "zone": "key_chamber"}, [energy(12), energy(3), energy(7), energy(5)]),
    ("vault-step-budget", "vault", "irreversible_trap", "保留当前步数上限，同时至少存在一条合法通关路线。",
     None, [steps(36), steps(7), steps(26), steps(8)]),
)


MODL_REVISIONS = {case[0]: 0 if case[0] in {"crosswind-isolation", "vault-step-budget"} else 1 for case in CASES}

def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def case_predicates(case: str, additional: dict | None, changes: list[dict | None]) -> list[Predicate]:
    predicates = [Predicate(type="solvable")]
    if additional:
        predicates.append(Predicate.model_validate(additional))
    locked_paths = ["tiles[7,2]"] if case == "sluice-direction" else []
    field = next((op["field"] for op in changes if op and op["op"] == "set_rule"), None)
    if field:
        locked_paths.append(f"rules.{field}")
    if locked_paths:
        predicates.append(Predicate(type="locked_fields", paths=locked_paths))
    return predicates


def run_case(pilot: Path, godot: Path, version: str, out: Path, definition: tuple) -> list[dict]:
    case, level_id, kind, intent, additional, changes = definition
    scene = f"res://levels/{level_id}.tscn"
    predicates = case_predicates(case, additional, changes)
    records = []
    for revision, operation in enumerate(changes):
        with TemporaryDirectory(prefix="levelproof-comparison-") as directory:
            work = Path(directory)
            project = work / "pilot"
            shutil.copytree(pilot, project, ignore=shutil.ignore_patterns(".godot", ".git"))
            base, identity = extract_scene(project, scene)
            patch = PatchProposal(rationale="Controlled scenario revision", operations=[operation] if operation else [])
            if errors := validate_patch_placement(base, patch):
                raise ValueError(f"{case}/{revision}: {errors}")
            level, _ = apply_patch(base, patch)
            scene_path = resource_path(project, scene)
            scene_path.write_text(_render_scene(level, scene_path.read_text(encoding="utf-8")), encoding="utf-8")
            settings_path = resource_path(project, identity["rules_resource"])
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            settings["rules"] = level.rules.model_dump(mode="json")
            write_json(settings_path, settings)
            config = project / "project.godot"
            contents, replacements = re.subn(r'^run/main_scene="[^"]+"$', f'run/main_scene="{scene}"',
                                             config.read_text(encoding="utf-8"), flags=re.MULTILINE)
            if replacements != 1:
                raise ValueError(f"{case}: project must have one active main scene")
            config.write_text(contents, encoding="utf-8")

            compiled_level, _ = extract_scene(project, scene)
            pack = _export_pack(project, godot, work)
            digest = file_hash(pack)
            participant = out / "participants" / case / str(revision)
            participant.mkdir(parents=True)
            shutil.copyfile(pack, participant / "scenario.pck")
            # The complete editable project uses a package without Godot's generated cache.
            with TemporaryDirectory(prefix="levelproof-source-") as clean:
                shutil.copytree(project, Path(clean) / "project", ignore=shutil.ignore_patterns(".godot"))
                shutil.make_archive(str(participant / "source"), "zip", Path(clean) / "project")
            write_json(participant / "case.json",
                       {"scenario_id": case, "revision": revision, "build_sha256": digest,
                        "godot_version": version, "intent": intent, "budget_minutes": 10})

            start = perf_counter()
            report = verify_level(compiled_level, predicates, build_id=f"godot-pck:{version}:{digest}")
            verification_ms = (perf_counter() - start) * 1000
            start = perf_counter()
            checks = _check_evidence(project, scene, godot, pack, compiled_level, report)
            replay_ms = (perf_counter() - start) * 1000
            if report.overall_status == "UNKNOWN" or not checks or any(check["mismatch"] for check in checks):
                raise RuntimeError(f"{case}/{revision}: evidence unavailable or mismatched")
            row = {"scenario_id": case, "revision": revision, "case_kind": kind, "build_sha256": digest,
                   "reference_verdict": report.overall_status,
                   "level_sha256": report.patched_level_sha256, "contracts_sha256": contract_digest(report),
                   "verification_ms": verification_ms, "godot_replay_ms": replay_ms,
                   "replay_count": len(checks), "steps": sum(check["steps"] for check in checks)}
            write_json(out / "facilitator" / f"{case}-{revision}.json",
                       {"summary": row, "runner_sha256": file_hash(RUNNER),
                        "report": report.model_dump(mode="json"), "replays": checks})
            records.append(row)
    print(f"{case}: {len(records)} exported and replay-checked", flush=True)
    return records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, default=Path("pilot/godot"))
    parser.add_argument("--godot-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=2, choices=(1, 2, 3, 4))
    args = parser.parse_args()
    version = subprocess.run([str(args.godot_bin.resolve()), "--version"], capture_output=True,
                             text=True, check=True, timeout=10).stdout.strip()
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "facilitator").mkdir()
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        batches = executor.map(lambda spec: run_case(args.project, args.godot_bin, version, args.out, spec), CASES)
        rows = [row for batch in batches for row in batch]
    write_json(args.out / "facilitator" / "manifest.json", {
        "version": version, "asset_scope": "Godot pilot, shared comparison builds",
        "provenance": "LevelProof verifier with Godot runtime witness replay; pending independent adjudication",
        "scenarios": len(CASES), "revisions": len(rows), "modl_revisions": MODL_REVISIONS, "rows": rows,
    })


if __name__ == "__main__":
    main()

