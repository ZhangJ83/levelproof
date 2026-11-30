from __future__ import annotations

import pytest

from agent.intent_compiler import validate_behavioral_predicates
from core.engine import GridEngine
from core.patch_ranker import rank_candidates
from core.patcher import apply_patch, level_sha256, validate_patch_placement
from core.schema import ConstraintLock, Level, PatchProposal, Predicate, ReproBundle, SearchStatus, Tile
from core.verifier import bfs_search, verify_level
from scenarios import load_scenario


def grid(zones=None, **updates) -> Level:
    return Level(level_id="fixture", name="Test fixture", width=3, height=1, zones=zones or {},
                 rules=dict(start=(0, 0), goal=(2, 0), initial_energy=8, max_steps=8), **updates)


def bridge() -> Level:
    level = load_scenario("bridge")
    level.rules.initial_energy = 9
    return level


@pytest.mark.parametrize("kind", ["all_win_pass_zone", "only_pass_zone"])
def test_known_bypass_is_rejected(kind):
    result = verify_level(bridge(), [Predicate(type=kind, zone="lower_route")])
    assert result.overall_status == "FAIL_INTENT"
    assert result.predicate_results[0].escape_actions == ["E"] * 6
    assert result.predicate_results[0].evidence_kind == "BYPASS_COUNTEREXAMPLE"


@pytest.mark.parametrize("kind", ["exists_pass_zone", "must_pass_zone"])
def test_existence_does_not_rule_out_routes(kind):
    result = verify_level(bridge(), [Predicate(type=kind, zone="lower_route")])
    assert result.overall_passed
    assert bool(result.warnings) is (kind == "must_pass_zone")
    assert result.predicate_results[0].predicate.schema_version == ("1.0" if result.warnings else "2.0")


@pytest.mark.parametrize(("sequence", "quantifier", "passed"), [
    (["A", "B"], "all_winning", True),
    (["B", "A"], "all_winning", False),
    (["B", "A"], "exists", False),
    (["A", "A", "B"], "all_winning", False),
])
def test_order_checks_same_path_before_goal(sequence, quantifier, passed):
    level = grid({"A": [(1, 0)], "B": [(2, 0)]})
    result = verify_level(level, [Predicate(type="ordered_pass", sequence=sequence, quantifier=quantifier)])
    assert result.overall_passed is passed
    if not passed and quantifier == "all_winning":
        assert result.predicate_results[0].escape_actions == ["E", "E"]


def test_order_alternative_route_can_fail_universal():
    level = grid({"A": [(1, 0)], "B": [(1, 1)]})
    level.height = 2
    predicate = Predicate(type="ordered_pass", sequence=["A", "B"], quantifier="all_winning")
    result = verify_level(level, [predicate])
    assert result.overall_status == "FAIL_INTENT"
    assert result.predicate_results[0].witness_actions
    assert result.predicate_results[0].escape_actions == ["E", "E"]


@pytest.mark.parametrize("quantifier", ["exists", "all_winning"])
def test_joint_paths_cannot_mix_independent_witnesses(quantifier):
    level = grid({"A": [(1, 0)], "B": [(1, 1)]})
    level.rules.max_steps = 4
    level.height = 3
    level.rules.start = (0, 1)
    level.rules.goal = (2, 1)
    level.zones["B"] = [(1, 2)]
    level.tiles = [Tile(x=1, y=1, type="wall")]
    individual = [Predicate(type="exists_pass_zone", zone=z) for z in ("A", "B")]
    assert verify_level(level, individual).overall_passed
    report = verify_level(level, [Predicate(type="joint_pass_zones", zones=["A", "B"], quantifier=quantifier)])
    assert report.overall_status == "FAIL_INTENT"


def test_joint_path_can_satisfy_all_zones():
    level = grid({"A": [(1, 0)], "B": [(2, 0)]})
    assert verify_level(level, [Predicate(type="joint_pass_zones", zones=["A", "B", "A"])]).overall_passed


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_unknown_is_never_pass(limit):
    result = verify_level(grid(), [Predicate(type="solvable")], max_nodes=limit)
    assert result.overall_status == "UNKNOWN"
    assert not result.overall_passed
    assert result.predicate_results[0].evidence_kind == "UNKNOWN_EXHAUSTED"


def test_route_guard_tracks_longer_same_state_paths():
    level = grid()
    level.rules.base_move_cost = 0
    predicate = Predicate(type="route_budget_guard", max_steps=2)
    result = verify_level(level, [predicate])
    assert result.overall_status == "FAIL_INTENT"
    assert len(result.predicate_results[0].escape_actions) == 4


def test_route_guard_can_check_final_energy():
    predicate = Predicate(type="route_budget_guard", max_remaining_energy=3, quantifier="exists")
    level = grid()
    level.rules.max_steps = 2
    assert not verify_level(level, [predicate]).overall_passed


