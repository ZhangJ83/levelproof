from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from deploy.gate_readiness import Observation, TeamEvidence, assess, observations


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
RULE = "fixture/solvable/test"


def row(i, *, when=None, result="PASS", parity=True, run_id=None, rule=RULE, trigger_parity=False):
    return Observation(rule_id=rule, scene="fixture", commit=f"{i:040x}",
                       observed_at=when or START + timedelta(days=i), run_id=run_id or i + 1,
                       build_id=f"fixture:{i}", result=result, relevant_replays=int(parity), replay_matched=parity,
                       trigger_replay_matched=trigger_parity)


def team(*, dispositions=None, rule=RULE):
    return TeamEvidence.model_validate({
        "confirmations": [
            {"rule_id": rule, "reviewer": "one", "evidence": "test"},
            {"rule_id": rule, "reviewer": "two", "evidence": "test"},
        ],
        "dispositions": dispositions or [],
        "patch_reviews": [{
            "rule_id": rule, "observation_branch": "main",
            "patch_review_branch": "repair", "evidence": "test",
        }],
    })


def test_rule_with_both_counters_and_team_evidence_is_eligible_for_review_only():
    result = assess([row(i) for i in range(20)], team())[0]
    assert result["eligible_for_owner_review"]
    assert result["reported_mode"] == "OBSERVE"


def test_later_rerun_never_counts_as_new_commit_or_extends_window():
    history = [row(i, when=START + timedelta(hours=i)) for i in range(19)]
    history.append(row(18, when=START + timedelta(days=21), run_id=40))
    assessment = assess(history, team())[0]
    assert assessment["observed_builds"] == 19
    assert assessment["observation_span_hours"] == 18
    assert {"INSUFFICIENT_DISTINCT_BUILDS", "INSUFFICIENT_OBSERVATION_SPAN"} <= set(assessment["reasons"])


def test_false_positive_and_older_missing_replay_block_eligibility():
    history = [row(i) for i in range(21)]
    history[0] = row(0, result="FAIL", parity=False)
    history[20] = row(20, result="FAIL")
    reviewed = team(dispositions=[{
        "rule_id": RULE, "commit": history[20].commit, "classification": "FALSE_POSITIVE",
        "reviewer": "qa", "evidence": "test",
    }])
    assessment = assess(history, reviewed)[0]
    assert assessment["false_positive_rate"] == 0.05
    assert not assessment["eligible_for_owner_review"]
    assert {"FALSE_POSITIVE_THRESHOLD_UNPROVEN", "FAILURE_REPLAY_UNVERIFIED"} <= set(assessment["reasons"])


def test_digest_is_checked_before_archive_contents(tmp_path):
    (tmp_path / "test.zip").write_bytes(b"not a zip archive")
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"artifacts": [{
        "archive": "test.zip", "sha256": "0" * 64, "commit": "0" * 40,
        "run_id": 1, "artifact_id": 1, "observed_at": START.isoformat(),
    }]}))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        observations(index)



def test_ordered_rule_requires_trigger_replays_even_when_state_matches():
    ordered = "fixture/ordered_pass/control"
    history = [row(i, rule=ordered) for i in range(20)]
    result = assess(history, team(rule=ordered))[0]
    assert result["requires_trigger_trace"] and result["window_builds_with_trigger_parity"] == 0
    assert result["reasons"] == ["TRIGGER_SEQUENCE_EVIDENCE_MISSING"]

    restored = [item.model_copy(update={"trigger_replay_matched": True}) for item in history]
    assert assess(restored, team(rule=ordered))[0]["eligible_for_owner_review"]


def test_trigger_trace_must_include_events_on_successful_steps():
    from deploy.gate_readiness import trigger_trace_complete

    replay = {"trace_protocol": "state+triggers-v1", "runtime_trace": [
        {"step": 0, "triggers_fired": []},
        {"step": 1, "blocked_reason": None, "triggers_fired": ["tile_cost:1", "enter:a"]},
    ]}
    assert trigger_trace_complete(replay)
    replay["runtime_trace"][1]["triggers_fired"] = []
    assert not trigger_trace_complete(replay)


