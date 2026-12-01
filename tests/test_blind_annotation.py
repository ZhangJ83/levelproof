from __future__ import annotations

import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from core.schema import Level
from eval.benchmark_v2.annotation import (
    Adjudication, LabelSubmission, audit_holdout, collect, disagreements, parse_document, seal, seal_receipt, sha, write_new,
)
from eval.benchmark_v2.author_dev import create_dev
from eval.benchmark_v2.author_review import create_corpus
from eval.benchmark_v2.protocol import load_manifest, topology_hash
from eval.benchmark_v2.reviewer_packet import export_packet


@pytest.fixture(scope="module")
def candidate():
    return create_corpus(721009)


def test_reviewer_packet_omits_reference_and_sampling_tags(candidate, tmp_path):
    corpus_file = tmp_path / "corpus.json"
    private_doc = candidate.model_dump(mode="json")
    private_doc["tasks"][0]["mutation"]["rationale"] = "PRIVATE author predicted FAIL_INTENT"
    write_new(corpus_file, private_doc)
    packet = tmp_path / "packet"
    export_packet(corpus_file, packet)
    inputs = json.loads((packet / "inputs.json").read_text(encoding="utf-8"))
    labels = json.loads((packet / "labels.template.json").read_text(encoding="utf-8"))
    assert inputs["corpus_sha256"] == labels["corpus_sha256"] == sha(corpus_file.read_bytes())
    assert len(inputs["levels"]) == 20 and len(inputs["tasks"]) == 80
    assert all(not ({"tags", "predicates", "expected_verdict"} & task.keys()) for task in inputs["tasks"])
    assert all(task["mutation"]["rationale"] == "Controlled level change" for task in inputs["tasks"])
    assert inputs["tasks"][0]["mutation"]["operations"] == private_doc["tasks"][0]["mutation"]["operations"]
    assert set(labels["labels"]) == {task["task_id"] for task in inputs["tasks"]}
    assert all(label["expected_verdict"] is None and not label["predicates"] for label in labels["labels"].values())
    page = (packet / "index.html").read_text(encoding="utf-8")
    assert page.count('<details class="task"') == 80
    assert page.count('<table class="map"') == 160
    assert len(inputs["corpus_sha256"]) == 64 and inputs["corpus_sha256"] in page
    assert "PRIVATE author" not in page and "FAIL_INTENT" not in page



