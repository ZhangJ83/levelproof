from __future__ import annotations
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.llm_client import extract_json
from app.server import app
from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import PatchProposal, Predicate, SearchStatus
from core.verifier import bfs_search, verify_level
from scenarios import bridge_fixture, load_scenario, one_way_fixture


def test_deterministic_replay_and_seed():
    lvl = load_scenario("bridge")
    preds, patch = bridge_fixture("lower_only")
    repaired, _ = apply_patch(lvl, patch)
    report = verify_level(repaired, preds, patch=patch, base_level=lvl)
    assert report.overall_passed
    actions = report.predicate_results[0].witness_actions
    trace1 = GridEngine(repaired).replay(actions)
    trace2 = GridEngine(repaired).replay(actions)
    assert trace1 == trace2
    assert trace1[-1]["error"] is None
    assert (trace1[-1]["x"], trace1[-1]["y"]) == repaired.rules.goal


def test_unknown_on_node_budget_exhausted():
    lvl = load_scenario("bridge")
    res = bfs_search(lvl, max_nodes=1)
    assert res.status == SearchStatus.UNKNOWN
    report = verify_level(lvl, [Predicate(type="solvable")], max_nodes=1)
    assert not report.overall_passed
    assert report.overall_status == "UNKNOWN"
    assert report.predicate_results[0].status == SearchStatus.UNKNOWN


def test_only_pass_zone_catches_north_and_bridge_escape():
    lvl = load_scenario("bridge")
    preds, _ = bridge_fixture("lower_only")
    naive_patch = PatchProposal(
        rationale="全局提高初始能量到 9",
        operations=[{"op": "set_rule", "field": "initial_energy", "value": 9}],
    )
    edited, _ = apply_patch(lvl, naive_patch)
    report = verify_level(edited, preds, patch=naive_patch, base_level=lvl)
    assert not report.overall_passed
    only_report = [r for r in report.predicate_results if r.predicate.type == "only_pass_zone"][0]
    assert not only_report.passed
    assert len(only_report.escape_actions) > 0


def test_require_distinct_routes_produces_two_independent_witnesses():
    lvl = load_scenario("bridge")
    preds, patch = bridge_fixture("both")
    repaired, _ = apply_patch(lvl, patch)
    report = verify_level(repaired, preds, patch=patch, base_level=lvl)
    assert report.overall_passed
    distinct_rep = [r for r in report.predicate_results if r.predicate.type == "require_distinct_routes"][0]
    assert len(distinct_rep.witness_actions) > 0
    assert len(distinct_rep.secondary_actions) > 0
    assert (3, 2) in distinct_rep.witness_coords
    assert (3, 2) not in distinct_rep.secondary_coords


def test_lock_and_placement_validation():
    ow = load_scenario("one_way")
    collide = PatchProposal(
        rationale="在锁定钥匙坐标重叠放置新实体",
        operations=[{"op": "add_entity", "entity": {"id": "fake_k", "type": "key", "x": 3, "y": 1, "key_id": "red"}}],
    )
    assert check_lock_violations(collide, ["entities[k1]"], base_level=ow)
    assert validate_patch_placement(ow, collide)

    on_wall = PatchProposal(
        rationale="把能量包放到墙上",
        operations=[{"op": "add_entity", "entity": {"id": "bad_e", "type": "energy_pack", "x": 0, "y": 0, "amount": 2}}],
    )
    assert validate_patch_placement(ow, on_wall)


def test_one_way_west_secret_passage_excludes_middle_shortcut():
    ow = load_scenario("one_way")
    preds, good_patch = one_way_fixture()
    good_lvl, _ = apply_patch(ow, good_patch)
    assert verify_level(good_lvl, preds, patch=good_patch, base_level=ow).overall_passed

    wrong_shortcut = PatchProposal(
        rationale="开中间 (2,2) 而不是西侧密道",
        operations=[{"op": "set_tile", "x": 2, "y": 2, "tile_type": "floor"}],
    )
    bad_lvl, _ = apply_patch(ow, wrong_shortcut)
    rep = verify_level(bad_lvl, preds, patch=wrong_shortcut, base_level=ow)
    assert not rep.overall_passed
    assert rep.overall_status == "FAIL_INTENT"


