"""Replay determinate Stage B development evidence on independently exported Godot packs."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from adapters.godot.extractor import extract_scene, file_hash
from adapters.godot.parity_checker import expected_trace, first_divergence
from adapters.godot.replay import _check_evidence, _export_pack, replay_scene
from core.patcher import level_sha256
from core.verifier import verify_level
from eval.benchmark_v2.protocol import load_manifest, registered_software, task_level
from eval.benchmark_v2.repair_evidence import PILOT, SCENE, _write_level


def run_case(manifest, task, engine: Path, version: str) -> tuple[dict, bytes]:
    level = task_level(manifest, task)
    with TemporaryDirectory(prefix="levelproof-stage-b-") as scratch:
        workspace = Path(scratch)
        project = workspace / "project"
        project.mkdir()
        for filename in ("export_presets.cfg", "game.gd", "project.godot"):
            shutil.copyfile(PILOT / filename, project / filename)
        for filename, before, after in (("project.godot", "res://levels/amber.tscn", SCENE),
                                        ("export_presets.cfg", "levels/*.json", "repair-rules.json")):
            file = project / filename
            text = file.read_text(encoding="utf-8")
            if text.count(before) != 1:
                raise ValueError(f"Unexpected pilot template: {filename}")
            file.write_text(text.replace(before, after), encoding="utf-8")
        _write_level(project, level)
        extracted, _ = extract_scene(project, SCENE)
        if level_sha256(level) != level_sha256(extracted):
            raise ValueError(f"Export source semantics differ for {task.task_id}")
        pack = _export_pack(project, engine, workspace)
        digest = file_hash(pack)
        report = verify_level(extracted, task.predicates, max_nodes=task.max_nodes,
                              build_id=f"godot-pck:{version}:{digest}")
        if report.overall_status != task.expected_verdict:
            raise ValueError(f"{task.task_id}: {report.overall_status} differs from development reference")
        if report.overall_status == "UNKNOWN":
            # A live game can run even when the specified verifier budget proves nothing.
            subprocess.run([str(engine), "--headless", "--main-pack", str(pack), "--quit-after", "2",
                            "--log-file", str(workspace / "boot.log")],
                           env=os.environ | {"APPDATA": scratch}, capture_output=True, check=True, timeout=20)
            replays = []
            scope = "BOOT_ONLY_BUDGET_UNKNOWN"
        else:
            replays = _check_evidence(project, SCENE, engine, pack, extracted, report)
            if not replays and task.task_id == "dev-three-barriers":
                # The verifier proves the serial corridor UNSAT without choosing a terminal witness.
                # Record a separate constructive wall contact; it does not supply the UNSAT proof.
                actions = ["E", "E"]
                actual = replay_scene(project, SCENE, engine, actions, pack=pack)
                mismatch = first_divergence(expected_trace(extracted, actions), actual)
                if actual[-1]["blocked_reason"] != "wall":
                    raise ValueError("Three-barrier smoke did not hit the adjoining wall")
                replays = [{"kind": "SUPPLEMENTAL_WALL_CONTACT", "steps": len(actions),
                            "status": "PARITY_MATCH" if mismatch is None else "PARITY_MISMATCH",
                            "mismatch": mismatch, "runtime_trace": actual}]
            if not replays or any(trace["status"] != "PARITY_MATCH" for trace in replays):
                raise ValueError(f"Godot evidence mismatch on {task.task_id}: {[trace.get('mismatch') for trace in replays]}")
            scope = "PARITY_MATCH"
        payload = pack.read_bytes()
    return {"case": task.task_id, "build_sha256": digest, "scope": scope,
            "reference": report.model_dump(mode="json"), "replays": replays}, payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--software-sha256", required=True)
    parser.add_argument("--godot-bin", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    manifest, stimulus_id = load_manifest(args.manifest)
    if manifest.split != "dev":
        parser.error("This archive control is limited to development input")
    software = registered_software("dev", args.software_sha256)
    binary = args.godot_bin.resolve()
    version = subprocess.check_output([str(binary), "--version"], text=True).strip()
    if version != "4.6.3.stable.official.7d41c59c4":
        parser.error("This control was registered for Godot 4.6.3")
    counts = {"built_cases": len(manifest.tasks), "with_verified_replays": 0,
              "budget_unknown_boot_only": 0, "traces": 0, "steps": 0}
    encode = lambda data: json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with ZipFile(args.out, "x", ZIP_DEFLATED) as archive, ThreadPoolExecutor(max_workers=3) as pool:
        for result, pack in pool.map(lambda task: run_case(manifest, task, binary, version), manifest.tasks):
            case = result["case"]
            archive.writestr(f"{case}/scenario.pck", pack)
            archive.writestr(f"{case}/receipt.json", encode(result))
            if result["scope"] == "PARITY_MATCH":
                counts["with_verified_replays"] += 1
            else:
                counts["budget_unknown_boot_only"] += 1
            counts["traces"] += len(result["replays"])
            counts["steps"] += sum(trace["steps"] for trace in result["replays"])
        archive.writestr("manifest.json", encode({"software_sha256": software["sha256"],
            "dev_manifest_sha256": stimulus_id, "godot_version": version, "godot_binary_sha256": file_hash(binary),
            "scope": "Local Stage B development control, not independent holdout", **counts}))
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
