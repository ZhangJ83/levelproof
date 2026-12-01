"""Minimal CLI entrypoint for LevelProof baseline check, compile, and CEGIS repair."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from shutil import which

from adapters.godot.bundle_replay import ReplaySnapshot, replay_bundle
from adapters.godot.extractor import ScopeInsufficient, extract_scene
from adapters.godot.replay import check_scene
from adapters.godot.review import review_patch
from agent.intent_compiler import compile_intent_to_predicates
from agent.repair_loop import run_cegis_repair
from deploy.ci_check import add_arguments as add_ci_arguments, observe as observe_ci
from core.schema import Level, PatchProposal, Predicate, ReproBundle
from core.verifier import verify_level
from scenarios import load_scenario


def _load_level(level_arg: str) -> Level:
    path = Path(level_arg)
    if path.exists():
        return Level.model_validate_json(path.read_text(encoding="utf-8"))
    return load_scenario(level_arg)


def main() -> int:
    parser = argparse.ArgumentParser(description="LevelProof CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_base = sub.add_parser("baseline", help="Run Track C deterministic baseline regression")
    p_base.add_argument("--level", default="bridge", help="Scenario name (bridge|one_way) or path to level.json")

    p_rep = sub.add_parser("repair", help="Compile intent and run CEGIS repair")
    p_rep.add_argument("--level", default="bridge", help="Scenario name (bridge|one_way) or path to level.json")
    p_rep.add_argument("--intent", required=True, help="Designer natural language intent")
    p_rep.add_argument("--lock", action="append", default=[], help="Locked field path (repeatable)")
    p_rep.add_argument("--budget", type=int, default=3, help="Max edit cost budget")
    p_rep.add_argument("--no-fallback", action="store_true", help="Disable verified candidate pool fallback")
    p_rep.add_argument("--out", type=Path, help="Optional output JSON path")

    p_godot = sub.add_parser("godot-check", help="Observe a supported Godot scene and replay evidence")
    p_review = sub.add_parser("godot-review", help="Build and check an isolated candidate patch for team review")
    for command in (p_godot, p_review):
        command.add_argument("--project", type=Path, required=True)
        command.add_argument("--godot-bin", type=Path, required=True)
        command.add_argument("--scene", required=True)
        command.add_argument("--contract", type=Path, required=command is p_review)
        command.add_argument("--out", type=Path)
        command.add_argument("--approved-script-sha256")
    p_godot.add_argument("--capture-dir", type=Path, help="Save verified Godot replay frames")
    p_review.add_argument("--patch", type=Path, required=True)
    p_review.add_argument("--scene-hash", required=True)
    p_review.add_argument("--rules-hash", required=True)

    p_preflight = sub.add_parser("godot-preflight", help="Locate unsupported resources without launching Godot")
    p_preflight.add_argument("--project", type=Path, required=True)
    p_preflight.add_argument("--scene", required=True)
    p_preflight.add_argument("--approved-script-sha256")
    p_preflight.add_argument("--out", type=Path)

    p_replay = sub.add_parser("replay", help="Replay a downloaded Godot evidence bundle against trusted local source")
    p_replay.add_argument("--bundle", type=Path, required=True)
    p_replay.add_argument("--project", type=Path, required=True)
    p_replay.add_argument("--godot-bin", required=True)
    p_replay.add_argument("--approved-script-sha256")
    p_replay.add_argument("--out", type=Path)

    p_ci = sub.add_parser("ci-check", help="Collect deterministic observation evidence for changed Godot contracts")
    add_ci_arguments(p_ci)

    args = parser.parse_args()
    if args.cmd == "replay":
        try:
            data = json.loads(args.bundle.read_text(encoding="utf-8-sig"))
            bundle = ReproBundle.model_validate(data)
            snapshot = ReplaySnapshot.model_validate(data.get("godot_replay"))
            godot = which(args.godot_bin) or args.godot_bin
            outcome = replay_bundle(args.project, Path(godot), bundle, snapshot,
                                    approved_script_sha256=args.approved_script_sha256)
        except ScopeInsufficient as error:
            outcome = error.as_report()
        except (OSError, ValueError, RuntimeError) as error:
            outcome = {"status": "REPLAY_FAILED", "diagnostic": str(error)}
        payload = json.dumps(outcome, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
        return 0 if outcome["status"] == "PARITY_MATCH" else 2
    if args.cmd == "ci-check":
        return observe_ci(args)
    if args.cmd in {"godot-check", "godot-review", "godot-preflight"}:
        try:
            if args.cmd == "godot-preflight":
                level, identity = extract_scene(args.project, args.scene, approved_script_sha256=args.approved_script_sha256)
                outcome = {"status": "IN_SCOPE", "level_id": level.level_id, "identity": identity, "unsupported_nodes": []}
            else:
                raw = json.loads(args.contract.read_text(encoding="utf-8")) if args.contract else [{"type": "solvable"}]
                predicates = [Predicate.model_validate(item) for item in raw]
                if args.cmd == "godot-review":
                    patch = PatchProposal.model_validate_json(args.patch.read_text(encoding="utf-8"))
                    outcome = review_patch(args.project, args.scene, args.godot_bin, predicates, patch,
                                           args.scene_hash, args.rules_hash, approved_script_sha256=args.approved_script_sha256)
                else:
                    outcome = check_scene(args.project, args.scene, args.godot_bin, predicates,
                                          approved_script_sha256=args.approved_script_sha256,
                                          capture_dir=args.capture_dir)
        except ScopeInsufficient as error:
            outcome = error.as_report()
        except (OSError, ValueError) as error:
            if args.cmd != "godot-preflight":
                raise
            outcome = {"status": "INPUT_ERROR", "diagnostic": str(error), "unsupported_nodes": []}
        payload = json.dumps(outcome, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
        required = {"godot-review": "READY_FOR_REVIEW", "godot-preflight": "IN_SCOPE"}.get(args.cmd)
        return 2 if required and outcome["status"] != required else 0

    level = _load_level(args.level)

    if args.cmd == "baseline":
        report = verify_level(level, [Predicate(type="solvable")], base_level=level)
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if report.overall_passed else 1

    preds = compile_intent_to_predicates(level, args.intent, args.lock, edit_budget=args.budget)
    output = run_cegis_repair(level, preds, args.intent, allow_fallback=not args.no_fallback)
    payload = json.dumps(output.model_dump(mode="json"), ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0 if output.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
