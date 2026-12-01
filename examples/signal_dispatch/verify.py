"""Run the local second-project reproduction with real Godot builds."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter

from adapters.godot.extractor import extract_scene
from adapters.godot.review import review_patch
from core.patcher import level_sha256
from core.schema import PatchProposal
from deploy.ci_check import load_contracts, run, write_json, write_report

SOURCE = Path(__file__).resolve().parent
SCENE = "res://levels/dispatch.tscn"
RULE_FILE = "levels/dispatch-rules.json"
SCENE_FILE = "levels/dispatch.tscn"


def change_case(root: Path, case: str) -> str:
    if case == "shortcut":
        path = root / SCENE_FILE
        source = path.read_text(encoding="utf-8")
        old = 'metadata/lp_id = "wall-3-2"\nmetadata/lp_type = "wall"'
        assert source.count(old) == 1
        path.write_text(source.replace(old, old.replace('= "wall"', '= "floor"')), encoding="utf-8")
        return SCENE_FILE
    if case == "drained":
        path = root / RULE_FILE
        data = json.loads(path.read_text(encoding="utf-8"))
        data["rules"]["initial_energy"] = 3
        write_json(path, data)
    return RULE_FILE


def run_fixture(godot: Path, destination: Path, source: Path = SOURCE, *,
                approved_runtime_sha256: str | None = None) -> None:
    source = source.resolve()
    destination = destination.resolve()
    if destination.is_relative_to(source):
        raise ValueError("Write reproduction evidence outside the Godot project")
    if source != SOURCE and approved_runtime_sha256 is None:
        raise ValueError("A separately supplied runtime hash is required for an external project copy")
    trusted_hash = approved_runtime_sha256 or (source / ".levelproof/runtime.sha256").read_text(encoding="utf-8").strip()
    destination.mkdir(parents=True, exist_ok=False)
    profile = {"approved_script_sha256": trusted_hash}
    cases = {"baseline": "PASS", "shortcut": "FAIL_INTENT", "drained": "FAIL_DEADLOCK"}
    results = {}
    start = perf_counter()
    with TemporaryDirectory(prefix="levelproof-dispatch-") as temp:
        for case, expected in cases.items():
            root = Path(temp) / case
            shutil.copytree(source, root, ignore=shutil.ignore_patterns(".git", ".godot", "__pycache__"))
            changed = change_case(root, case)
            contract_dir = root / ".levelproof/contracts"
            report_dir = destination / case
            result = run(root, contract_dir, root, godot, [changed], report_dir, **profile)
            write_report(report_dir, result)
            row, = result["contracts"]
            if row["verifier"] != expected or row["status"] != "PARITY_MATCH":
                raise RuntimeError(f"{case}: {row}")
            results[case] = {"verdict": expected, "godot": row["status"], "receipt": f"{case}/summary.json"}

        root = Path(temp) / "drained"
        level, identity = extract_scene(root, SCENE, **profile)
        contract, _ = load_contracts(root, root / ".levelproof/contracts")[0]
        predicates = contract.predicates
        hashes = identity["scene_sha256"], identity["rules_sha256"]
        base_hash = level_sha256(level)
        local_pack = PatchProposal(rationale="Restore range after departure without changing starting battery",
                                   base_level_sha256=base_hash, operations=[
            {"op": "add_entity", "entity": {"id": "repair-cell", "type": "energy_pack", "x": 3, "y": 3, "amount": 5}}
        ])
        review = review_patch(root, SCENE, godot, predicates, local_pack, *hashes, **profile)
        if review["status"] != "READY_FOR_REVIEW":
            raise RuntimeError("Counterexample patch did not produce review evidence")
        write_json(destination / "accepted_patch.json", review)

        revert_battery = PatchProposal(rationale="Deliberate lock-negative control", base_level_sha256=base_hash,
                                       operations=[{"op": "set_rule", "field": "initial_energy", "value": 9}])
        try:
            review_patch(root, SCENE, godot, predicates, revert_battery, *hashes, **profile)
        except ValueError as error:
            if "FAIL_LOCK" not in str(error):
                raise
            rejected = str(error)
        else:
            raise RuntimeError("Locked starting battery reached review")
        _, after = extract_scene(root, SCENE, **profile)
        if after != identity:
            raise RuntimeError("Review changed the source project")
    write_json(destination / "summary.json", {
        "scope": "independent local Godot project, controlled builds",
        "runtime_profile_sha256": trusted_hash, "cases": results,
        "controlled_true_findings": 2, "baseline_false_positives": 0,
        "reviewed_patch_count": 1, "applied_lock_violations_in_review_copy": 0,
        "rejected_lock_control": rejected, "automated_execution_seconds": perf_counter() - start,
        "source_project_changed": False,
    })


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--godot-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--project-source", type=Path, default=SOURCE)
    parser.add_argument("--approved-runtime-sha256", help="Runtime hash supplied by the trusted LevelProof checkout")
    args = parser.parse_args()
    try:
        run_fixture(args.godot_bin, args.out, args.project_source,
                    approved_runtime_sha256=args.approved_runtime_sha256)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

