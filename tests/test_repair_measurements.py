from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.schema import Level, PatchProposal, Predicate
from eval.benchmark_v2 import repair_trials
from eval.benchmark_v2.repair_evidence import audit_patch


def test_hybrid_request_cap_is_three(monkeypatch):
    def repair_stub(*args, **kwargs):
        assert kwargs["max_rounds"] == 3
        return SimpleNamespace(success=False, rounds=[], model_requests=[], candidate_search_ms=0,
                               transport_error=None)

    monkeypatch.setattr(repair_trials, "run_cegis_repair", repair_stub)
    task = SimpleNamespace(predicates=[], intent="test", max_nodes=10)
    result = repair_trials.run_group("hybrid", None, task, 5)
    assert result["request_cap"] == 3
    assert result["godot_replay_ms"] is None


def test_impact_comparison_needs_distinct_viable_candidates():
    def row(group, operation, lost, *, verified=True):
        return {"id": "case", "trial": 1, "group": group, "success": True, "godot_verified": verified,
                "selected_patch": {"operations": [operation]},
                "impact": {"unverified_zones": [], "new_unintended_routes_opened": [],
                           "broken_legacy_solutions": lost, "touched_zones": []}}

    worse = row("single_shot", {"op": "bad-impact"}, ["old path"])
    better = row("cegis", {"op": "limited"}, [])
    failed = row("hybrid", {"op": "cannot-build"}, [], verified=False)
    unknown = row("rule_search", {"op": "goal-unexplored"}, [])
    unknown["impact"]["goal_witness"] = {"unverified": True}
    repair_trials.annotate_impact_comparison([worse, better, failed, unknown])
    assert worse["blast_radius_win"] is False and better["blast_radius_win"] is True
    assert "blast_radius_win" not in failed and "blast_radius_win" not in unknown


def test_compile_times_bind_to_exact_corpus(tmp_path):
    report = tmp_path / "report.json"
    report.write_text('{"stage":"compiler","manifest_sha256":"actual","tasks":[{"id":"case","compile_ms":12}]}')
    assert repair_trials.read_compile_times(report, "actual", {"case"}) == {"case": 12}
    with pytest.raises(ValueError, match="same registered corpus"):
        repair_trials.read_compile_times(report, "other", {"case"})
    with pytest.raises(ValueError, match="every task"):
        repair_trials.read_compile_times(report, "actual", {"case", "missing"})


def test_godot_audit_replays_repair_and_checks_explicit_locks():
    binary = os.environ.get("LEVELPROOF_GODOT_BIN")
    if not binary:
        pytest.skip("Godot executable not configured")

    base = Level(level_id="repair-audit-test", name="Repair Audit", width=4, height=1,
                 rules={"start": [0, 0], "goal": [3, 0], "initial_energy": 1})
    predicates = [Predicate(type="solvable"), Predicate(type="locked_fields", paths=["rules.initial_energy"])]
    local_pack = PatchProposal(rationale="Keep original energy", operations=[
        {"op": "add_entity", "entity": {"id": "pack", "type": "energy_pack", "x": 1, "y": 0, "amount": 3}}
    ])
    accepted = audit_patch(base, local_pack, predicates, 200, Path(binary))
    assert accepted["godot_verified"] and accepted["finally_applied"]
    assert accepted["final_applied_lock_violation"] is False
    assert accepted["godot_replayed_steps"] == 3

    unlock = PatchProposal(rationale="Wrong repair", operations=[{"op": "set_rule", "field": "initial_energy", "value": 4}])
    rejected = audit_patch(base, unlock, predicates, 200, Path(binary))
    assert not rejected["godot_verified"] and rejected["final_applied_lock_violation"] is True
    assert rejected["godot_export_ms"] is None



def test_godot_failure_and_model_error_stay_in_repair_denominator(monkeypatch):
    patch = PatchProposal(rationale="Verified abstract candidate", operations=[
        {"op": "set_tile", "x": 1, "y": 0, "tile_type": "floor"}
    ])
    proposal = SimpleNamespace(patch_applied=patch, overall_passed=True, blast_radius_summary=None)
    monkeypatch.setattr(repair_trials, "route_diagnostics", lambda *args: [])
    monkeypatch.setattr(repair_trials, "candidate_repairs", lambda *args: [[None, None, None, proposal]])
    monkeypatch.setattr(repair_trials, "audit_patch", lambda *args: {"godot_verified": False})
    task = SimpleNamespace(predicates=[], intent="test", max_nodes=10)
    failed = repair_trials.run_group("rule_search", None, task, 3, godot=Path("fixture"), compile_ms=2)
    assert failed["deterministic_candidate_found"] and not failed["success"]
    assert failed["end_to_end_ms"] >= 2

    passing = {**failed, "godot_verified": True, "success": True}
    summary = repair_trials.summarize_group([
        {**passing, "trial": 1},
        {**failed, "trial": 1},
        {"trial": 2, "run_error": "APITimeoutError", "end_to_end_ms": 25},
    ])
    assert summary["trial_rate_mean"] == 0.25
    assert summary["attempted"] == 3 and summary["successful_repairs"] == 1
    assert summary["timings"]["end_to_end_ms"]["measured"] == 3
    assert summary["per_trial"][-1] == {"trial": 2, "attempted": 1, "successful": 0}


