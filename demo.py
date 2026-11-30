"""Run the offline bridge repair and counterexample demo on the 7x7 benchmark map."""
from pathlib import Path

from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from core.verifier import bfs_search, verify_level


def main():
    path = Path(__file__).parent / "maps" / "map01_energy_bridge.json"
    level = Level.model_validate_json(path.read_text(encoding="utf-8"))
    predicates = [
        Predicate(type="only_pass_zone", zone="lower_route"),
        Predicate(type="locked_fields", paths=["tiles[3,2].move_cost"]),
        Predicate(type="max_edit_cost", budget=3),
    ]
    detour = {
        "op": "add_entity",
        "entity": {"id": "e_patch_lower", "type": "energy_pack", "x": 2, "y": 5, "amount": 3},
    }
    baseline = bfs_search(level)
    assert baseline.status.value == "UNSAT"
    assert GridEngine(level).replay(baseline.actions)[-1]["error"]
    assert bfs_search(level, max_nodes=1).status.value == "UNKNOWN"

    lock_patch = PatchProposal(rationale="回退桥耗能", operations=[
        {"op": "set_tile_cost", "x": 3, "y": 2, "move_cost": 1},
    ])
    locked_level, _ = apply_patch(level, lock_patch)
    assert not verify_level(locked_level, predicates, patch=lock_patch, base_level=level).predicate_results[1].passed

    repair = PatchProposal(rationale="给下路补能，保留桥耗能 2", operations=[detour])
    assert not validate_patch_placement(level, repair)
    assert not check_lock_violations(repair, ["tiles[3,2].move_cost"], base_level=level)
    repaired, _ = apply_patch(level, repair)
    accepted = verify_level(repaired, predicates, patch=repair, base_level=level)
    assert accepted.overall_passed
    witness = accepted.predicate_results[0].witness_actions
    replay = GridEngine(repaired).replay(witness)
    assert replay[-1]["error"] is None and (replay[-1]["x"], replay[-1]["y"]) == level.rules.goal

    bypass = PatchProposal(rationale="误把起始能量直接拉高到 9", operations=[
        {"op": "set_rule", "field": "initial_energy", "value": 9},
    ])
    alternate, _ = apply_patch(level, bypass)
    rejected = verify_level(alternate, predicates, patch=bypass, base_level=level)
    assert not rejected.overall_passed and rejected.predicate_results[0].escape_actions
    print("Baseline: UNSAT | Node limit: UNKNOWN | Locked edit: rejected")
    print("Lower route proved:", " ".join(witness))
    print("Bypass rejected:", " ".join(rejected.predicate_results[0].escape_actions))


if __name__ == "__main__":
    main()
