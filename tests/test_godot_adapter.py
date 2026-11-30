from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil

import pytest

from adapters.godot import extractor
from adapters.godot.extractor import extract_scene, ScopeInsufficient
from adapters.godot.parity_checker import expected_trace, first_divergence
from adapters.godot.patch_writer import write_review_copy
from adapters.godot.replay import check_scene, replay_scene
from core.patcher import level_sha256
from core.schema import PatchProposal, Predicate

PILOT = Path(__file__).resolve().parents[1] / "pilot/godot"
AMBER = "res://levels/amber.tscn"


def godot_bin() -> Path:
    command = os.environ.get("LEVELPROOF_GODOT_BIN")
    if not command:
        pytest.skip("set LEVELPROOF_GODOT_BIN to the Godot 4 console binary")
    return Path(command)


@pytest.mark.parametrize("name", ["amber", "crosswind", "lockgate", "sluice", "vault"])
def test_playable_pilot_win_replays_in_godot(name):
    outcome = check_scene(PILOT, f"res://levels/{name}.tscn", godot_bin(), [Predicate(type="solvable")])
    assert outcome["repro_bundle"]["overall_status"] == "PASS"
    assert [row["status"] for row in outcome["replays"]] == ["PARITY_MATCH"]
    assert outcome["replays"][0]["runtime_trace"][-1]["goal_reached"]


def test_reject_unmodelled_scene(tmp_path):
    project = tmp_path / "game"
    shutil.copytree(PILOT, project, ignore=shutil.ignore_patterns(".godot"))
    scene = project / "levels/amber.tscn"
    with scene.open("a", encoding="utf-8") as stream:
        stream.write('\n[node name="Physics" type="RigidBody2D" parent="."]\n')
    with pytest.raises(ScopeInsufficient, match="RigidBody2D"):
        extract_scene(project, AMBER)


def test_deliberate_runtime_change_is_reported_on_first_diverging_step(tmp_path, monkeypatch):
    godot = godot_bin()
    project = tmp_path / "game"
    shutil.copytree(PILOT, project, ignore=shutil.ignore_patterns(".godot"))
    script = project / "game.gd"
    altered = script.read_text(encoding="utf-8").replace("energy -= cost", "energy -= cost + 1")
    script.write_text(altered, encoding="utf-8")
    monkeypatch.setattr(extractor, "GAME_SCRIPT_SHA256", sha256(altered.encode("utf-8")).hexdigest())
    level, _ = extract_scene(project, AMBER)
    mismatch = first_divergence(expected_trace(level, ["E", "E"]), replay_scene(project, AMBER, godot, ["E", "E"]))
    assert mismatch["step"] == 1 and mismatch["field"] == "energy"


def test_deadlock_counterexample_and_isolated_review_diff(tmp_path):
    godot = godot_bin()
    base, checkout = tmp_path / "base", tmp_path / "review"
    shutil.copytree(PILOT, base, ignore=shutil.ignore_patterns(".godot"))
    rules = base / "levels/amber.json"
    data = json.loads(rules.read_text(encoding="utf-8"))
    data["rules"]["initial_energy"] = 3
    rules.write_text(json.dumps(data), encoding="utf-8")
    shutil.copytree(base, checkout)
    level, hashes = extract_scene(base, AMBER)
    predicates = [Predicate(type="solvable"), Predicate(type="locked_fields", paths=["rules.initial_energy"])]
    before = check_scene(base, AMBER, godot, predicates)
    assert before["repro_bundle"]["overall_status"] == "FAIL_DEADLOCK"
    assert any(row["status"] == "PARITY_MATCH" and row["kind"] == "DEADLOCK_BLOCKED" for row in before["replays"])
    patch = PatchProposal(rationale="Add a gallery supply without reverting the difficulty tuning",
                          base_level_sha256=level_sha256(level),
                          operations=[{"op": "add_entity", "entity": {
                              "id": "gallery_supply", "type": "energy_pack", "x": 3, "y": 1, "amount": 5,
                          }}])
    diff = write_review_copy(base, AMBER, checkout, patch, predicates, hashes["scene_sha256"], hashes["rules_sha256"])
    assert '+metadata/lp_id = "gallery_supply"' in diff
    assert extract_scene(base, AMBER)[1] == hashes
    after = check_scene(checkout, AMBER, godot, predicates)
    assert after["repro_bundle"]["overall_status"] == "PASS"
    assert all(row["status"] == "PARITY_MATCH" for row in after["replays"])
    assert extract_scene(checkout, AMBER)[0].rules.initial_energy == 3


def test_bypass_replays_in_godot():
    outcome = check_scene(PILOT, AMBER, godot_bin(), [Predicate(type="all_win_pass_zone", zone="catwalk")])
    assert outcome["repro_bundle"]["overall_status"] == "FAIL_INTENT"
    assert any(row["kind"] == "BYPASS_COUNTEREXAMPLE" and row["status"] == "PARITY_MATCH" for row in outcome["replays"])


def test_runtime_trigger_order_is_checked_with_identical_final_state(tmp_path, monkeypatch):
    project = tmp_path / "game"
    shutil.copytree(PILOT, project, ignore=shutil.ignore_patterns(".godot"))
    script = project / "game.gd"
    source = script.read_text(encoding="utf-8")
    changed = source.replace('triggers_fired.append("goal_reached")', 'triggers_fired.push_front("goal_reached")', 1)
    assert changed != source
    script.write_text(changed, encoding="utf-8")
    monkeypatch.setattr(extractor, "GAME_SCRIPT_SHA256", sha256(changed.encode("utf-8")).hexdigest())
    result = check_scene(project, AMBER, godot_bin(), [Predicate(type="solvable")])
    assert result["repro_bundle"]["overall_passed"]
    assert result["status"] == "PARITY_MISMATCH"
    trace, = result["replays"]
    assert trace["trace_protocol"] == "state+triggers-v1"
    mismatch = trace["mismatch"]
    assert mismatch["field"] == "triggers_fired" and mismatch["step"] == trace["steps"]
    assert mismatch["expected"][-1] == mismatch["actual"][0] == "goal_reached"
