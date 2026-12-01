from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import repair_loop
from core.schema import Level, Predicate
from eval.benchmark_v2.author_dev import create_dev
from eval.benchmark_v2.protocol import BenchmarkTask, Manifest, task_level
from eval.benchmark_v2.run import evaluate, summarize


def test_dev_partitions_and_verdicts():
    manifest = create_dev()
    summary = summarize(evaluate(manifest, "verifier"), "verifier")
    assert len(manifest.levels) == 8 and summary["count"] == 32
    assert summary["exact_verdicts"] == 32 and summary["false_passes"] == 0
    assert summary["unknown"] == 3


def test_holdout_validator_requires_correct_size():
    manifest = create_dev().model_dump()
    manifest["split"] = "holdout"
    with pytest.raises(ValueError, match="holdout"):
        Manifest.model_validate(manifest)


def test_benchmark_does_not_load_implicit_v1_intent():
    with pytest.raises(ValueError, match="explicit v2"):
        BenchmarkTask(task_id="example", map_id="map1", tags={"bypass_escape"}, intent="old",
                      expected_verdict="FAIL_INTENT", predicates=[{"type": "must_pass_zone", "zone": "home"}])


@pytest.mark.parametrize("feedback", [False, True])
def test_budget_matched_model_trials_do_not_mix_feedback_groups(monkeypatch, feedback):
    requests = []

    def request(**options):
        requests.append([message.copy() for message in options["messages"]])
        message = SimpleNamespace(content='{"rationale":"empty test proposal","operations":[]}')
        return SimpleNamespace(choices=[SimpleNamespace(message=message)],
                               usage=SimpleNamespace(prompt_tokens=11, completion_tokens=4))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=request)))
    monkeypatch.setattr(repair_loop, "build_llm_client", lambda: (client, "test-double"))
    level = Level(level_id="blocked", name="blocked", width=2, height=1,
                  rules={"start": [0, 0], "goal": [1, 0], "initial_energy": 0})
    result = repair_loop.run_cegis_repair(level, [Predicate(type="solvable")], "restore route",
                                          max_rounds=3, allow_fallback=False, use_feedback=feedback)
    assert not result.success and len(requests) == len(result.model_requests) == 3
    assert result.model_requests[-1].completion_tokens == 4
    assert (len(requests[-1]) > len(requests[0])) is feedback


def test_rule_search_can_close_a_bypass_with_a_verified_local_patch():
    manifest = create_dev()
    task = next(task for task in manifest.tasks if task.task_id == "dev-canal-bypass")
    level = task_level(manifest, task)
    hints = repair_loop.route_diagnostics(level, task.predicates, task.max_nodes)
    candidates = repair_loop.candidate_repairs(level, task.predicates, hints, task.max_nodes)
    patch, _, _, report = candidates[0]
    assert report.overall_passed
    assert patch.operations[0].op == "set_tile"
    assert patch.operations[0].y == 3


@pytest.mark.parametrize("steps_locked", [False, True])
def test_rule_search_connects_ordered_route_and_rechecks_both_bypasses(steps_locked):
    manifest = create_dev()
    task = next(task for task in manifest.tasks if task.task_id == "dev-orchard-order")
    level = task_level(manifest, task)
    predicates = task.predicates.copy()
    if steps_locked:
        predicates.append(Predicate(type="locked_fields", paths=["rules.max_steps"]))
    hints = repair_loop.route_diagnostics(level, predicates, task.max_nodes)
    candidates = repair_loop.candidate_repairs(level, predicates, hints, task.max_nodes)
    if steps_locked:
        assert not candidates
        return
    patch, edited, _, report = candidates[0]
    assert report.overall_passed
    ordered = report.predicate_results[-1]
    assert len(ordered.witness_actions) == edited.rules.max_steps == level.rules.max_steps + 1
    assert not ordered.escape_actions
    assert sum(op.tile_type == "wall" for op in patch.operations) == 2


@pytest.mark.parametrize("key_locked", [False, True])
def test_order_repair_keeps_the_door_and_respects_the_key_position_lock(key_locked):
    manifest = create_dev()
    task = next(task for task in manifest.tasks if task.task_id == "dev-canal-order")
    level = task_level(manifest, task)
    key = next(item for item in level.entities if item.type == "key")
    predicates = task.predicates.copy()
    if key_locked:
        predicates.append(Predicate(type="locked_fields", paths=[f"entities[{key.id}].pos"]))
    hints = repair_loop.route_diagnostics(level, predicates, task.max_nodes)
    candidates = repair_loop.candidate_repairs(level, predicates, hints, task.max_nodes)
    if key_locked:
        assert not candidates
        return
    patch, edited, _, report = candidates[0]
    assert report.overall_passed
    assert any(op.op == "move_entity" and op.entity_id == key.id for op in patch.operations)
    assert [item for item in edited.entities if item.type == "door"] == [
        item for item in level.entities if item.type == "door"
    ]