def test_result_separates_blocking_attempt_from_replay():
    level = grid()
    level.rules.initial_energy = 1
    result = bfs_search(level)
    event = result.terminal_failure_event
    assert result.status == SearchStatus.UNSAT
    assert event.step == 2
    assert event.from_coord == (1, 0) and event.to_coord == (2, 0)
    assert GridEngine(level).replay(result.actions)[-1]["error"] is None
    assert GridEngine(level).replay([*result.actions, event.attempted_action])[-1]["error"] == event.reason


def test_false_win_cannot_continue_after_reaching_goal():
    level = grid({"beyond": [(2, 0)]})
    level.rules.goal = (1, 0)
    assert not verify_level(level, [Predicate(type="exists_pass_zone", zone="beyond")]).overall_passed


def test_missing_zones_are_rejected_for_contract_and_compiler():
    predicate = Predicate(type="ordered_pass", sequence=["ghost", "missing"])
    with pytest.raises(ValueError, match="ghost"):
        verify_level(grid(), [predicate])
    with pytest.raises(ValueError, match="ghost"):
        validate_behavioral_predicates(grid(), [predicate])


def test_new_compiler_rejects_legacy_vocabulary():
    level = grid({"A": [(1, 0)]})
    predicate = Predicate(type="must_pass_zone", zone="A")
    with pytest.raises(ValueError, match="must_pass_zone"):
        validate_behavioral_predicates(level, [predicate])
    assert validate_behavioral_predicates(level, [predicate], allow_legacy=True) == [predicate]


def test_stale_patch_is_never_applied():
    level = grid()
    patch = PatchProposal(rationale="case", base_level_sha256=level_sha256(level))
    level.rules.initial_energy += 1
    assert validate_patch_placement(level, patch) == ["CONFLICT_STALE_LEVEL"]
    with pytest.raises(ValueError, match="CONFLICT_STALE_LEVEL"):
        apply_patch(level, patch)
    assert verify_level(level, [Predicate(type="solvable")], patch=patch).overall_status == "CONFLICT_STALE_LEVEL"


def supply_patch(level, x=1, y=0):
    return PatchProposal(rationale="case", base_level_sha256=level_sha256(level),
                         operations=[{"op": "add_entity", "entity": {
                             "id": "p", "type": "energy_pack", "x": x, "y": y, "amount": 2}}])


@pytest.mark.parametrize("kind", ["immutable_tile_behavior", "no_compensate_adjacent"])
def test_scope_lock_rejects_compensation(kind):
    level = grid()
    patch = supply_patch(level)
    updated, _ = apply_patch(level, patch)
    lock_x = 1 if kind == "immutable_tile_behavior" else 0
    predicate = Predicate(type="locked_fields", constraint_locks=[ConstraintLock(type=kind, x=lock_x, y=0)])
    result = verify_level(updated, [predicate], patch=patch, base_level=level)
    assert result.overall_status == "FAIL_LOCK"
    assert result.patch_applied is None


def test_patch_summary_has_candidate_scope_and_stable_hashes():
    level = grid()
    patch = supply_patch(level)
    updated, diff = apply_patch(level, patch)
    report = verify_level(updated, [Predicate(type="solvable")], patch=patch, base_level=level)
    ranked = rank_candidates(level, [(patch, updated, diff, report)], [], 100)
    bundle = ranked[0][3]
    assert bundle.base_level_sha256 == level_sha256(level)
    assert bundle.patched_level_sha256 == level_sha256(updated)
    assert bundle.blast_radius_summary["optimality"] == "BEST_AMONG_CANDIDATES (N=1)"
    assert ReproBundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_old_bundle_remains_readable():
    result = ReproBundle(level_id="old", random_seed=42, initial_state={},
                         search_budget={}, overall_passed=True, predicate_results=[])
    assert result.bundle_version == "1.0"


@pytest.mark.parametrize("mode", ["zone_exclusive", "edge_disjoint", "supply_independent"])
def test_two_routes_modes_report_why_they_pass(mode):
    level = grid({"A": [(1, 0)], "B": [(1, 2)]})
    level.height = 3
    level.rules.start = (0, 1)
    level.rules.goal = (2, 1)
    level.tiles = [Tile(x=1, y=1, type="wall")]
    predicate = Predicate(type="require_distinct_routes", zone_a="A", zone_b="B", isolation_mode=mode)
    report = verify_level(level, [predicate])
    assert report.overall_passed
    assert mode in report.predicate_results[0].diagnostic
    assert report.predicate_results[0].secondary_actions


def test_report_does_not_certify_unrelated_level():
    level = grid()
    patch = supply_patch(level)
    assert verify_level(level, [Predicate(type="solvable")], patch=patch, base_level=level).overall_status == "FAIL_PATCH_INVALID"
