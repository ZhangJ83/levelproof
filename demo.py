"""Run the offline bridge repair and counterexample demo."""
from pathlib import Path

from core.engine import GridEngine
from core.patcher import apply_patch
from core.schema import Level, PatchProposal, Predicate
from core.verifier import bfs_search, verify_level


def main():
    path = Path(__file__).parent / "maps" / "map01_energy_bridge.json"
    level = Level.model_validate_json(path.read_text(encoding="utf-8"))
    predicates = [
        Predicate(type="only_pass_zone", zone="lower_route"),
        Predicate(type="locked_fields", paths=["tiles[2,0].move_cost"]),
        Predicate(type="max_edit_cost", budget=3),
    ]
    detour = {"op": "add_entity", "entity": {
        "id": "lower_energy", "type": "energy_pack", "x": 2, "y": 1, "amount": 3,
    }}
    baseline = bfs_search(level)
    assert baseline.status.value == "UNSAT"
    assert GridEngine(level).replay(baseline.actions)[-1]["error"]
    assert bfs_search(level, max_nodes=1).status.value == "UNKNOWN"

    lock_patch = PatchProposal(rationale="回退桥耗能", operations=[
        {"op": "set_tile_cost", "x": 2, "y": 0, "move_cost": 1},
    ])
    locked_level, _ = apply_patch(level, lock_patch)
    assert not verify_level(locked_level, predicates, patch=lock_patch).predicate_results[1].passed

    repair = PatchProposal(rationale="给下路补能，保留桥耗能", operations=[detour])
    repaired, _ = apply_patch(level, repair)
    accepted = verify_level(repaired, predicates, patch=repair)
    assert accepted.overall_passed
    witness = accepted.predicate_results[0].witness_actions
    replay = GridEngine(repaired).replay(witness)
    assert replay[-1]["error"] is None and (replay[-1]["x"], replay[-1]["y"]) == level.rules.goal

    bypass = PatchProposal(rationale="额外提高初始能量", operations=[
        detour, {"op": "set_rule", "field": "initial_energy", "value": 5},
    ])
    alternate, _ = apply_patch(level, bypass)
    rejected = verify_level(alternate, predicates, patch=bypass)
    assert not rejected.overall_passed and rejected.predicate_results[0].escape_actions
    print("Baseline: UNSAT | Node limit: UNKNOWN | Locked edit: rejected")
    print("Lower route proved:", " ".join(witness))
    print("Bridge bypass rejected:", " ".join(rejected.predicate_results[0].escape_actions))


if __name__ == "__main__":
    main()