def test_repair_diagnostics_respect_budget_and_terminal_goal():
    level = Level(level_id="line", name="Line", width=4, height=1,
                  rules={"start": [0, 0], "goal": [1, 0], "initial_energy": 8},
                  zones={"past_goal": [(3, 0)]})
    predicate = Predicate(type="exists_pass_zone", zone="past_goal")
    limited, = repair_loop.route_diagnostics(level, [predicate], 1)
    assert limited["status_at_max_energy"] == "UNKNOWN"
    assert limited["search_budget"] == {"expanded_nodes": 1, "max_nodes": 1}
    assert "obstacle_analysis" not in limited
    assert repair_loop._reachable_obstacle_hints(level, 1) == {
        "status": "UNKNOWN", "expanded_nodes": 1, "max_nodes": 1,
    }
    complete, = repair_loop.route_diagnostics(level, [predicate], 2)
    assert complete["status_at_max_energy"] == "UNSAT"
    assert complete["obstacle_analysis"]["reachable_cells"] == [[0, 0], [1, 0]]


def test_route_energy_hint_handles_large_energy_caps_exactly():
    level = Level(level_id="expensive", name="Expensive", width=3, height=1,
                  rules={"start": [0, 0], "goal": [2, 0], "initial_energy": 1,
                         "base_move_cost": 300_000_000, "max_energy": 1_000_000_000})
    hint, = repair_loop.route_diagnostics(level, [Predicate(type="solvable")], 10)
    assert hint["status_at_max_energy"] == "SAT"
    assert hint["minimum_start_energy_for_this_route"] == 600_000_000
    assert hint["energy_deficit"] == 599_999_999


@pytest.mark.parametrize("existing_door", [False, True])
def test_required_zone_can_gate_a_bypass_using_its_existing_key(existing_door):
    entities = [{"id": "detour_key", "type": "key", "key_id": "red", "x": 0, "y": 2}]
    if existing_door:
        entities.append({"id": "detour_door", "type": "door", "key_id": "red", "x": 1, "y": 2})
    level = Level(level_id="key-gate", name="Key gate", width=5, height=3,
                  rules={"start": [0, 0], "goal": [4, 0], "initial_energy": 10},
                  tiles=[{"x": x, "y": 1, "type": "wall"} for x in range(1, 5)]
                        + [{"x": x, "y": 2, "type": "wall"} for x in range(2, 5)],
                  zones={"vault_key": [(0, 2)]}, entities=entities)
    predicates = [Predicate(type="solvable"), Predicate(type="all_win_pass_zone", zone="vault_key"),
                  Predicate(type="locked_fields", paths=["rules.initial_energy", "entities[detour_key].pos"])]
    hints = repair_loop.route_diagnostics(level, predicates, 1_000)
    patch, edited, _, report = repair_loop.candidate_repairs(level, predicates, hints, 1_000)[0]
    assert report.overall_passed and not report.predicate_results[1].escape_actions
    operation, = patch.operations
    assert operation.op == ("move_entity" if existing_door else "add_entity")
    assert level.rules.initial_energy == edited.rules.initial_energy
    assert edited.entities[0] == level.entities[0]


@pytest.mark.parametrize("direction_locked", [False, True])
def test_distinct_route_can_change_one_way_direction_under_lock_control(direction_locked):
    level = Level(level_id="split", name="Split", width=5, height=3,
                  rules={"start": [0, 1], "goal": [4, 1], "initial_energy": 12},
                  tiles=[{"x": x, "y": 1, "type": "wall"} for x in range(1, 4)]
                        + [{"x": 2, "y": 2, "type": "one_way", "allow_dir": "W", "move_cost": 2}],
                  zones={"upper": [(2, 0)], "lower": [(2, 2)]})
    predicates = [Predicate(type="solvable"), Predicate(type="require_distinct_routes", zone_a="upper",
                  zone_b="lower", isolation_mode="edge_disjoint")]
    if direction_locked:
        predicates.append(Predicate(type="locked_fields", paths=["tiles[2,2]"]))
    candidates = repair_loop.candidate_repairs(level, predicates, repair_loop.route_diagnostics(level, predicates, 1000), 1000)
    directional = [op for patch, _, _, _ in candidates for op in patch.operations if (op.x, op.y) == (2, 2)]
    if direction_locked:
        assert not directional
    else:
        assert directional and all(op.allow_dir == "E" and op.move_cost == 2 for op in directional)


@pytest.mark.parametrize("key_locked", [False, True])
def test_deadlocked_door_can_move_existing_key_without_raising_step_limit(key_locked):
    level = Level(level_id="short-vault", name="Short vault", width=6, height=3,
                  rules={"start": [0, 0], "goal": [5, 0], "initial_energy": 12, "max_steps": 5},
                  tiles=[{"x": x, "y": 1, "type": "wall"} for x in range(1, 6)]
                        + [{"x": x, "y": 2, "type": "wall"} for x in range(1, 6)],
                  entities=[{"id": "old_key", "type": "key", "key_id": "red", "x": 0, "y": 2},
                            {"id": "gate", "type": "door", "key_id": "red", "x": 3, "y": 0}])
    locked = ["rules.max_steps", "entities[gate].pos"]
    if key_locked:
        locked.append("entities[old_key].pos")
    predicates = [Predicate(type="solvable"), Predicate(type="locked_fields", paths=locked)]
    candidates = repair_loop.candidate_repairs(level, predicates, repair_loop.route_diagnostics(level, predicates, 2000), 2000)
    if key_locked:
        assert not candidates
    else:
        patch, edited, _, report = candidates[0]
        assert report.overall_passed and edited.rules.max_steps == 5
        assert edited.entities[1] == level.entities[1]
        operation, = patch.operations
        assert operation.op == "move_entity" and operation.entity_id == "old_key"