def test_review_seal_binds_inputs_and_requires_each_unresolved_case(candidate, tmp_path):
    corpus_path = tmp_path / "corpus.json"
    write_new(corpus_path, candidate.model_dump(mode="json"))
    corpus_digest = sha(corpus_path.read_bytes())
    labels = {
        task.task_id: {
            "expected_verdict": ("UNKNOWN" if "budget_boundary_unknown" in task.tags
                                 else "PASS" if "benign_tuning_control" in task.tags else "FAIL_INTENT"),
            "predicates": [{"type": "solvable"}],
            "reasoning": "Synthetic schema test only.",
        }
        for task in candidate.tasks
    }
    target = next(task.task_id for task in candidate.tasks if task.tags == ["irreversible_trap"])
    alternate = {**labels, target: {**labels[target], "expected_verdict": "FAIL_DEADLOCK",
                                    "predicates": [{"type": "solvable"}, {"type": "max_edit_cost", "budget": 0}]}}
    first_path, second_path = tmp_path / "first.json", tmp_path / "second.json"
    write_new(first_path, {"participant_id": "reviewer-a", "corpus_sha256": corpus_digest, "labels": labels})
    write_new(second_path, {"participant_id": "reviewer-b", "corpus_sha256": corpus_digest, "labels": alternate})
    corpus, first, second, content_ids = collect(corpus_path, first_path, second_path)
    assert disagreements(first, second) == [target]
    decision = Adjudication.model_validate({"participant_id": "reviewer-c", **content_ids, "resolutions": {}})
    with pytest.raises(ValueError, match="every disagreement"):
        seal(corpus, first, second, content_ids, decision, create_dev())

    valid = Adjudication.model_validate({"participant_id": "reviewer-c", **content_ids,
                                         "resolutions": {target: alternate[target]}})
    mismarked = valid.model_copy(update={"resolutions": {
        target: valid.resolutions[target].model_copy(update={"expected_verdict": "PASS"}),
    }})
    with pytest.raises(ValueError, match="did not confirm a violation"):
        seal(corpus, first, second, content_ids, mismarked, create_dev())

    sealed = seal(corpus, first, second, content_ids, valid, create_dev())
    holdout_path = tmp_path / "holdout.json"
    write_new(holdout_path, sealed.model_dump(mode="json"))
    parsed, checksum = load_manifest(holdout_path, sha(holdout_path.read_bytes()))
    dev_path, decision_path = tmp_path / "dev.json", tmp_path / "adjudication.json"
    write_new(dev_path, create_dev().model_dump(mode="json"))
    write_new(decision_path, valid.model_dump(mode="json"))
    write_new(tmp_path / "seal.json", seal_receipt(content_ids, checksum, decision_path.read_bytes(),
                                                   sha(dev_path.read_bytes()), 1))
    audit = audit_holdout(parsed, holdout_path, checksum, dev_path, tmp_path)
    assert audit["holdout_sha256"] == checksum and audit["adjudicated"] == 1

    from eval.benchmark_v2.spark_requests import export_requests
    export = tmp_path / "requests.json"
    request_hash = export_requests(holdout_path, checksum, dev_path, tmp_path, export)
    benchmark = Path(__file__).resolve().parents[1] / "deploy/dgx-spark/benchmark_spark.py"
    load_requests = runpy.run_path(str(benchmark))["load_requests"]
    requests, task_ids, receipt = load_requests(export.read_bytes(), request_hash)
    assert len(requests) == len(task_ids) == 80 and receipt == audit
    assert requests[task_ids.index(target)]["predicates"][-1]["budget"] == 0
    assert all("expected_verdict" not in request for request in requests)
    with pytest.raises(ValueError, match="registered SHA-256"):
        load_requests(export.read_bytes() + b" ", request_hash)
    with second_path.open("a", encoding="utf-8") as submission:
        submission.write("\n")
    with pytest.raises(ValueError, match="current submissions"):
        audit_holdout(parsed, holdout_path, checksum, dev_path, tmp_path)

    assert next(task for task in parsed.tasks if task.task_id == target).expected_verdict == "FAIL_DEADLOCK"
    with pytest.raises(ValueError, match="different corpus|separate participant"):
        collect(corpus_path, first_path, first_path)
    with pytest.raises(ValueError, match="differs"):
        load_manifest(holdout_path, "0" * 64)


def test_label_document_rejects_duplicate_keys():
    with pytest.raises(ValueError, match="Duplicate JSON"):
        parse_document(b'{"participant_id":"one","participant_id":"two"}', LabelSubmission)


def test_topology_checks_ignore_renaming_and_reflection():
    level = Level(level_id="test", name="test", width=4, height=3,
                  rules={"start": [0, 0], "goal": [3, 2], "initial_energy": 8},
                  tiles=[{"x": 2, "y": 0, "type": "wall"}, {"x": 1, "y": 2, "type": "wall"}])
    mirror = level.model_copy(deep=True)
    mirror.level_id = "renamed"
    mirror.rules.initial_energy = 3
    mirror.rules.start = (3, 0)
    mirror.rules.goal = (0, 2)
    for tile in mirror.tiles:
        tile.x = mirror.width - 1 - tile.x
    assert topology_hash(level) == topology_hash(mirror)



