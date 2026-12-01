from hashlib import sha256
import json
from pathlib import Path

import pytest

from core.schema import ReproBundle
from eval.benchmark_v2.compare import Adjudication, Comparison, analyze, contract_digest, verify_patch_receipt


EVIDENCE = Path(__file__).resolve().parents[1] / "docs" / "enterprise_evidence"


def artifact(root, name, content):
    path = root / name
    payload = content.encode("utf-8")
    path.write_bytes(payload)
    return {"path": name, "sha256": sha256(payload).hexdigest()}


def control(root, rival):
    data = (EVIDENCE / "commercial" / "manifest.json").read_bytes()
    manifest = json.loads(data)
    digest = sha256(data).hexdigest()
    cases = []
    truth = {}
    for i, row in enumerate(manifest["rows"]):
        scenario, revision = row["scenario_id"], row["revision"]
        truth[f"{scenario}/{revision}"] = row["reference_verdict"]
        if rival == "modl" and manifest["modl_revisions"][scenario] != revision:
            continue
        is_positive = row["reference_verdict"] != "PASS"
        for tool in ("levelproof", rival):
            found = is_positive and (tool == "levelproof" or rival == "gamedriver")
            cases.append({
                "tool": tool, "tool_version": "test version", "operator_id": tool + "-tester",
                "scenario_id": scenario, "revision": revision, "case_kind": row["case_kind"],
                "build_sha256": row["build_sha256"], "execution_build_sha256": row["build_sha256"],
                "compute_profile": "paired control", "budget_minutes": 10, "outcome": "completed",
                "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T00:10:00+00:00",
                "first_detection_at": "2026-01-01T00:01:00+00:00" if found else None,
                "expected_violation": is_positive, "reported_violation": found, "reproducible": found,
                "author_and_maintain_minutes": 1 if tool == "levelproof" else 2,
                "reproduce_and_locate_minutes": 1 if found else None,
                "evidence": artifact(root, f"control-{i}-{tool}.txt", f"Synthetic test session {i} {tool}"),
            })
    adjudication = Adjudication.model_validate({
        "reviewer_id": "independent-control", "manifest_sha256": digest, "accepted_cases": truth,
        "evidence": artifact(root, "review.txt", "Synthetic review fixture"),
    })
    return manifest, digest, cases, adjudication


def test_modl_misses_remain_in_denominator_and_do_not_invent_timing(tmp_path):
    manifest, digest, cases, adjudication = control(tmp_path, "modl")
    comparison = Comparison(rival="modl", sessions=cases)
    comparison.check_registered_builds(manifest)
    comparison.check_evidence(manifest, digest, adjudication, tmp_path)
    result = analyze(comparison)
    assert result["hits"] == {"levelproof": 8, "modl": 0}
    assert result["paired_measured_qa"]["n"] == 0
    assert result["missing_or_capped_qa"] == {"levelproof": 0, "modl": 8}
    assert result["minutes"]["modl"] == 80
    assert result["criteria"]["higher_recall_exact_p_below_0_05"]
    assert not result["criteria"]["qa_saving_at_least_30_percent"]

    first = tmp_path / cases[0]["evidence"]["path"]
    first.write_text("Modified fixture", encoding="utf-8")
    with pytest.raises(ValueError, match="changed evidence"):
        comparison.check_evidence(manifest, digest, adjudication, tmp_path)


def test_gamedriver_incomplete_timing_cannot_qualify(tmp_path):
    manifest, _, cases, _ = control(tmp_path, "gamedriver")
    cases[1]["outcome"] = "timeout"
    cases[1]["author_and_maintain_minutes"] = None
    comparison = Comparison(rival="gamedriver", sessions=cases)
    comparison.check_registered_builds(manifest)
    result = analyze(comparison)
    assert result["minutes"]["n"] == 39
    assert result["maintenance_by_revision"][0]["n"] == 9
    assert result["time_saving_fraction"] is None
    assert result["outcomes"]["gamedriver"]["timeout"] == 1


