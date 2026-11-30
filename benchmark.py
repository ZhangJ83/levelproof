"""Compare acceptance strategies on the 7x7 bridge and one-way benchmark maps."""
import argparse
import json
from pathlib import Path

from openai import OpenAIError

from agent.repair_loop import run_cegis_repair
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level
from scenarios import bridge_fixture, load_scenario, one_way_fixture

INTENTS = {
    "lower_only": "保留过桥耗能 2 的改动，把过桥做成死路陷阱，让下路成为唯一可通关路线。",
    "both": "保留过桥耗能 2 的改动，同时保住桥路和下路两条独立可通关路线，让玩家自由选择。",
}


def score(level: Level, patch: PatchProposal, predicates: list[Predicate]) -> dict:
    locked = [p for pred in predicates if pred.type == "locked_fields" for p in pred.paths]
    lock_viols = check_lock_violations(patch, locked, base_level=level)
    struct_errs = validate_patch_placement(level, patch)
    patched, diff = apply_patch(level, patch) if not struct_errs else (level, [])
    report = verify_level(
        patched,
        predicates,
        patch=patch,
        lock_violations=lock_viols,
        structural_errors=struct_errs,
        base_level=level,
    )
    return {
        "passed": report.overall_passed,
        "checks": {item.predicate.type: item.passed for item in report.predicate_results},
        "patch": patch.model_dump(mode="json", exclude_none=True),
        "diff": diff,
        "evidence": report.model_dump(mode="json"),
    }


def candidates(level: Level):
    bridge = next((tile for tile in level.tiles if tile.type == "bridge"), None)
    if bridge:
        yield [{"op": "set_tile_cost", "x": bridge.x, "y": bridge.y, "move_cost": 1}]
    yield [{"op": "set_rule", "field": "initial_energy", "value": level.rules.max_energy}]
    for y in range(level.height):
        for x in range(level.width):
            if any(t.x == x and t.y == y and t.type == "wall" for t in level.tiles):
                continue
            if (x, y) in (level.rules.start, level.rules.goal):
                continue
            if any(e.x == x and e.y == y for e in level.entities):
                continue
            supply = {"op": "add_entity", "entity": {
                "id": "supply", "type": "energy_pack", "x": x, "y": y, "amount": 3,
            }}
            yield [supply]
            yield [
                {"op": "add_entity", "entity": {"id": "supply_b", "type": "energy_pack", "x": 2, "y": 2, "amount": 1}},
                supply,
            ]


def first_passing(level: Level, gates: list[Predicate]):
    for operations in candidates(level):
        patch = PatchProposal(rationale="First passing candidate in the enumerated pool", operations=operations)
        if score(level, patch, gates)["passed"]:
            return patch
    return None


def run(live: bool = False) -> dict:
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
            groups[name] = score(level, patch, predicates) if patch else {"status": "no_candidate"}

        if live:
            try:
                output = run_cegis_repair(level, predicates, intent)
            except OpenAIError as error:
                groups["model_direct"] = {"status": "provider_error", "error": type(error).__name__}
                groups["full_verifier_model"] = {"success": False, "status": "provider_error"}
                results[key] = groups
                continue
            first = next((r for r in output.rounds if r.round_idx == 1), None)
            groups["model_direct"] = (
                score(level, first.proposal, predicates)
                if first
                else {"status": "invalid_output", "passed": False}
            )
            groups["full_verifier_model"] = {
                "success": output.success,
                "rounds": [r.model_dump(mode="json") for r in output.rounds],
                "rejected_outputs": output.rejected_outputs,
            }
        else:
            groups["model_direct"] = {"status": "not_run", "reason": "use --live with LLM_API_KEY"}
        results[key] = groups

    # Also verify map02 offline baseline & repair in benchmark
    ow_level = load_scenario("one_way")
    ow_preds, ow_patch = one_way_fixture()
    results["one_way"] = {"full_verifier_pool": score(ow_level, ow_patch, ow_preds)}
    if live:
        try:
            ow_out = run_cegis_repair(
                ow_level,
                ow_preds,
                "保留东侧单向门，打通西侧密道让玩家拿到红钥匙后从西侧返回开红门通关。",
            )
            first = next((r for r in ow_out.rounds if r.round_idx == 1), None)
            results["one_way"]["model_direct"] = (
                score(ow_level, first.proposal, ow_preds)
                if first
                else {"status": "invalid_output", "passed": False}
            )
            results["one_way"]["full_verifier_model"] = {
                "success": ow_out.success,
                "rounds": [r.model_dump(mode="json") for r in ow_out.rounds],
                "rejected_outputs": ow_out.rejected_outputs,
            }
        except OpenAIError as error:
            results["one_way"]["model_direct"] = {"status": "provider_error", "error": type(error).__name__}
            results["one_way"]["full_verifier_model"] = {"success": False, "status": "provider_error"}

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