def test_formal_compiler_inputs_exclude_adjudicated_locks_and_budget(monkeypatch):
    from core.schema import Predicate
    from eval.benchmark_v2 import run

    dev = create_dev()
    example = dev.tasks[0].model_copy(update={"predicates": [
        Predicate(type="solvable"), Predicate(type="locked_fields", paths=["rules.initial_energy"]),
        Predicate(type="max_edit_cost", budget=1),
    ]})
    manifest = SimpleNamespace(split="holdout", tasks=[example], levels=dev.levels)
    received = []

    def compile_intent(level, intent, locks, budget, **options):
        received.append((intent, locks, budget))
        return [Predicate(type="solvable")]

    monkeypatch.setattr(run, "compile_intent_to_predicates", compile_intent)
    score, = run.evaluate(manifest, "compiler")
    assert score["exact_match"]
    assert not score["constraints_exact_match"] and not score["full_contract_exact_match"]
    assert score["expected_constraints"]["locked_paths"] == ["rules.initial_energy"]
    assert score["expected_constraints"]["edit_budget"] == 1
    assert received == [(example.intent, [], 3)]


def test_formal_repair_compiler_times_require_same_custody(tmp_path):
    from eval.benchmark_v2.repair_trials import read_compile_times

    report = tmp_path / "compiler.json"
    write_new(report, {"stage": "compiler", "manifest_sha256": "manifest",
                       "custody_audit": {"seal_sha256": "sealed-a"},
                       "tasks": [{"id": "case", "compile_ms": 1.5}]})
    assert read_compile_times(report, "manifest", {"case"}, {"seal_sha256": "sealed-a"}) == {"case": 1.5}
    with pytest.raises(ValueError, match="same custody"):
        read_compile_times(report, "manifest", {"case"}, {"seal_sha256": "sealed-b"})


@pytest.mark.parametrize(("observed", "accepted"), [
    (["FAIL_INTENT", "PASS", "UNKNOWN"], True),
    (["UNKNOWN", "PASS", "UNKNOWN"], False),
    (["FAIL_INTENT", "UNKNOWN", "UNKNOWN"], False),
    (["PASS", "PASS", "UNKNOWN"], False),
])
def test_formal_verifier_gate_distinguishes_unresolved_and_budget_cases(observed, accepted):
    from eval.benchmark_v2.run import summarize, verifier_gate_passed

    expected = ["FAIL_INTENT", "PASS", "UNKNOWN"]
    summary = summarize([{"expected": gold, "verdict": actual, "verifier_ms": 1}
                         for gold, actual in zip(expected, observed)], "verifier")
    assert summary["unresolved_violations"] == int(observed[0] == "UNKNOWN")
    assert summary["unresolved_benign"] == int(observed[1] == "UNKNOWN")
    assert verifier_gate_passed(summary) is accepted

def test_registered_software_fingerprint_detects_drift_and_ignores_line_endings(tmp_path):
    from eval.benchmark_v2.protocol import evaluation_software, registered_software

    root = Path(__file__).resolve().parents[1]
    original = evaluation_software(root)
    for filename in original["files"]:
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (root / filename).read_text(encoding="utf-8")
        path.write_bytes(content.replace(chr(10), chr(13) + chr(10)).encode("utf-8"))
    assert evaluation_software(tmp_path) == original
    target = tmp_path / "core/verifier.py"
    target.write_bytes(target.read_bytes() + bytes((13, 10)) + b"# changed" + bytes((13, 10)))
    changed = evaluation_software(tmp_path)
    assert changed["sha256"] != original["sha256"]
    assert changed["files"]["core/verifier.py"] != original["files"]["core/verifier.py"]

    with pytest.raises(ValueError, match="independently preregistered"):
        registered_software("holdout", None)
    with pytest.raises(ValueError, match="differs"):
        registered_software("holdout", changed["sha256"])
    assert registered_software("holdout", original["sha256"]) == original


def test_formal_compile_evidence_rejects_a_different_or_undocumented_revision(tmp_path):
    from eval.benchmark_v2.repair_trials import read_compile_times

    report = tmp_path / "compiler.json"
    content = {"stage": "compiler", "manifest_sha256": "manifest",
               "custody_audit": {"seal_sha256": "sealed"},
               "tasks": [{"id": "case", "compile_ms": 1.5}]}
    software = {"sha256": "frozen", "files": {"core/verifier.py": "frozen-file"}}
    for receipt in (None, {"sha256": "frozen", "files": {"core/verifier.py": "changed-file"}}):
        report.write_text(json.dumps({**content, "software": receipt}), encoding="utf-8")
        with pytest.raises(ValueError, match="same preregistered evaluation software"):
            read_compile_times(report, "manifest", {"case"}, content["custody_audit"],
                               expected_software=software)
    report.write_text(json.dumps({**content, "software": software}), encoding="utf-8")
    assert read_compile_times(report, "manifest", {"case"}, content["custody_audit"],
                              expected_software=software) == {"case": 1.5}