def test_patch_receipt_checks_real_godot_and_lock_record(tmp_path):
    archive = json.loads((EVIDENCE / "review_amber.json").read_text(encoding="utf-8"))
    digest = archive["base"]["identity"]["build_pack_sha256"]
    path = tmp_path / "patch.json"
    path.write_text(json.dumps({"source_build_sha256": digest, "review": archive}), encoding="utf-8")
    verify_patch_receipt(path, digest)
    with pytest.raises(ValueError, match="session build"):
        verify_patch_receipt(path, "0" * 64)
    for row in archive["candidate"]["repro_bundle"]["predicate_results"]:
        if row["predicate"]["type"] == "locked_fields":
            row["passed"] = False
    path.write_text(json.dumps({"source_build_sha256": digest, "review": archive}), encoding="utf-8")
    with pytest.raises(ValueError, match="passing lock evidence"):
        verify_patch_receipt(path, digest)



def test_patch_receipt_rejects_an_unrelated_level_even_when_session_build_label_matches(tmp_path):
    review = json.loads((EVIDENCE / "review_amber.json").read_bytes())
    baseline = ReproBundle.model_validate(review["base"]["repro_bundle"])
    registered = {"level_sha256": baseline.patched_level_sha256, "contracts_sha256": contract_digest(baseline),
                  "reference_verdict": baseline.overall_status}
    session_build = "0" * 64
    receipt = {"source_build_sha256": session_build, "review": review}
    path = tmp_path / "patch.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    # Godot may emit a byte-different PCK when rebuilding the same reviewed sources.
    verify_patch_receipt(path, session_build, registered)
    with pytest.raises(ValueError, match="registered level"):
        verify_patch_receipt(path, session_build, {**registered, "level_sha256": "f" * 64})
    with pytest.raises(ValueError, match="session build"):
        verify_patch_receipt(path, session_build)
    review["candidate"]["repro_bundle"]["base_level_sha256"] = "a" * 64
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="verified Godot replay"):
        verify_patch_receipt(path, session_build, registered)


def test_modl_exact_detection_cutoff_and_late_qa_do_not_improve_comparison(tmp_path):
    manifest, _, sessions, _ = control(tmp_path, "modl")
    ours = next(row for row in sessions if row["tool"] == "levelproof" and row["reported_violation"])
    rival = next(row for row in sessions if row["tool"] == "modl" and
                 (row["scenario_id"], row["revision"]) == (ours["scenario_id"], ours["revision"]))
    ours["first_detection_at"] = "2026-01-01T08:10:00+08:00"
    rival.update(reported_violation=True, reproducible=True, reproduce_and_locate_minutes=0.5,
                 first_detection_at="2026-01-01T00:10:00.000001Z", ended_at="2026-01-01T00:11:00Z")
    comparison = Comparison(rival="modl", sessions=sessions)
    comparison.check_registered_builds(manifest)
    result = analyze(comparison)
    assert result["hits"] == {"levelproof": 8, "modl": 0}
    assert result["late_detections"] == {"levelproof": 0, "modl": 1}
    assert result["minutes"]["modl"] == 80 and result["paired_measured_qa"]["n"] == 0
    rival["first_detection_at"] = "2026-01-01T00:11:01Z"
    with pytest.raises(ValueError, match="inside the recorded session"):
        Comparison(rival="modl", sessions=sessions)


def test_commercial_direction_contract_locks_the_existing_tile():
    from eval.benchmark_v2.commercial_pack import CASES, case_predicates

    definitions = {row[0]: row for row in CASES}
    for name, expected in (("sluice-direction", ["tiles[7,2]"]), ("vault-step-budget", ["rules.max_steps"])):
        _, _, _, _, extra, changes = definitions[name]
        predicates = case_predicates(name, extra, changes)
        locks, = [pred for pred in predicates if pred.type == "locked_fields"]
        assert locks.paths == expected

@pytest.mark.parametrize("tool", ["gamedriver", "modl"])
def test_commercial_pairs_require_the_same_executed_build(tmp_path, tool):
    manifest, digest, cases, adjudication = control(tmp_path, tool)
    execution_digest = "f" * 64
    build_record = artifact(tmp_path, "build.log", "Shared instrumented build control")
    cases[0].update(execution_build_sha256=execution_digest, build_change_evidence=build_record)
    with pytest.raises(ValueError, match="Noncomparable execution_build_sha256"):
        Comparison(rival=tool, sessions=cases)

    cases[1].update(execution_build_sha256=execution_digest, build_change_evidence=build_record)
    comparison = Comparison(rival=tool, sessions=cases)
    comparison.check_registered_builds(manifest)
    comparison.check_evidence(manifest, digest, adjudication, tmp_path)
    assert len(comparison.pairs()) == (40 if tool == "gamedriver" else 10)
