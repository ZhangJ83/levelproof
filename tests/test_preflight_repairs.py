import json
from types import SimpleNamespace

import pytest

from agent import repair_loop
from agent.intent_compiler import normalize_compiled_behavior
from core.patcher import apply_patch
from core.schema import PatchProposal, Predicate
from core.verifier import verify_level
from eval.benchmark_v2.author_dev import create_dev
from eval.benchmark_v2.pricing import Pricing
from eval.benchmark_v2.protocol import task_level


def get_task(name):
    dev = create_dev(include_extension=True)
    task = next(task for task in dev.tasks if task.task_id == name)
    return task, task_level(dev, task)


def test_compiler_drops_only_ungrounded_placeholders():
    _, level = get_task("dev-orchard-energy")
    guard = Predicate(type="route_budget_guard", min_steps=0, max_steps=1000, max_remaining_energy=10**15)
    assert normalize_compiled_behavior(level, [guard], "限制初始能量，仍须能通关。") == []
    guard = Predicate(type="route_budget_guard", max_steps=level.rules.max_steps)
    assert normalize_compiled_behavior(level, [guard], f"要求在{level.rules.max_steps}步内通关。") == [guard]
    zone = Predicate(type="exists_pass_zone", zone="upper")
    assert normalize_compiled_behavior(level, [zone], "确认是否至少有一条通关路线。") == []
    assert normalize_compiled_behavior(level, [zone], "上方至少留一条可通关的路线。") == [zone]


@pytest.mark.parametrize("name", ["dev-canal-order", "dev-canal-bypass"])
def test_structured_feedback_does_not_leak_into_the_unassisted_group(monkeypatch, name):
    task, level = get_task(name)
    messages = []
    def propose(**kwargs):
        messages.append(json.loads(kwargs["messages"][1]["content"]))
        return SimpleNamespace(model="test", choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"rationale":"control","operations":[]}'))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=propose)))
    monkeypatch.setattr(repair_loop, "build_llm_client", lambda: (client, "test"))
    for feedback in [False, True]:
        repair_loop.run_cegis_repair(level, task.predicates, task.intent, max_rounds=1,
                                     use_feedback=feedback, allow_fallback=False)
    assert not messages[0]["structured_counterexamples"] and not messages[0]["baseline_failure"]
    details, = messages[1]["structured_counterexamples"]
    assert details["counterexample"] and details["shortcut_only_cells"]
    if name.endswith("order"):
        assert messages[1]["edit_choices"]["connect_passages"]
        assert messages[1]["edit_choices"]["cut_route_without_upper"]
    else:
        assert details["lawful_route"]


def test_locked_challenge_has_known_three_edit_solution_outside_rule_enumerator():
    task, level = get_task("dev-three-barriers")
    hints = repair_loop.route_diagnostics(level, task.predicates, task.max_nodes)
    assert not repair_loop.candidate_repairs(level, task.predicates, hints, task.max_nodes)
    patch = PatchProposal(rationale="Constructive control", operations=[
        {"op": "set_tile", "x": x, "y": 0, "tile_type": "floor"} for x in [2, 3, 4]
    ])
    edited, _ = apply_patch(level, patch)
    assert verify_level(edited, task.predicates, patch=patch, base_level=level).overall_passed


def test_pricing_keeps_local_bill_separate_and_never_estimates_missing_usage():
    costs = Pricing().costs(200_000, 100_000, local=True)
    assert costs["local_ollama_api_cost_usd"] == costs["token_cost"] == 0.0
    assert costs["cloud_reference_cost_usd"] == pytest.approx(0.018)
    assert Pricing().costs(None, 25, local=True)["cloud_reference_cost_usd"] is None


def test_ordered_selection_requires_all_roles_and_verifies_the_combination(monkeypatch):
    task, level = get_task("dev-canal-order")
    observed = []

    def propose(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        choices = {role: options[0]["id"] for role, options in payload["edit_choices"].items()}
        observed.append(choices)
        # A well-shaped but incomplete response still fails structured validation.
        if len(observed) == 1:
            choices = {role: id_ for role, id_ in choices.items() if role != "connect_passages"}
        return SimpleNamespace(model="test", choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps(choices)))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=propose)))
    monkeypatch.setattr(repair_loop, "build_llm_client", lambda: (client, "test"))
    result = repair_loop.run_cegis_repair(level, task.predicates, task.intent, max_rounds=2,
                                         allow_fallback=False, capture_responses=True)
    assert result.success and result.rejected_outputs[0]["round_idx"] == 1
    assert result.rounds[-1].source == "model_proposal"
    assert [req.response_schema for req in result.model_requests] == ["OrderedEditSelection"] * 2
    assert result.model_requests[-1].raw_content and "raw_content" not in result.model_dump()["model_requests"][-1]


def test_commercial_v3_requires_paired_qa_and_the_exact_registered_rows(tmp_path):
    from pathlib import Path
    from hashlib import sha256
    from eval.benchmark_v2.compare import Comparison, analyze

    manifest = json.loads(Path("docs/enterprise_evidence/commercial/manifest-v3.json").read_bytes())
    sessions = []
    positive = 0
    for row in manifest["rows"]:
        correct = row["reference_verdict"] != "PASS"
        if correct:
            positive += 1
        for tool in ("levelproof", "modl"):
            found = correct and (tool == "levelproof" or positive <= 5)
            sessions.append({
                "tool": tool, "operator_id": tool, "tool_version": "control", "compute_profile": "control",
                "scenario_id": row["scenario_id"], "revision": 0, "build_sha256": row["build_sha256"],
                "execution_build_sha256": row["build_sha256"], "case_kind": row["case_kind"],
                "expected_violation": correct, "reported_violation": found, "reproducible": found,
                "budget_minutes": 10, "outcome": "completed", "started_at": "2026-01-01T00:00:00Z",
                "ended_at": "2026-01-01T00:10:00Z", "first_detection_at": "2026-01-01T00:01:00Z" if found else None,
                "reproduce_and_locate_minutes": (1 if tool == "levelproof" else 5) if found else None,
                "evidence": {"path": "synthetic-control", "sha256": sha256(b"synthetic").hexdigest()},
            })
    comparison = Comparison(rival="modl", sessions=sessions)
    comparison.check_registered_builds(manifest)
    result = analyze(comparison)
    assert result["paired_measured_qa"]["n"] == 5
    assert result["criteria"]["higher_recall_exact_p_below_0_05"]
    assert not result["criteria"]["qa_saving_at_least_30_percent"]
    with pytest.raises(ValueError, match="Scenario count"):
        Comparison(rival="modl", sessions=sessions[:-2])
