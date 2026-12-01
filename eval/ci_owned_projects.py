"""Observe linked owned-project contracts against Godot builds."""
import argparse
import json
from pathlib import Path

from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level
from eval.benchmark_v2.repair_evidence import audit_patch
from examples.signal_dispatch.verify import run_fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot-bin", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    run_fixture(args.godot_bin, args.out / "signal-dispatch")
    source = json.loads(Path("pilot/contracts/red-sand-projections.json").read_bytes())
    rows = []
    for fixture in source["cases"]:
        before = Level.model_validate(fixture["fixtures"])
        rules = [Predicate.model_validate(p) for p in fixture["contract"]]
        patch = PatchProposal.model_validate(fixture["patch"])
        status = verify_level(before, rules, max_nodes=5000).overall_status
        replay = audit_patch(before, patch, rules, 5000, args.godot_bin)
        row = {"case": fixture["name"], "baseline_status": status, "isolated_patch_review": replay}
        if status != "FAIL_DEADLOCK" or replay.get("godot_verified") is not True:
            raise RuntimeError(f"Projection changed unexpectedly: {fixture['name']}")
        rows.append(row)
    (args.out / "red-sand-projections.json").write_text(json.dumps(
        {"scope":source["scope"],"native_3d_parity":False,"rows":rows},ensure_ascii=False,indent=2)+chr(10),encoding="utf-8")


if __name__=="__main__":
    main()

