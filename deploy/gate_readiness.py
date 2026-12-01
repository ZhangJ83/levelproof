"""Assess rule-level readiness from Godot CI observations without changing gate modes."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
from typing import Annotated, Literal
from zipfile import ZipFile

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from adapters.godot.parity_checker import TRIGGER_TRACE_PROTOCOL
from core.contract_id import rule_id
from core.schema import Predicate, PredicateReport

MIN_BUILDS = 20
MIN_SPAN = timedelta(days=14)
MAX_FALSE_POSITIVE_RATE = 0.02
Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Artifact(BaseModel):
    archive: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    observed_at: AwareDatetime
    run_id: int = Field(gt=0)
    artifact_id: int = Field(gt=0)


class Observation(BaseModel):
    rule_id: str
    scene: str
    commit: str
    observed_at: AwareDatetime
    run_id: int
    build_id: str
    result: Literal["PASS", "FAIL", "UNRESOLVED"]
    relevant_replays: int = Field(ge=0)
    replay_matched: bool
    trigger_replay_matched: bool = False


class Confirmation(BaseModel):
    rule_id: str
    reviewer: Nonempty
    evidence: Nonempty


class FailureDisposition(BaseModel):
    rule_id: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    classification: Literal["TRUE_VIOLATION", "FALSE_POSITIVE"]
    reviewer: Nonempty
    evidence: Nonempty


class ReviewBranch(BaseModel):
    rule_id: str
    observation_branch: Nonempty
    patch_review_branch: Nonempty
    evidence: Nonempty

    @model_validator(mode="after")
    def separate(self):
        if self.observation_branch.strip().casefold() == self.patch_review_branch.strip().casefold():
            raise ValueError("Patch review must have its own branch")
        return self


class TeamEvidence(BaseModel):
    confirmations: list[Confirmation] = Field(default_factory=list)
    dispositions: list[FailureDisposition] = Field(default_factory=list)
    patch_reviews: list[ReviewBranch] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_dispositions(self):
        if len({(item.rule_id, item.commit) for item in self.dispositions}) != len(self.dispositions):
            raise ValueError("A failure cannot have multiple dispositions")
        return self


def requires_trigger_trace(predicate_type: str) -> bool:
    return predicate_type == "ordered_pass"


def trigger_trace_complete(replay: dict) -> bool:
    if replay.get("trace_protocol") != TRIGGER_TRACE_PROTOCOL:
        return False
    for step in replay["runtime_trace"]:
        events = step.get("triggers_fired")
        if not isinstance(events, list) or any(not isinstance(event, str) or not event for event in events):
            return False
        if step["step"] == 0:
            continue
        if step.get("blocked_reason") is None:
            if not events or not re.fullmatch(r"tile_cost:\d+", events[0]):
                return False
        elif events:
            return False
    return True


def relevant_replays(result: PredicateReport, replays: list[dict], *, require_triggers: bool = False) -> tuple[int, bool]:
    expected = []
    if result.passed:
        if result.witness_coords:
            expected.append(("WIN_WITNESS", result.witness_actions, result.witness_coords, None))
        if result.secondary_coords:
            expected.append(("SECONDARY_WITNESS", result.secondary_actions, result.secondary_coords, None))
    else:
        if result.escape_coords:
            expected.append(("BYPASS_COUNTEREXAMPLE", result.escape_actions, result.escape_coords, None))
        if event := result.terminal_failure_event:
            expected.append(("DEADLOCK_BLOCKED", [*result.witness_actions, event.attempted_action],
                             [*result.witness_coords, event.from_coord], event.reason))

    matched = []
    for kind, actions, coords, blocked_reason in expected:
        matches = [item for item in replays if item["predicate"] == result.predicate.type and item["kind"] == kind
                   and [step.get("action") for step in item["runtime_trace"][1:]] == actions]
        matched.append(bool(matches) and all(
            item["status"] == "PARITY_MATCH" and item["mismatch"] is None
            and len(item["runtime_trace"]) == len(coords) == len(actions) + 1
            and item["runtime_trace"][0].get("action") is None
            and all(
                step.get("step") == index
                and step.get("pos") == list(coords[index])
                and "blocked_reason" in step
                and step["blocked_reason"] == (blocked_reason if index == len(actions) else None)
                and step.get("goal_reached") is (index == len(actions) and blocked_reason is None)
                for index, step in enumerate(item["runtime_trace"])
            )
            and (not require_triggers or trigger_trace_complete(item))
            for item in matches
        ))
    return sum(matched), bool(expected) and all(matched)


def verified_capture_paths(archive: ZipFile, member: str, report: dict, receipt: dict) -> set[str]:
    capture = report.get("capture", {})
    status = capture.get("status")
    if receipt.get("capture") == "CAPTURE_MATCH" and status != "CAPTURE_MATCH":
        raise ValueError(f"Capture receipt disagrees with {member}")
    if status != "CAPTURE_MATCH":
        return set()
    base = PurePosixPath(member).stem
    pack = report.get("identity", {}).get("build_pack_sha256")
    if (receipt.get("capture") != status or report.get("status") != "PARITY_MATCH" or not pack
            or capture.get("build_pack_sha256") != pack):
        raise ValueError(f"Capture is unbound to the verified Godot build in {member}")
    steps = capture.get("steps")
    if type(steps) is not int or steps < 0:
        raise ValueError(f"Capture has an invalid step count in {member}")
    matched = any(
        all(row.get(field) == capture.get(field) for field in ("kind", "predicate", "steps"))
        and row.get("status") == "PARITY_MATCH" and row.get("mismatch") is None
        and len(row.get("runtime_trace", ())) == steps + 1
        for row in report.get("replays", ())
    )
    if not matched:
        raise ValueError(f"Capture does not match an archived Godot replay in {member}")
    frames = capture.get("files", [])
    frame_steps = {"initial.png": 0, "final.png": steps}
    if len(frames) != 2 or {frame.get("name") for frame in frames} != set(frame_steps):
        raise ValueError(f"Capture needs exactly the initial and final image in {member}")
    paths = set()
    for frame in frames:
        name = frame["name"]
        path = f"captures/{base}/{name}"
        if frame.get("path") != path or frame.get("step") != frame_steps[name] or path not in archive.namelist():
            raise ValueError(f"Missing or mislabelled Godot frame: {path}")
        content = archive.read(path)
        if not content.startswith(bytes((137, 80, 78, 71, 13, 10, 26, 10))) or sha256(content).hexdigest() != frame.get("sha256"):
            raise ValueError(f"Godot frame signature or SHA-256 mismatch: {path}")
        paths.add(path)
    return paths


def observations(index_path: Path, *, expected_sha256: str | None = None) -> list[Observation]:
    index_path = index_path.resolve()
    root = index_path.parent
    content = index_path.read_bytes()
    if expected_sha256 is not None and sha256(content).hexdigest() != expected_sha256:
        raise ValueError("Trusted observation index SHA-256 does not match")
    manifest = json.loads(content)
    refs = [Artifact.model_validate(item) for item in manifest["artifacts"]]
    if len({item.run_id for item in refs}) != len(refs) or len({item.artifact_id for item in refs}) != len(refs):
        raise ValueError("Workflow run/artifact IDs must be unique in the audit index")
    result = []
    for ref in refs:
        path = (root / ref.archive).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Archive path must be relative to the audit index")
        content = path.read_bytes()
        if sha256(content).hexdigest() != ref.sha256:
            raise ValueError(f"Artifact SHA-256 mismatch for run {ref.run_id}")
        with ZipFile(BytesIO(content)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError(f"Duplicate archive member in run {ref.run_id}")
            case_receipts = {}
            if "summary.json" in names:
                summary = json.loads(archive.read("summary.json"))
                if summary.get("mode") != "OBSERVE" or summary.get("commit") != ref.commit or summary.get("input_error"):
                    raise ValueError(f"Observation receipt does not match commit for run {ref.run_id}")
                receipts = [item for item in summary["contracts"] if "evidence" in item]
                case_receipts = {item["evidence"]: item for item in receipts}
                members = [item["evidence"] for item in receipts]
                expected = {name for name in names if re.fullmatch(r"observations/[a-zA-Z0-9_-]+[.]json", name)}
                if set(members) != expected:
                    raise ValueError(f"Observation receipt does not match archive for run {ref.run_id}")
            else:
                members = [item for item in names if item.endswith(".json")]
            if not members or len(members) != len(set(members)):
                raise ValueError(f"Missing or duplicate observations in run {ref.run_id}")
            seen = set()
            verified_frames = set()
            for member in members:
                report = json.loads(archive.read(member))
                verified_frames.update(verified_capture_paths(archive, member, report, case_receipts.get(member, {})))
                if "repro_bundle" not in report:
                    contract = report["contract"]
                    for raw in contract["predicates"]:
                        identity = rule_id(contract["id"], Predicate.model_validate(raw))
                        if identity in seen:
                            raise ValueError(f"Duplicate rule in {ref.run_id}/{member}")
                        seen.add(identity)
                        result.append(Observation(rule_id=identity, scene=contract["id"], commit=ref.commit,
                                                  observed_at=ref.observed_at, run_id=ref.run_id, build_id="unresolved",
                                                  result="UNRESOLVED", relevant_replays=0, replay_matched=False))
                    continue
                bundle = report["repro_bundle"]
                scene = bundle["level_id"]
                build = bundle["build_id"]
                pack_sha = report["identity"]["build_pack_sha256"]
                if not build.startswith("godot-pck:") or not build.endswith(":" + pack_sha):
                    raise ValueError(f"Unbound Godot build identity in {ref.run_id}/{member}")
                for raw in bundle["predicate_results"]:
                    predicate_report = PredicateReport.model_validate(raw)
                    identity = rule_id(scene, predicate_report.predicate)
                    if identity in seen:
                        raise ValueError(f"Duplicate rule in {ref.run_id}/{member}")
                    seen.add(identity)
                    replay_count, parity = relevant_replays(predicate_report, report["replays"])
                    parity = parity and report["status"] == "PARITY_MATCH"
                    _, trigger_parity = relevant_replays(predicate_report, report["replays"], require_triggers=True)
                    if predicate_report.status.value == "UNKNOWN":
                        verdict = "UNRESOLVED"
                    else:
                        verdict = "PASS" if predicate_report.passed else "FAIL"
                    result.append(Observation(rule_id=identity, scene=scene, commit=ref.commit, observed_at=ref.observed_at,
                                              run_id=ref.run_id, build_id=build, result=verdict,
                                              relevant_replays=replay_count, replay_matched=parity,
                                              trigger_replay_matched=parity and trigger_parity))
            if {name for name in names if name.startswith("captures/") and name.endswith(".png")} != verified_frames:
                raise ValueError(f"Undeclared Godot capture images in run {ref.run_id}")
    return result


def assess(rows: list[Observation], team: TeamEvidence) -> list[dict]:
    by_rule = defaultdict(list)
    for row in rows:
        by_rule[row.rule_id].append(row)
    decisions = {(item.rule_id, item.commit): item.classification for item in team.dispositions}
    reviews = {item.rule_id for item in team.patch_reviews}
    results = []
    for identity, rule_rows in sorted(by_rule.items()):
        # A newer workflow re-run of the same commit cannot increase the history count.
        latest, first_by_commit = {}, {}
        results_by_commit = defaultdict(set)
        for row in sorted(rule_rows, key=lambda row: (row.observed_at, row.run_id)):
            first_by_commit.setdefault(row.commit, row.observed_at)
            latest[row.commit] = row
            if row.result != "UNRESOLVED":
                results_by_commit[row.commit].add(row.result)
        conflicting_commits = {commit for commit, results in results_by_commit.items() if len(results) > 1}
        history = sorted(latest.values(), key=lambda row: (first_by_commit[row.commit], row.commit))
        span = max(first_by_commit.values()) - min(first_by_commit.values())
        window = history[-MIN_BUILDS:]
        needs_triggers = requires_trigger_trace(identity.split("/", 2)[1])
        historical_failures = [row for row in rule_rows if row.result == "FAIL"]
        missing_triggers = set()
        if needs_triggers:
            required = [*historical_failures, *(row for row in window if row.result == "PASS")]
            missing_triggers = {row.commit for row in required if not row.trigger_replay_matched}
        failed = [row for row in window if row.result == "FAIL"]
        unresolved = [row for row in window if row.result == "UNRESOLVED" or row.commit in conflicting_commits
                      or (row.result == "PASS" and not row.replay_matched)]
        unreviewed = [row for row in failed if (identity, row.commit) not in decisions]
        false_alarms = sum(decisions.get((identity, row.commit)) == "FALSE_POSITIVE" for row in failed)
        compliant = sum(row.result == "PASS" for row in window) + false_alarms
        false_positive_rate = false_alarms / compliant if compliant and not (unreviewed or unresolved) else None
        missing_parity = [row for row in historical_failures if not row.replay_matched]
        confirmation_ids = {item.reviewer.strip().casefold() for item in team.confirmations
                            if item.rule_id == identity and item.reviewer.strip() and item.evidence.strip()}
        reasons = []
        if len(history) < MIN_BUILDS:
            reasons.append("INSUFFICIENT_DISTINCT_BUILDS")
        if span < MIN_SPAN:
            reasons.append("INSUFFICIENT_OBSERVATION_SPAN")
        if unresolved:
            reasons.append("UNRESOLVED_RUNS")
        if conflicting_commits:
            reasons.append("CONFLICTING_RERUN_VERDICTS")
        if unreviewed:
            reasons.append("MISSING_QA_DISPOSITIONS")
        if false_positive_rate is None or false_positive_rate >= MAX_FALSE_POSITIVE_RATE:
            reasons.append("FALSE_POSITIVE_THRESHOLD_UNPROVEN")
        if missing_parity:
            reasons.append("FAILURE_REPLAY_UNVERIFIED")
        if missing_triggers:
            reasons.append("TRIGGER_SEQUENCE_EVIDENCE_MISSING")
        if len(confirmation_ids) < 2:
            reasons.append("MISSING_TWO_CONTRACT_CONFIRMATIONS")
        if identity not in reviews:
            reasons.append("MISSING_INDEPENDENT_PATCH_REVIEW")
        results.append({
            "rule_id": identity, "scene": history[-1].scene, "observed_builds": len(history),
            "observation_span_hours": span.total_seconds() / 3600,
            "latest_window_builds": len(window), "compliant_builds_in_window": compliant,
            "false_positives": false_alarms, "false_positive_rate": false_positive_rate,
            "unresolved_builds": len(unresolved), "unreviewed_failures": len(unreviewed),
            "conflicting_rerun_commits": sorted(conflicting_commits),
            "historical_failures_without_matching_replay": len(missing_parity),
            "requires_trigger_trace": needs_triggers,
            "window_builds_with_trigger_parity": sum(row.trigger_replay_matched for row in window),
            "builds_missing_required_trigger_parity": len(missing_triggers),
            "contract_confirmation_count": len(confirmation_ids), "reasons": reasons,
            "eligible_for_owner_review": not reasons, "reported_mode": "OBSERVE",
        })
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--team-evidence", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    data = observations(args.index)
    team = TeamEvidence.model_validate_json(args.team_evidence.read_bytes()) if args.team_evidence else TeamEvidence()
    result = {"mode": "OBSERVE", "source": "SHA-256 checked Godot CI artifacts",
              "workflow_runs": sorted({row.run_id for row in data}),
              "thresholds": {"minimum_distinct_builds": MIN_BUILDS, "minimum_hours": MIN_SPAN.total_seconds() / 3600,
                             "false_positive_rate_below": MAX_FALSE_POSITIVE_RATE},
              "rules": assess(data, team), "observations": [row.model_dump(mode="json") for row in data]}
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