def test_conflicting_rerun_cannot_erase_older_trigger_gap():
    ordered = "fixture/ordered_pass/control"
    history = [row(i, rule=ordered, trigger_parity=True) for i in range(21)]
    first_failure = row(0, result="FAIL", rule=ordered, trigger_parity=False)
    older_pass = row(0, rule=ordered, trigger_parity=True, when=START + timedelta(hours=1), run_id=80)
    assessment, = assess([first_failure, older_pass, *history[1:]], team(rule=ordered))
    assert assessment["latest_window_builds"] == 20
    assert assessment["conflicting_rerun_commits"] == [first_failure.commit]
    assert assessment["builds_missing_required_trigger_parity"] == 1
    assert set(assessment["reasons"]) == {"CONFLICTING_RERUN_VERDICTS", "TRIGGER_SEQUENCE_EVIDENCE_MISSING"}


def test_matching_actions_without_the_exact_terminal_failure_do_not_count():
    from adapters.godot.parity_checker import expected_trace
    from core.schema import Level, Predicate
    from core.verifier import verify_level
    from deploy.gate_readiness import relevant_replays

    level = Level(level_id="control", name="Control", width=2, height=1,
                  rules={"start": [0, 0], "goal": [1, 0], "initial_energy": 0})
    predicate = Predicate(type="solvable")
    result, = verify_level(level, [predicate]).predicate_results
    replay = {"predicate": "solvable", "kind": "DEADLOCK_BLOCKED", "status": "PARITY_MATCH",
              "mismatch": None, "runtime_trace": expected_trace(level, ["E"])}
    assert relevant_replays(result, [replay]) == (1, True)
    replay["runtime_trace"][-1]["blocked_reason"] = "wall"
    assert relevant_replays(result, [replay]) == (0, False)
    replay["runtime_trace"] = expected_trace(level, ["E"])
    replay["runtime_trace"][-1]["pos"] = [1, 0]
    assert relevant_replays(result, [replay]) == (0, False)
    replay["runtime_trace"] = expected_trace(level, ["E"])
    replay["kind"] = "PRIMARY_TRACE"
    assert relevant_replays(result, [replay]) == (0, False)


@pytest.mark.parametrize(("corruption", "message"), [
    ("image", "frame signature or SHA-256 mismatch"),
    ("build", "unbound to the verified Godot build"),
    ("step", "does not match an archived Godot replay"),
    ("missing", "Missing or mislabelled Godot frame"),
    ("undeclared", "Undeclared Godot capture images"),
])
def test_approval_archive_rechecks_real_godot_capture_after_outer_hash_is_recomputed(tmp_path, corruption, message):
    evidence = Path(__file__).resolve().parents[1] / "docs/enterprise_evidence"
    index_data = json.loads((evidence / "ci_observation_index.json").read_bytes())
    original = next(item for item in index_data["artifacts"] if item["archive"] == "ci_observation_rendered.zip")
    with ZipFile(evidence / original["archive"]) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    member = "observations/sluice.json"
    frame = "captures/sluice/final.png"
    report = json.loads(members[member])
    if corruption == "image":
        members[frame] += b"changed image bytes"
    elif corruption == "build":
        report["capture"]["build_pack_sha256"] = "0" * 64
    elif corruption == "step":
        report["capture"]["steps"] += 1
    elif corruption == "missing":
        del members[frame]
    else:
        members["captures/sluice/unregistered.png"] = members[frame]
    members[member] = json.dumps(report).encode("utf-8")
    rebuilt = tmp_path / original["archive"]
    with ZipFile(rebuilt, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"artifacts": [{**original, "sha256": sha256(rebuilt.read_bytes()).hexdigest()}]}),
                     encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        observations(index)