def test_public_evaluation_zip_round_trips_without_blind_or_local_files(tmp_path):
    from zipfile import ZipFile

    from eval.benchmark_v2.protocol import DEV_MANIFEST, EVALUATION_GUIDE, evaluation_software, export_evaluation_release

    first, second = tmp_path / "first.zip", tmp_path / "second.zip"
    receipt = export_evaluation_release(first)
    assert export_evaluation_release(second) == receipt
    assert first.read_bytes() == second.read_bytes()
    with pytest.raises(FileExistsError):
        export_evaluation_release(first)

    clean = tmp_path / "clean"
    with ZipFile(first) as archive:
        assert set(archive.namelist()) == set(receipt["software"]["files"]) | {
            DEV_MANIFEST, EVALUATION_GUIDE, "LICENSE", "evaluation-release.json",
        }
        assert json.loads(archive.read("evaluation-release.json")) == receipt
        archive.extractall(clean)
    assert evaluation_software(clean) == receipt["software"]
    assert sha((clean / DEV_MANIFEST).read_bytes()) == receipt["dev_manifest_sha256"]


def test_compiler_scores_behavior_and_operational_guards_independently(monkeypatch):
    from core.schema import Predicate
    from eval.benchmark_v2 import run

    dev = create_dev()
    task = dev.tasks[0]
    level = dev.levels[task.map_id]
    behavior = Predicate(type="exists_pass_zone", zone=next(iter(level.zones)))
    lock = Predicate(type="locked_fields", paths=["rules.initial_energy", "tiles[1,1].move_cost"],
                     constraint_locks=[{"type": "no_compensate_adjacent", "x": 1, "y": 1, "radius": 2}])
    solvable = Predicate(type="solvable")
    budget = Predicate(type="max_edit_cost", budget=1)
    manifest = SimpleNamespace(split="holdout", levels=dev.levels,
                               tasks=[task.model_copy(update={"predicates": [solvable, behavior, lock, budget]})])
    missing_lock = [solvable, behavior, Predicate(type="max_edit_cost", budget=3)]
    monkeypatch.setattr(run, "compile_intent_to_predicates", lambda *_, **_kwargs: missing_lock)
    incomplete, = run.evaluate(manifest, "compiler")
    assert incomplete["exact_match"] and not incomplete["full_contract_exact_match"]
    assert incomplete["compiled_constraints"]["edit_budget"] == 3

    split_lock = [Predicate(type="locked_fields", paths=[path]) for path in reversed(lock.paths)]
    equivalent = [solvable, behavior, budget, *split_lock,
                  Predicate(type="locked_fields", constraint_locks=lock.constraint_locks)]
    monkeypatch.setattr(run, "compile_intent_to_predicates", lambda *_, **_kwargs: equivalent)
    matched, = run.evaluate(manifest, "compiler")
    assert matched["full_contract_exact_match"]
    totals = run.summarize([incomplete, matched], "compiler")
    assert totals["exact_match"] == 2 and totals["constraints_exact_match"] == totals["full_contract_exact_match"] == 1

    from openai import OpenAIError

    def unavailable(*_, **_kwargs):
        raise OpenAIError("controlled backend failure")

    monkeypatch.setattr(run, "compile_intent_to_predicates", unavailable)
    blocked, = run.evaluate(manifest, "compiler")
    assert blocked["id"] == task.task_id and blocked["model_error"] == "OpenAIError"
    assert not blocked["confirmation_required"]
    assert run.summarize([blocked], "compiler")["model_error_count"] == 1
