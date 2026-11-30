"""Minimal CLI entrypoint for LevelProof baseline check, compile, and CEGIS repair."""
from __future__ import annotations
import argparse
import json
from pathlib import Path

from agent.intent_compiler import compile_intent_to_predicates
from agent.repair_loop import run_cegis_repair
from core.schema import Level, Predicate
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

    args = parser.parse_args()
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
