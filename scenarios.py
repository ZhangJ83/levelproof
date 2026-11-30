"""Offline fixtures for the two 7x7 LevelProof benchmark maps."""
from pathlib import Path

from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate, SearchStatus
from core.verifier import bfs_search, verify_level

MAPS = Path(__file__).parent / "maps"

MAP_FILES = {
    "bridge": "map01_energy_bridge.json",
    "map01_energy_bridge": "map01_energy_bridge.json",
    "one_way": "map02_key_oneway.json",
    "map02_key_oneway": "map02_key_oneway.json",
}

PRESET_INTENTS = {
    "bridge": {
        "lower_only": "保留过桥耗能 2 的改动，把过桥做成死路陷阱，让下路成为唯一可通关路线。",
        "both": "保留过桥耗能 2 的改动，同时保住桥路和下路两条独立可通关路线，让玩家自由选择。",
    },
    "one_way": {
        "west_return": "保留这扇单向门，但必须保证玩家拿完红钥匙后能顺利通过西侧密道返回并开红门通关。",
    },
}


def load_scenario(name: str) -> Level:
    if name not in MAP_FILES:
        raise ValueError(f"Unknown scenario: {name}")
    path = MAPS / MAP_FILES[name]
    return Level.model_validate_json(path.read_text(encoding="utf8"))


def bridge_fixture(intent: str) -> tuple[list[Predicate], PatchProposal]:
    predicates = [
        Predicate(type="solvable"),
        Predicate(type="locked_fields", paths=["tiles[3,2].move_cost"]),
        Predicate(type="max_edit_cost", budget=3),
    ]
    lower_supply = {
        "op": "add_entity",
        "entity": {"id": "e_patch_lower", "type": "energy_pack", "x": 2, "y": 5, "amount": 3},
    }
    if intent == "lower_only":
        predicates.append(Predicate(type="only_pass_zone", zone="lower_route"))
        operations = [lower_supply]
    elif intent == "both":
        predicates.append(Predicate(type="require_distinct_routes", zone_a="bridge_route", zone_b="lower_route"))
        bridge_supply = {
            "op": "add_entity",
            "entity": {"id": "e_patch_bridge", "type": "energy_pack", "x": 2, "y": 2, "amount": 1},
        }
        operations = [bridge_supply, lower_supply]
    else:
        raise ValueError(f"Unknown bridge intent: {intent}")
    return predicates, PatchProposal(rationale="Offline fixture", operations=operations)


def one_way_fixture() -> tuple[list[Predicate], PatchProposal]:
    predicates = [
        Predicate(type="solvable"),
        Predicate(type="ordered_pass", sequence=["key_route", "west_passage"]),
        Predicate(type="only_pass_zone", zone="west_passage"),
        Predicate(type="locked_fields", paths=["tiles[4,2]", "entities[k1]", "entities[d1]"]),
        Predicate(type="max_edit_cost", budget=3),
    ]
    patch = PatchProposal(
        rationale="保留东侧单向门，打通西侧密道 (1,2) 作为单向返回通道",
        operations=[{"op": "set_tile", "x": 1, "y": 2, "tile_type": "one_way", "allow_dir": "S"}],
    )
    return predicates, patch


def verify_fixture(level: Level, predicates: list[Predicate], patch: PatchProposal):
    before = bfs_search(level)
    assert before.status == SearchStatus.UNSAT
    assert GridEngine(level).replay(before.actions)[-1]["error"]
    locked = [p for pred in predicates if pred.type == "locked_fields" for p in pred.paths]
    lock_viols = check_lock_violations(patch, locked, base_level=level)
    struct_errs = validate_patch_placement(level, patch)
    repaired, _ = apply_patch(level, patch)
    report = verify_level(
        repaired,
        predicates,
        patch=patch,
        lock_violations=lock_viols,
        structural_errors=struct_errs,
        base_level=level,
    )
    assert report.overall_passed
    assert GridEngine(repaired).replay(report.predicate_results[0].witness_actions)[-1]["error"] is None
    return repaired, report


def main():
    bridge = load_scenario("bridge")
    lower_predicates, lower_patch = bridge_fixture("lower_only")
    both_predicates, both_patch = bridge_fixture("both")
    verify_fixture(bridge, lower_predicates, lower_patch)
    both_level, _ = verify_fixture(bridge, both_predicates, both_patch)
    counterexample = verify_level(both_level, lower_predicates, patch=both_patch, base_level=bridge).predicate_results[-1]
    assert not counterexample.passed and counterexample.escape_actions
    print("Bridge (7x7): two distinct verified repairs; lower-only counterexample:",
          " ".join(counterexample.escape_actions))

    one_way = load_scenario("one_way")
    ow_predicates, ow_patch = one_way_fixture()
    _, report = verify_fixture(one_way, ow_predicates, ow_patch)
    print("Key and one-way gate (7x7): verified repair:",
          " ".join(report.predicate_results[0].witness_actions))


if __name__ == "__main__":
    main()
