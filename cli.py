"""Minimal CLI entrypoint for LevelProof baseline check, compile, and CEGIS repair."""
from __future__ import annotations
import argparse
import json
from pathlib import Path

from adapters.godot.extractor import ScopeInsufficient
from adapters.godot.replay import check_scene
from adapters.godot.review import review_patch
from agent.intent_compiler import compile_intent_to_predicates
from agent.repair_loop import run_cegis_repair
from core.schema import Level, PatchProposal, Predicate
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
    p_godot.add_argument("--capture-dir", type=Path, help="Save verified Godot replay frames")
    p_review.add_argument("--patch", type=Path, required=True)
    p_review.add_argument("--scene-hash", required=True)
    p_review.add_argument("--rules-hash", required=True)

    args = parser.parse_args()
    if args.cmd in {"godot-check", "godot-review"}:
        contract = json.loads(args.contract.read_text(encoding="utf-8")) if args.contract else [{"type": "solvable"}]
        predicates = [Predicate.model_validate(item) for item in contract]
        try:
            if args.cmd == "godot-review":
                patch = PatchProposal.model_validate_json(args.patch.read_text(encoding="utf-8"))
                outcome = review_patch(args.project, args.scene, args.godot_bin, predicates, patch,
                                       args.scene_hash, args.rules_hash)
            else:
                outcome = check_scene(args.project, args.scene, args.godot_bin, predicates, capture_dir=args.capture_dir)
        except ScopeInsufficient as error:
            outcome = {"status": "SCOPE_INSUFFICIENT", "diagnostic": str(error)}
        payload = json.dumps(outcome, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
        return 2 if args.cmd == "godot-review" and outcome["status"] != "READY_FOR_REVIEW" else 0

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
