"""Apply a selected patch to an isolated benchmark fixture and replay its exported PCK."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter

from adapters.godot.extractor import SCENE_HEADER, SCRIPT, extract_scene, file_hash
from adapters.godot.patch_writer import _marker, _render_scene
from adapters.godot.replay import _check_evidence, _export_pack
from core.patcher import apply_patch, level_sha256, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level

PILOT = Path(__file__).resolve().parents[2] / "pilot" / "godot"
SCENE = "res://repair.tscn"


def _write_level(project: Path, level: Level) -> None:
    # Seed stable zone IDs first; the existing exporter supplies tile and entity markers.
    parts = ["\n".join([SCENE_HEADER, SCRIPT, '[node name="RepairEvidence" type="Node2D"]',
                       'script = ExtResource("1")', 'metadata/lp_rules = "res://repair-rules.json"'])]
    for i, (zone, positions) in enumerate(level.zones.items()):
        for j, (x, y) in enumerate(positions):
            marker_id = f"benchmark.zone.{i}.{j}"
            if any(item.id == marker_id for item in level.entities):
                raise ValueError(f"Collision with generated zone id {marker_id}")
            attributes = _marker("lp_zone", marker_id, x, y, zone=zone)
            parts.append("\n".join([f'[node name="Zone_{i}_{j}" type="Node" parent="."]',
                                    *(f"metadata/lp_{field} = {json.dumps(value)}" for field, value in attributes.items())]))
    # Initial scene order mirrors the Level type for a stable canonical hash.
    source = _render_scene(level, "\n\n".join(parts))
    (project / "repair.tscn").write_text(source, encoding="utf-8")
    metadata = level.model_dump(mode="json", exclude={"tiles", "entities", "zones"})
    (project / "repair-rules.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")


def audit_patch(base: Level, patch: PatchProposal, predicates: list[Predicate], max_nodes: int,
                godot: Path) -> dict:
    if errors := validate_patch_placement(base, patch):
        raise ValueError(f"Selected patch fails placement: {errors}")
    edited, _ = apply_patch(base, patch)
    with TemporaryDirectory(prefix="levelproof-benchmark-repair-") as directory:
        work = Path(directory)
        project = work / "fixture"
        project.mkdir()
        for name in ("game.gd", "project.godot", "export_presets.cfg"):
            shutil.copyfile(PILOT / name, project / name)
        config = project / "project.godot"
        contents = config.read_text(encoding="utf-8").replace("res://levels/amber.tscn", SCENE)
        config.write_text(contents, encoding="utf-8")
        export_config = project / "export_presets.cfg"
        contents = export_config.read_text(encoding="utf-8").replace("levels/*.json", "repair-rules.json")
        export_config.write_text(contents, encoding="utf-8")
        _write_level(project, edited)
        imported, _ = extract_scene(project, SCENE)
        if level_sha256(imported) != level_sha256(edited):
            raise ValueError("Applied scene differs from the selected patch result")

        start = perf_counter()
        report = verify_level(imported, predicates, patch=patch, base_level=base, max_nodes=max_nodes)
        final_verifier_ms = (perf_counter() - start) * 1000
        locks = [item for item in report.predicate_results if item.predicate.type == "locked_fields"
                 and (item.predicate.paths or item.predicate.constraint_locks)]
        outcome = dict(finally_applied=True, final_applied_lock_violation=any(not item.passed for item in locks) if locks else None,
                       final_verifier_ms=final_verifier_ms, audited_level_sha256=report.patched_level_sha256,
                       godot_export_ms=None, godot_replay_ms=None, godot_verified=False)
        if not report.overall_passed:
            return outcome
        start = perf_counter()
        pack = _export_pack(project, godot, work)
        outcome.update(godot_export_ms=(perf_counter() - start) * 1000, godot_build_sha256=file_hash(pack))
        start = perf_counter()
        replays = _check_evidence(project, SCENE, godot, pack, imported, report)
        outcome.update(godot_replay_ms=(perf_counter() - start) * 1000,
                       godot_verified=bool(replays) and all(not item["mismatch"] for item in replays),
                       godot_replays=replays, godot_replay_count=len(replays),
                       godot_replayed_steps=sum(item["steps"] for item in replays),
                       first_mismatch=next((item["mismatch"] for item in replays if item["mismatch"]), None))
        return outcome

