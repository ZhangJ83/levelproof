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
        stream.write('[node name="Timer" type="Timer" parent="Physics"]\n')
    with pytest.raises(ScopeInsufficient, match="RigidBody2D") as error:
        extract_scene(project, AMBER)
    report = error.value.as_report()
    first, second = report["unsupported_nodes"]
    assert first["node_path"] == "Physics" and first["node_type"] == "RigidBody2D"
    assert second["node_path"] == "Physics/Timer" and second["node_type"] == "Timer"
    assert first["resource"] == second["resource"] == AMBER
    assert second["line"] == first["line"] + 1


def test_default_godot_profile_rejects_autoloads(tmp_path):
    project = tmp_path / "game"
    shutil.copytree(PILOT, project, ignore=shutil.ignore_patterns(".godot"))
    config = project / "project.godot"
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[autoload]\nUnmodelled="*res://game.gd"\n')
    with pytest.raises(ScopeInsufficient, match="autoloads") as error:
        extract_scene(project, AMBER)
    location, = error.value.as_report()["unsupported_nodes"]
    assert location["resource"] == "res://project.godot" and location["code"] == "UNSUPPORTED_AUTOLOAD"
    assert config.read_text(encoding="utf-8").splitlines()[location["line"] - 1] == "[autoload]"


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


@pytest.mark.parametrize(("case", "expected_code", "expected_gate"), [
    ("baseline", 0, "PASS"),
    ("shortcut", 2, "BLOCKED"),
    ("unsupported", 3, "UNVERIFIED"),
])
def test_rule_gate_with_real_godot_build(tmp_path, monkeypatch, case, expected_code, expected_gate):
    from deploy import ci_check
    from deploy.ci_gate import Promotion
    from deploy.gate_readiness import rule_id
    from examples.signal_dispatch.verify import SOURCE, change_case

    binary = godot_bin()
    project = tmp_path / "game"
    shutil.copytree(SOURCE, project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    folder = project / ".levelproof/contracts"
    (contract, relative), = ci_check.load_contracts(project, folder)
    predicate = next(item for item in contract.predicates if item.type == "all_win_pass_zone")
    identity = rule_id(contract.id, predicate)
    promotion = Promotion(rule_id=identity, contract_sha256=sha256((project / relative).read_bytes()).hexdigest(),
                          owner="local-control", decision_ref="local-control")
    changes = change_case(project, case)
    if case == "unsupported":
        source = project / "game.gd"
        with source.open("a", encoding="utf-8") as stream:
            stream.write("\n# A divergent runtime is outside adapter scope\n")
        changes = "game.gd"

    # Exercise enforcement on actual Godot input, with admission isolated to this test.
    monkeypatch.setattr(ci_check, "load_promotions", lambda *_: {identity: promotion})
    monkeypatch.setattr(ci_check, "git_changes", lambda *_: ("1" * 40, [changes]))
    from argparse import ArgumentParser
    parser = ArgumentParser()
    ci_check.add_arguments(parser)
    destination = tmp_path / "report"
    args = parser.parse_args([
        "--repo", str(project), "--project", ".", "--out", str(destination),
        "--godot-bin", str(binary), "--base", "base", "--head", "head",
        "--approved-script-sha256", (project / ".levelproof/runtime.sha256").read_text(encoding="utf-8").strip(),
        "--gate-policy", str(tmp_path / "policy.json"), "--gate-policy-sha256", "0" * 64,
    ])
    assert ci_check.observe(args) == expected_code
    result = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
    assert result["mode"] == "ENFORCE"
    gate, = result["rule_gates"]
    assert gate["rule_id"] == identity and gate["decision"] == expected_gate

    args.gate_policy = args.gate_policy_sha256 = None
    args.out = tmp_path / "observation"
    if case == "shortcut":
        assert ci_check.observe(args) == 0
        observed = json.loads((args.out / "summary.json").read_text(encoding="utf-8"))
        assert observed["contracts"][0]["verifier"] == "FAIL_INTENT" and observed["rule_gates"] == []


def test_capture_does_not_publish_frames_when_rendered_trace_diverges(tmp_path, monkeypatch):
    from adapters.godot import replay

    expected = [{"action": None, "energy": 3}, {"action": "E", "energy": 0}]
    checks = [{"predicate": "solvable", "kind": "DEADLOCK_BLOCKED", "steps": 1,
               "status": "PARITY_MATCH", "runtime_trace": expected}]
    monkeypatch.setattr(replay, "replay_scene",
                        lambda *args, **kwargs: [expected[0], {"action": "E", "energy": 1}])
    destination = tmp_path / "report"
    capture = replay._capture_replay(PILOT, AMBER, Path("unused"), tmp_path / "pack.pck",
                                    checks, tmp_path / "frames", destination)
    assert capture["status"] == "CAPTURE_TRACE_MISMATCH"
    assert capture["first_mismatch"]["step"] == 1
    assert not destination.exists()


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


def test_scope_lists_3d_node_and_declared_script_before_runtime_digest(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://trial.gd" id="1"]\n'
        '[node name="Trial" type="Node3D"]\n'
        'script = ExtResource("1")\n'
    )
    with pytest.raises(ScopeInsufficient, match="Node3D") as error:
        extract_scene(tmp_path, "res://main.tscn")
    assert error.value.locations[0]["declared_script"] == "res://trial.gd"
    assert error.value.locations[1]["node_path"] == "Trial"