def test_extract_json_handles_think_blocks_with_braces():
    raw = '<think>Consider {"draft": 1} first.\nThen refine.</think>\n```json\n{"predicates": [{"type": "solvable"}]}\n```'
    parsed = extract_json(raw)
    assert parsed == {"predicates": [{"type": "solvable"}]}


@pytest.mark.timeout(2)
def test_fastapi_endpoints(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    client = TestClient(app)

    r_root = client.get("/")
    assert r_root.status_code == 200
    assert "LevelProof" in r_root.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["llm_configured"] is False

    r_levels = client.get("/api/levels")
    assert r_levels.status_code == 200
    assert "bridge" in r_levels.json()["levels"]
    assert "one_way" in r_levels.json()["levels"]

    for mode in ("lower_only", "both", "one_way"):
        r_eval = client.get(f"/api/evaluate?mode={mode}&cost=2")
        assert r_eval.status_code == 200
        body = r_eval.json()
        assert body["before_status"] == "UNSAT"
        assert body["report"]["overall_passed"] is True
        if mode == "both":
            assert body["secondary_trace"] is not None

    r_compile_no_key = client.post("/api/compile", json={"mode": "lower_only", "cost": 2, "intent": "只走下路"})
    assert r_compile_no_key.status_code == 503
    assert "LLM_API_KEY" in r_compile_no_key.json()["detail"]

    lvl = load_scenario("bridge")
    r_base = client.post("/api/baseline", json={"level": lvl.model_dump(mode="json")})
    assert r_base.status_code == 200
    assert r_base.json()["before_status"] == "UNSAT"
    assert r_base.json()["repro_bundle"]["overall_status"] == "FAIL_DEADLOCK"



def test_compile_and_repair_keep_reviewed_position_locks_and_stricter_budget(monkeypatch):
    from app import server

    level = load_scenario("bridge")
    payload = {"level": level.model_dump(mode="json"), "intent": "保留此格", "edit_budget": 3,
               "locked_fields": ["tiles[3,2].move_cost"],
               "constraint_locks": [{"type": "immutable_tile_behavior", "x": 3, "y": 2}]}
    monkeypatch.setenv("LLM_API_KEY", "compile-control")
    monkeypatch.setattr(server, "compile_intent_to_predicates", lambda *_args, **_kw: [
        Predicate(type="solvable"), Predicate(type="max_edit_cost", budget=3),
    ])
    with TestClient(app) as client:
        compiled = client.post("/api/compile", json=payload)
        assert compiled.status_code == 200
        predicates = compiled.json()["predicates"]
        lock = next(item for item in predicates if item["type"] == "locked_fields")
        assert lock["paths"] == ["tiles[3,2].move_cost"]
        assert lock["constraint_locks"][0]["type"] == "immutable_tile_behavior"
        predicates.append({"type": "max_edit_cost", "budget": 0})
        monkeypatch.delenv("LLM_API_KEY")
        reviewed = client.post("/api/repair", json={**payload, "constraint_locks": [], "predicates": predicates})
        assert reviewed.status_code == 200
        rules = {row["predicate"]["type"]: row["predicate"] for row in reviewed.json()["report"]["predicate_results"]}
        assert rules["locked_fields"]["paths"] == lock["paths"]
        assert rules["locked_fields"]["constraint_locks"] == lock["constraint_locks"]
        assert rules["max_edit_cost"]["budget"] == 0
        bad = {**payload, "predicates": predicates, "constraint_locks": [{"type": "immutable_tile_behavior", "x": 99, "y": 2}]}
        assert client.post("/api/repair", json=bad).status_code == 422
