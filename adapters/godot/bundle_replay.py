"""Rebuild and replay an archived Godot evidence bundle in local scratch space."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from adapters.godot.extractor import extract_scene, resource_path
from adapters.godot.patch_writer import write_review_copy
from adapters.godot.replay import _check_evidence, _export_pack
from core.patcher import level_sha256
from core.schema import ReproBundle
from core.verifier import verify_level


class ReplaySnapshot(BaseModel):
    scene: str
    base_scene_sha256: str
    base_rules_sha256: str
    base_rules: str
    scene_sha256: str
    rules_sha256: str


def replay_bundle(project: Path, godot: Path, bundle: ReproBundle, snapshot: ReplaySnapshot, *,
                  approved_script_sha256: str | None = None) -> dict:
    if bundle.bundle_version != "2.0" or not bundle.build_id.startswith("godot-pck:"):
        raise ValueError("A Godot ReproBundle v2 is required")
    rules_bytes = snapshot.base_rules.encode("utf-8")
    if sha256(rules_bytes).hexdigest() != snapshot.base_rules_sha256:
        raise ValueError("Archived rules digest does not match their contents")
    profile = {"approved_script_sha256": approved_script_sha256}
    predicates = [result.predicate for result in bundle.predicate_results]
    with TemporaryDirectory(prefix="levelproof-exact-replay-") as temporary:
        workspace = Path(temporary)
        original = workspace / "source"
        shutil.copytree(project, original, ignore=shutil.ignore_patterns(".godot", ".git"))
        scene = snapshot.scene
        _, identity = extract_scene(original, scene, **profile)
        if identity["scene_sha256"] != snapshot.base_scene_sha256:
            raise ValueError("Base scene has changed since the archived build")
        if identity["rules_resource"] in {scene, "res://project.godot", "res://game.gd"}:
            raise ValueError("The scene needs a separate JSON rules resource")
        rules = resource_path(original, identity["rules_resource"])
        if rules.suffix.lower() != ".json":
            raise ValueError("The scene needs a separate JSON rules resource")
        rules.write_bytes(rules_bytes)
        base, identity = extract_scene(original, scene, **profile)
        if level_sha256(base) != bundle.base_level_sha256:
            raise ValueError("Base level semantics differ from the archived bundle")

        checkout = original
        if bundle.patch_applied:
            checkout = workspace / "candidate"
            shutil.copytree(original, checkout)
            write_review_copy(original, scene, checkout, bundle.patch_applied, predicates,
                              identity["scene_sha256"], identity["rules_sha256"], **profile)
        level, final = extract_scene(checkout, scene, **profile)
        if (final["scene_sha256"], final["rules_sha256"]) != (snapshot.scene_sha256, snapshot.rules_sha256):
            raise ValueError("Reconstructed scene or rules differ from the archived build")
        if level_sha256(level) != bundle.patched_level_sha256:
            raise ValueError("Reconstructed level semantics differ from the archived bundle")

        verdict = verify_level(level, predicates, patch=bundle.patch_applied, base_level=base)
        if verdict.overall_status != bundle.overall_status or verdict.predicate_results != bundle.predicate_results:
            raise ValueError("The archived contract or witness differs from current deterministic evidence")
        pack = _export_pack(checkout, godot, workspace)
        actual_pack_sha256 = sha256(pack.read_bytes()).hexdigest()
        runs = _check_evidence(checkout, scene, godot, pack, level, bundle, **profile)
    status = "NO_REPLAY_EVIDENCE" if not runs else (
        "PARITY_MISMATCH" if any(item["mismatch"] for item in runs) else "PARITY_MATCH"
    )
    return {
        "status": status,
        "verifier": verdict.overall_status,
        "archived_build_id": bundle.build_id,
        "runtime_profile_sha256": final["runtime_profile_sha256"],
        "rebuilt_pack_sha256": actual_pack_sha256,
        "pack_bytes_match": actual_pack_sha256 == bundle.build_id.rsplit(":", 1)[-1],
        "replays": runs,
    }

