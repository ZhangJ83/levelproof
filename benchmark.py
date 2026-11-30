"""Compare acceptance strategies on the same broken bridge map."""
import argparse
import json
from pathlib import Path

from openai import OpenAIError

from agent.repair_loop import run_cegis_repair
from core.patcher import apply_patch
from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level
from scenarios import bridge_fixture, load_scenario

INTENTS = {"lower_only": "只能走下路通关", "both": "桥路和下路各自可独立通关"}


def score(level, patch, predicates):
    patched, diff = apply_patch(level, patch)
    report = verify_level(patched, predicates, patch=patch)
    return {
        "passed": report.overall_passed,
        "checks": {item.predicate.type: item.passed for item in report.predicate_results},
        "patch": patch.model_dump(mode="json", exclude_none=True),
        "diff": diff,
        "evidence": report.model_dump(mode="json"),
    }


def candidates(level: Level):
    bridge = next(tile for tile in level.tiles if tile.type == "bridge")
    yield [{"op": "set_tile_cost", "x": bridge.x, "y": bridge.y, "move_cost": 1}]
    for y in range(level.height):
        for x in range(level.width):
            if (x, y) in (level.rules.start, level.rules.goal):
                continue
            supply = {"op": "add_entity", "entity": {
                "id": "supply", "type": "energy_pack", "x": x, "y": y, "amount": 3,
            }}
            yield [supply]
    for y in range(level.height):
        for x in range(level.width):
            if (x, y) in (level.rules.start, level.rules.goal):
                continue
            yield [
                {"op": "set_rule", "field": "initial_energy", "value": 5},
                {"op": "add_entity", "entity": {
                    "id": "supply", "type": "energy_pack", "x": x, "y": y, "amount": 3,
                }},
            ]


def first_passing(level, gates):
    for operations in candidates(level):
        patch = PatchProposal(rationale="First passing candidate in the enumerated pool",
                              operations=operations)
        if score(level, patch, gates)["passed"]:
            return patch
    return None


def run(live=False):
    level = load_scenario("bridge")
    results = {}
    for key, intent in INTENTS.items():
        predicates, _ = bridge_fixture(key)
        solvable = [Predicate(type="solvable")]
        locks = [item for item in predicates if item.type in ("locked_fields", "max_edit_cost")]
        groups = {}
        for name, gates in (
            ("solvability_only", solvable),
            ("locked_without_intent", solvable + locks),
            ("full_verifier_pool", predicates),
        ):
            patch = first_passing(level, gates)
            groups[name] = score(level, patch, predicates) if patch else {"status":"no_candidate"}

        if live:
            # Same prompt and validator as the full repair. Evaluate its first reply
            # independently of whether the validator would have accepted it.
            try:
                output = run_cegis_repair(level, predicates, intent)
            except OpenAIError as error:
                groups["model_direct"] = {"status": "provider_error", "error": type(error).__name__}
                groups["full_verifier_model"] = {"success": False, "status": "provider_error"}
                results[key] = groups
                continue
            first = next((r for r in output.rounds if r.round_idx == 1), None)
            groups["model_direct"] = (score(level, first.proposal, predicates) if first else
                                      {"status": "invalid_output", "passed": False})
            groups["full_verifier_model"] = {
                "success": output.success,
                "rounds": [r.model_dump(mode="json") for r in output.rounds],
                "rejected_outputs": output.rejected_outputs,
            }
        else:
            groups["model_direct"] = {"status":"not_run", "reason":"use --live with LLM_API_KEY"}
        results[key] = groups
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    data = json.dumps(run(args.live), ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(data + "\n", encoding="utf8")
    else:
        print(data)


if __name__ == "__main__":
    main()
