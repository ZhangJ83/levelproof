"""Offline fixtures for the two LevelProof maps."""
from pathlib import Path

from core.engine import GridEngine
from core.patcher import apply_patch
from core.schema import Level, PatchProposal, Predicate, SearchStatus
from core.verifier import bfs_search, verify_level

MAPS = Path(__file__).parent / "maps"


def load_scenario(name: str) -> Level:
    files = {"bridge": "map01_energy_bridge.json", "one_way": "map02_one_way_key.json"}
    return Level.model_validate_json((MAPS / files[name]).read_text(encoding="utf8"))


def bridge_fixture(intent: str) -> tuple[list[Predicate], PatchProposal]:
    predicates = [
        Predicate(type="solvable"),
        Predicate(type="locked_fields", paths=["tiles[2,0].move_cost"]),
        Predicate(type="max_edit_cost", budget=3),
    ]
    operations = [{"op": "add_entity", "entity": {
        "id": "lower_energy", "type": "energy_pack", "x": 2, "y": 1, "amount": 3,
    }}]
    if intent == "lower_only":
        predicates.append(Predicate(type="only_pass_zone", zone="lower_route"))
    elif intent == "both":
        predicates.append(Predicate(type="require_distinct_routes", zone_a="bridge", zone_b="lower_route"))
        operations.append({"op": "set_rule", "field": "initial_energy", "value": 5})
    else:
        raise ValueError(f"Unknown bridge intent: {intent}")
    return predicates, PatchProposal(rationale="Offline fixture", operations=operations)


def verify_fixture(level: Level, predicates: list[Predicate], patch: PatchProposal):
    before = bfs_search(level)
    assert before.status == SearchStatus.UNSAT
    assert GridEngine(level).replay(before.actions)[-1]["error"]
    repaired, _ = apply_patch(level, patch)
    report = verify_level(repaired, predicates, patch=patch)
    assert report.overall_passed
    assert GridEngine(repaired).replay(report.predicate_results[0].witness_actions)[-1]["error"] is None
    return repaired, report


def main():
    bridge = load_scenario("bridge")
    lower_predicates, lower_patch = bridge_fixture("lower_only")
    both_predicates, both_patch = bridge_fixture("both")
    verify_fixture(bridge, lower_predicates, lower_patch)
    both_level, _ = verify_fixture(bridge, both_predicates, both_patch)
    counterexample = verify_level(both_level, lower_predicates, patch=both_patch).predicate_results[-1]
    assert not counterexample.passed and counterexample.escape_actions
    print("Bridge: two distinct verified repairs; lower-only counterexample:",
          " ".join(counterexample.escape_actions))

    one_way = load_scenario("one_way")
    repair = PatchProposal(rationale="Correct the one-way entry", operations=[
        {"op": "set_tile", "x": 2, "y": 1, "tile_type": "one_way", "allow_dir": "E"},
    ])
    _, report = verify_fixture(one_way, [
        Predicate(type="solvable"),
        Predicate(type="only_pass_zone", zone="key_route"),
        Predicate(type="locked_fields", paths=["entities[key]", "entities[door]"]),
    ], repair)
    print("Key and one-way gate: verified repair:",
          " ".join(report.predicate_results[0].witness_actions))


if __name__ == "__main__":
    main()