def test_model_fault_reports_prior_proposal_and_failed_request(monkeypatch):
    from httpx import Request
    from openai import APIConnectionError
    from agent import repair_loop

    base = Level(level_id="transport-test", name="Transport test", width=4, height=1,
                 rules={"start": [0, 0], "goal": [3, 0], "initial_energy": 1})
    count = 0

    def create(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise APIConnectionError(request=Request("POST", "http://127.0.0.1/v1/chat/completions"))
        choice = SimpleNamespace(message=SimpleNamespace(
            content='{"rationale":"Still too little energy","operations":[{"op":"set_rule","field":"initial_energy","value":2}]}'))
        return SimpleNamespace(choices=[choice], usage=SimpleNamespace(prompt_tokens=30, completion_tokens=12))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(repair_loop, "build_llm_client", lambda: (client, "test-model"))
    task = SimpleNamespace(predicates=[Predicate(type="solvable")], intent="Repair the route", max_nodes=100)
    row = repair_trials.run_group("cegis", base, task, 3)
    assert row["run_error"] == "APIConnectionError" and not row["success"]
    assert row["model_calls"] == 2 and row["model_responses"] == 1
    assert row["valid_schema_proposal_count"] == 1
    assert row["token_cost"] is None and row["prompt_tokens"] is None
    result = repair_trials.summarize_group([{**row, "trial": 1}])
    assert result["model_request_errors"] == 1 and result["valid_schema_proposal_rate"] == 1


@pytest.mark.parametrize("returned_model", ["registered", "different", None])
def test_identity_in_compiler_handoff_and_repair_uses_actual_http_reply(monkeypatch, tmp_path, returned_model):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Thread

    from eval.benchmark_v2 import run
    from eval.benchmark_v2.author_dev import create_dev

    received = []

    class ModelEndpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(request["model"])
            completion = {"predicates": []} if len(received) == 1 else {
                "rationale": "Keep the original initial energy",
                "operations": [{"op": "add_entity", "entity": {
                    "type": "energy_pack", "id": "pack", "x": 1, "y": 0, "amount": 3}}],
            }
            result = {"model": returned_model, "choices": [{"message": {"content": json.dumps(completion)}}]}
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    dev = create_dev()
    manifest = SimpleNamespace(split="holdout", tasks=dev.tasks[:1], levels=dev.levels)
    base = Level(level_id="model-test", name="Model test", width=4, height=1,
                 rules={"start": [0, 0], "goal": [3, 0], "initial_energy": 1})
    task = SimpleNamespace(predicates=[Predicate(type="solvable")], intent="Repair", max_nodes=100)
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint) as endpoint:
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{endpoint.server_port}/v1")
        monkeypatch.setenv("LLM_MODEL", "request-alias")
        monkeypatch.setenv("LLM_API_KEY", "local-control")
        worker = Thread(target=endpoint.serve_forever, daemon=True)
        worker.start()
        try:
            compiled, = run.evaluate(manifest, "compiler", expected_response_model="registered")
            repaired = repair_trials.run_group("single_shot", base, task, 3, expected_response_model="registered")
        finally:
            endpoint.shutdown()
            worker.join()

    assert received == ["request-alias"] * 2
    assert compiled["response_models"] == repaired["response_models"] == [returned_model]
    expected = returned_model == "registered"
    assert compiled["model_identity_verified"] == repaired["model_identity_verified"] == expected
    assert repaired["deterministic_candidate_found"] and repaired["success"] == expected
    report = tmp_path / "compiler.json"
    report.write_text(json.dumps({"stage": "compiler", "manifest_sha256": "fixture", "tasks": [compiled],
                                  "expected_response_model": "registered"}), encoding="utf-8")
    if expected:
        assert repair_trials.read_compile_times(report, "fixture", {compiled["id"]}, expected_response_model="registered")
    else:
        assert repaired["run_error"] == "MODEL_IDENTITY_UNVERIFIED"
        with pytest.raises(ValueError, match="same expected response model"):
            repair_trials.read_compile_times(report, "fixture", {compiled["id"]}, expected_response_model="registered")


def test_checkpoint_preserves_finished_trials_and_rejects_different_configuration(tmp_path):
    from eval.benchmark_v2.checkpoint import TrialCheckpoint

    file = tmp_path / "private.sqlite"
    original = TrialCheckpoint(file, {"software_sha256": "fixed", "budget": 3, "trials": 1})
    first = ("case", 1, "rule_search")
    second = ("case", 1, "cegis")
    recorded = {"success": True, "deterministic_ms": 4}
    assert original.run_trial(first, lambda: recorded) == (recorded, False)

    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        original.run_trial(second, interrupted)

    resumed = TrialCheckpoint(file, {"trials": 1, "software_sha256": "fixed", "budget": 3})
    assert resumed.run_trial(first, lambda: pytest.fail("a finished trial should not run again")) == (recorded, True)
    failed = {"run_error": "APIConnectionError", "model_calls": 1}
    assert resumed.run_trial(second, lambda: failed) == (failed, False)
    assert resumed.run_trial(second, lambda: pytest.fail("a recorded failure must not be replaced")) == (failed, True)
    with pytest.raises(ValueError, match="different evaluation configuration"):
        TrialCheckpoint(file, {"software_sha256": "fixed", "budget": 5, "trials": 1})
