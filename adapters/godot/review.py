"""Build evidence and a diff suitable for review without touching the source project."""
from __future__ import annotations

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from adapters.godot.extractor import extract_scene
from adapters.godot.patch_writer import write_review_copy
from adapters.godot.replay import check_scene
from core.schema import PatchProposal, Predicate
from core.verifier import verify_level


def review_patch(project: Path, scene: str, godot: Path, predicates: list[Predicate],
                 patch: PatchProposal, expected_scene_hash: str, expected_rules_hash: str) -> dict:
    original, identity = extract_scene(project, scene)
    if (identity["scene_sha256"], identity["rules_sha256"]) != (expected_scene_hash, expected_rules_hash):
        raise ValueError("CONFLICT_STALE_LEVEL")
    before = check_scene(project, scene, godot, predicates)
    with TemporaryDirectory(prefix="levelproof-review-") as directory:
        checkout = Path(directory) / "project"
        shutil.copytree(project, checkout, ignore=shutil.ignore_patterns(".godot", ".git"))
        diff = write_review_copy(project, scene, checkout, patch, predicates, expected_scene_hash, expected_rules_hash)
        after = check_scene(checkout, scene, godot, predicates)
        final, _ = extract_scene(checkout, scene)
        bundle = verify_level(final, predicates, patch=patch, base_level=original,
                              build_id=after["repro_bundle"]["build_id"])
        evidence_agrees = before["status"] == "PARITY_MATCH" and after["status"] == "PARITY_MATCH"
        initial_snapshot_agrees = all(before["identity"][name] == identity[name] for name in ("scene_sha256", "rules_sha256"))
        if not (bundle.overall_passed and evidence_agrees and initial_snapshot_agrees):
            raise ValueError("patch cannot enter review without confirmed Godot parity on the locked snapshot")
        after["repro_bundle"] = bundle.model_dump(mode="json")
    return {"status": "READY_FOR_REVIEW", "base": before, "candidate": after, "unified_diff": diff}
