"""Analyze recorded, paired vendor sessions. This module does not simulate competitors."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from hashlib import file_digest, sha256
from math import comb
import re
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from core.schema import ReproBundle


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    def verify(self, root: Path) -> Path:
        path = (root / self.path).resolve()
        if Path(self.path).is_absolute() or not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"Evidence is missing or outside the evidence directory: {self.path}")
        with path.open("rb") as stream:
            checksum = file_digest(stream, "sha256").hexdigest()
        if path.stat().st_size == 0 or checksum != self.sha256:
            raise ValueError(f"Empty or changed evidence artifact: {self.path}")
        return path


class Adjudication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer_id: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    accepted_cases: dict[str, Literal["PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET", "FAIL_PATCH_INVALID"]]
    evidence: Evidence


class Session(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    tool: Literal["levelproof", "gamedriver", "modl"]
    scenario_id: str
    revision: int = Field(ge=0)
    build_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    case_kind: str
    expected_violation: bool
    reported_violation: bool
    reproducible: bool
    operator_id: str = Field(min_length=1)
    tool_version: str = Field(min_length=1)
    compute_profile: str = Field(min_length=1)
    execution_build_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    build_change_evidence: Evidence | None = None
    outcome: Literal["completed", "timeout", "incomplete"]
    author_and_maintain_minutes: float | None = Field(default=None, ge=0)
    reproduce_and_locate_minutes: float | None = Field(default=None, ge=0)
    detection_to_review_patch_minutes: float | None = Field(default=None, ge=0)
    verified_patch_evidence: Evidence | None = None
    evidence: Evidence
    budget_minutes: float = Field(gt=0)
    started_at: AwareDatetime
    ended_at: AwareDatetime
    first_detection_at: AwareDatetime | None = None

    @property
    def detected_within_window(self) -> bool:
        first = self.first_detection_at
        return first is not None and (first - self.started_at).total_seconds() <= self.budget_minutes * 60

    @model_validator(mode="after")
    def validate_outcomes(self):
        if not all(value.strip() for value in (self.operator_id, self.tool_version, self.compute_profile)):
            raise ValueError("Operator, version, and compute profile must be recorded")
        if self.execution_build_sha256 != self.build_sha256 and not self.build_change_evidence:
            raise ValueError("An instrumented build requires build change evidence")
        if self.ended_at < self.started_at:
            raise ValueError("Session end precedes its start")
        if self.reported_violation != (self.first_detection_at is not None):
            raise ValueError("Each reported violation needs a first detection timestamp")
        if self.first_detection_at is not None and not self.started_at <= self.first_detection_at <= self.ended_at:
            raise ValueError("First detection must fall inside the recorded session")
        if self.reproducible and not self.reported_violation:
            raise ValueError("Only a reported violation can have an automatic reproduction")
        if self.reproduce_and_locate_minutes is not None and not self.reproducible:
            raise ValueError("QA localization timing requires a reproduced violation")
        if self.detection_to_review_patch_minutes is not None and not self.verified_patch_evidence:
            raise ValueError("Patch timing requires verified patch evidence")
        if self.verified_patch_evidence and not (self.expected_violation and self.reported_violation and self.reproducible):
            raise ValueError("A verified repair must address a reproducible true violation")
        return self


def contract_digest(bundle: ReproBundle) -> str:
    predicates = sorted(json.dumps(item.predicate.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
                        for item in bundle.predicate_results)
    return sha256(json.dumps(predicates, separators=(",", ":")).encode("utf-8")).hexdigest()


def replay_build_matches(evidence: dict, bundle: ReproBundle) -> bool:
    return (evidence["status"] == "PARITY_MATCH"
            and bundle.build_id.startswith("godot-pck:")
            and bundle.build_id.endswith(":" + evidence["identity"]["build_pack_sha256"])
            and bool(evidence["replays"])
            and all(item["status"] == "PARITY_MATCH" and item["mismatch"] is None for item in evidence["replays"]))


def verify_patch_receipt(path: Path, source_sha256: str, registered_case: dict | None = None) -> None:
    document = json.loads(path.read_bytes())
    if document["source_build_sha256"] != source_sha256:
        raise ValueError("Patch receipt is not bound to the session build")
    review = document["review"]
    base, candidate = review["base"], review["candidate"]
    baseline = ReproBundle.model_validate(base["repro_bundle"])
    bundle = ReproBundle.model_validate(candidate["repro_bundle"])
    baseline_hash = baseline.patched_level_sha256
    baseline_contract = contract_digest(baseline)
    if registered_case is None:
        if base["identity"]["build_pack_sha256"] != source_sha256:
            raise ValueError("Patch baseline does not match the session build")
    elif (baseline_hash, baseline_contract, baseline.overall_status) != (
        registered_case["level_sha256"], registered_case["contracts_sha256"], registered_case["reference_verdict"],
    ):
        raise ValueError("Patch baseline does not match the registered level, contracts and verdict")

    lock_reports = [item for item in bundle.predicate_results if item.predicate.type == "locked_fields"
                    and (item.predicate.paths or item.predicate.constraint_locks)]
    patch = bundle.patch_applied
    if (review["status"] != "READY_FOR_REVIEW" or not replay_build_matches(base, baseline)
            or not replay_build_matches(candidate, bundle) or not baseline.overall_status.startswith("FAIL")
            or bundle.overall_status != "PASS" or not bundle.overall_passed or not (patch and patch.operations)
            or not lock_reports or not all(item.passed for item in lock_reports)
            or not baseline_hash or baseline.base_level_sha256 != baseline_hash
            or bundle.base_level_sha256 != baseline_hash or patch.base_level_sha256 != baseline_hash
            or not bundle.patched_level_sha256 or bundle.patched_level_sha256 == baseline_hash
            or contract_digest(bundle) != baseline_contract):
        raise ValueError("Patch receipt lacks verified Godot replay or passing lock evidence")


class Comparison(BaseModel):
    rival: Literal["gamedriver", "modl"]
    sessions: list[Session]
    qa_budget_minutes: float = Field(default=10, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_pairs(self):
        cases = {session.scenario_id for session in self.sessions}
        allowed_counts = {10, 30} if self.rival == "modl" else {10}
        if len(cases) not in allowed_counts:
            raise ValueError("Scenario count is invalid for the selected comparison protocol")
        pairs = self.pairs()
        for case in cases:
            revisions = {key[1] for key in pairs if key[0] == case}
            if (self.rival == "gamedriver" and revisions != {0, 1, 2, 3}) or (self.rival == "modl" and len(revisions) != 1):
                raise ValueError(f"Missing preregistered revisions on {case}")
        return self

    def check_registered_builds(self, manifest: dict) -> None:
        if self.qa_budget_minutes != manifest.get("qa_budget_minutes", 10):
            raise ValueError("QA time cap differs from the registered protocol")
        registered = {}
        for row in manifest["rows"]:
            key = row["scenario_id"], row["revision"]
            if key in registered:
                raise ValueError(f"Duplicate registered scenario {key}")
            if any(not isinstance(row.get(field), str) or not re.fullmatch("[a-f0-9]{64}", row[field])
                   for field in ("level_sha256", "contracts_sha256")):
                raise ValueError(f"Registered case lacks level and contract identity on {key}")
            registered[key] = row
        pairs = self.pairs()
        if self.rival == "modl" and set(pairs) != set(manifest["modl_revisions"].items()):
            raise ValueError("Missing or unexpected preregistered modl pairs")
        if self.rival == "modl" and len(pairs) == 30 and manifest.get("min_paired_measured_qa") != 6:
            raise ValueError("Expanded modl protocol requires six measured QA pairs")
        for key, (ours, _) in pairs.items():
            if self.rival == "modl" and manifest["modl_revisions"].get(key[0]) != key[1]:
                raise ValueError(f"Wrong preregistered modl revision on {key}")
            row = registered.get(key)
            if not row or (ours.build_sha256, ours.case_kind) != (row["build_sha256"], row["case_kind"]):
                raise ValueError(f"Build or case type differs from the registered Godot stimulus on {key}")
            reference = row["reference_verdict"]
            if reference not in {"PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET", "FAIL_PATCH_INVALID"}:
                raise ValueError(f"Undecided reference on {key}")
            if ours.expected_violation != (reference != "PASS"):
                raise ValueError(f"Reference verdict differs from the matched case on {key}")
            if ours.budget_minutes != row.get("budget_minutes", 10):
                raise ValueError(f"Session time window differs from the registered budget on {key}")

    def check_evidence(self, manifest: dict, manifest_hash: str, adjudication: Adjudication, root: Path) -> None:
        root = root.resolve()
        if not adjudication.reviewer_id.strip() or adjudication.manifest_sha256 != manifest_hash:
            raise ValueError("Independent adjudication does not identify the registered manifest")
        people = {session.operator_id.strip().casefold() for session in self.sessions}
        if adjudication.reviewer_id.strip().casefold() in people:
            raise ValueError("The reference adjudicator cannot also be a session operator")
        expected = {f"{row['scenario_id']}/{row['revision']}": row["reference_verdict"] for row in manifest["rows"]}
        if adjudication.accepted_cases != expected:
            raise ValueError("Independent adjudication must confirm every registered case")
        reference = adjudication.evidence.verify(root)
        used = {reference}
        used_digests = {adjudication.evidence.sha256}
        registered = {(row["scenario_id"], row["revision"]): row for row in manifest["rows"]}
        for session in self.sessions:
            artifact = session.evidence.verify(root)
            if artifact in used or session.evidence.sha256 in used_digests:
                raise ValueError(f"Session evidence must identify a distinct recording: {session.evidence.path}")
            used.add(artifact)
            used_digests.add(session.evidence.sha256)
            if session.build_change_evidence:
                session.build_change_evidence.verify(root)
            if session.verified_patch_evidence:
                verify_patch_receipt(session.verified_patch_evidence.verify(root), session.execution_build_sha256,
                                     registered[(session.scenario_id, session.revision)])

    def pairs(self):
        indexed = defaultdict(dict)
        for session in self.sessions:
            key = session.scenario_id, session.revision
            if session.tool in indexed[key]:
                raise ValueError(f"Duplicate session for {key}")
            indexed[key][session.tool] = session
        result = {}
        for key, sessions in indexed.items():
            if set(sessions) != {"levelproof", self.rival}:
                raise ValueError(f"Missing pair on {key}")
            ours, rival = sessions["levelproof"], sessions[self.rival]
            for invariant in ("build_sha256", "execution_build_sha256", "case_kind",
                              "expected_violation", "budget_minutes", "compute_profile"):
                if getattr(ours, invariant) != getattr(rival, invariant):
                    raise ValueError(f"Noncomparable {invariant} on {key}")
            result[key] = ours, rival
        return result


def analyze(comparison: Comparison) -> dict:
    pairs = list(comparison.pairs().values())
    positives = [(ours, rival) for ours, rival in pairs if ours.expected_violation]
    focus = positives if comparison.rival == "gamedriver" else [
        (ours, rival) for ours, rival in positives if ours.case_kind in {"bypass_escape", "compound_lock_energy", "irreversible_trap", "ordering_violation"}
    ]
    our_hits = sum(ours.detected_within_window for ours, _ in focus)
    their_hits = sum(rival.detected_within_window for _, rival in focus)
    gains = sum(ours.detected_within_window and not rival.detected_within_window for ours, rival in focus)
    losses = sum(rival.detected_within_window and not ours.detected_within_window for ours, rival in focus)
    discordant = gains + losses
    p_two_sided = min(1.0, 2 * sum(comb(discordant, i) for i in range(min(gains, losses) + 1)) / 2**discordant)
    measured_qa = None
    if comparison.rival == "gamedriver":
        timed = [(ours.author_and_maintain_minutes, rival.author_and_maintain_minutes)
                 for ours, rival in pairs if ours.outcome == rival.outcome == "completed"
                 and ours.author_and_maintain_minutes is not None and rival.author_and_maintain_minutes is not None]
        our_total = sum(a for a, _ in timed)
        their_total = sum(b for _, b in timed)
        time_n = len(timed)
        time_eligible = time_n == len(pairs)
        timing_scope = "complete paired authoring and maintenance only"
    else:
        def capped(row: Session) -> float:
            if row.detected_within_window and row.reproducible and row.reproduce_and_locate_minutes is not None:
                return min(row.reproduce_and_locate_minutes, comparison.qa_budget_minutes)
            return comparison.qa_budget_minutes

        our_total = sum(capped(ours) for ours, _ in focus)
        their_total = sum(capped(rival) for _, rival in focus)
        time_n = len(focus)
        time_eligible = bool(focus)
        observed = [(ours.reproduce_and_locate_minutes, rival.reproduce_and_locate_minutes)
                    for ours, rival in focus
                    if ours.detected_within_window and rival.detected_within_window
                    and ours.reproduce_and_locate_minutes is not None and rival.reproduce_and_locate_minutes is not None
                    and max(ours.reproduce_and_locate_minutes, rival.reproduce_and_locate_minutes) <= comparison.qa_budget_minutes]
        observed_ours = sum(a for a, _ in observed)
        observed_rival = sum(b for _, b in observed)
        measured_qa = {"n": len(observed), "levelproof": observed_ours, comparison.rival: observed_rival,
                       "saving_fraction": 1 - observed_ours / observed_rival if observed_rival else None}
        timing_scope = "all focused positives; unresolved QA work charged at the registered cap"
    saving = 1 - our_total / their_total if time_eligible and their_total else None
    maintenance = None
    if comparison.rival == "gamedriver":
        maintenance = {}
        for revision in range(4):
            values = [(ours.author_and_maintain_minutes, rival.author_and_maintain_minutes)
                      for ours, rival in pairs if ours.revision == revision and ours.outcome == rival.outcome == "completed"
                      and ours.author_and_maintain_minutes is not None and rival.author_and_maintain_minutes is not None]
            maintenance[revision] = {
                "levelproof": sum(a for a, _ in values), comparison.rival: sum(b for _, b in values), "n": len(values),
            }
    patches = {
        tool: {
            "evidence_count": sum(row.detected_within_window and row.verified_patch_evidence is not None
                                  for row in comparison.sessions if row.tool == tool),
            "timed_minutes": [
                row.detection_to_review_patch_minutes for row in comparison.sessions
                if row.tool == tool and row.detected_within_window and row.verified_patch_evidence is not None
                and row.detection_to_review_patch_minutes is not None
            ],
        }
        for tool in ("levelproof", comparison.rival)
    }
    time_threshold = saving is not None and saving >= 0.30 - 1e-12
    if comparison.rival == "gamedriver":
        criteria = {"detection_at_least_equal": bool(focus) and our_hits >= their_hits,
                    "maintenance_saving_at_least_30_percent": time_threshold,
                    "verified_reviewable_patch": patches["levelproof"]["evidence_count"] > 0}
    else:
        measured_saving = measured_qa["saving_fraction"]
        min_pairs = 6 if len(pairs) == 30 else 1
        criteria = {"higher_recall_exact_p_below_0_05": bool(focus) and our_hits > their_hits and p_two_sided < 0.05,
                    "qa_saving_at_least_30_percent": time_threshold and measured_saving is not None
                    and measured_qa["n"] >= min_pairs and measured_saving >= 0.30 - 1e-12}
    outcomes = {tool: {state: sum(row.tool == tool and row.outcome == state for row in comparison.sessions)
                       for state in ("completed", "timeout", "incomplete")}
                for tool in ("levelproof", comparison.rival)}
    return {
        "rival": comparison.rival, "paired_sessions": len(pairs), "focus_positive_count": len(focus),
        "detection_scope": "First detection within each registered session window",
        "late_detections": {tool: sum(row.reported_violation and not row.detected_within_window
                                    for row in comparison.sessions if row.tool == tool)
                            for tool in ("levelproof", comparison.rival)},
        "hits": {"levelproof": our_hits, comparison.rival: their_hits},
        "recall": {"levelproof": our_hits / len(focus) if focus else None,
                   comparison.rival: their_hits / len(focus) if focus else None},
        "negative_control_count": len(pairs) - len(positives),
        "false_alarms": {"levelproof": sum(ours.detected_within_window for ours, _ in pairs if not ours.expected_violation),
                         comparison.rival: sum(rival.detected_within_window for _, rival in pairs if not rival.expected_violation)},
        "discordant_pairs": {"gain": gains, "loss": losses},
        "exact_mcnemar_p_two_sided": p_two_sided if comparison.rival == "modl" and focus else None,
        "minutes": {"levelproof": our_total, comparison.rival: their_total, "n": time_n},
        "timing_scope": timing_scope, "time_saving_fraction": saving, "outcomes": outcomes,
        "maintenance_by_revision": maintenance, "paired_measured_qa": measured_qa,
        "min_paired_measured_qa": (6 if len(pairs) == 30 else 1) if comparison.rival == "modl" else None,
        "missing_or_capped_qa": {
            tool: sum(not row.detected_within_window or not row.reproducible or row.reproduce_and_locate_minutes is None or
                      row.reproduce_and_locate_minutes >= comparison.qa_budget_minutes
                      for pair in focus for row in pair if row.tool == tool)
            for tool in ("levelproof", comparison.rival)
        } if comparison.rival == "modl" else None,
        "criteria": criteria, "all_criteria_met": all(criteria.values())
        and not any(outcome["incomplete"] for outcome in outcomes.values()),
        "levelproof_reproducible": sum(ours.detected_within_window and ours.reproducible for ours, _ in focus),
        "reviewable_patch": patches,
        "rival_reproducible": sum(rival.detected_within_window and rival.reproducible for _, rival in focus),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sessions", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True, help="Registered and adjudicated scenario manifest")
    parser.add_argument("--manifest-sha256", required=True, help="Independently registered manifest digest")
    parser.add_argument("--adjudication", type=Path, required=True, help="Independent review snapshot and artifact reference")
    parser.add_argument("--evidence-root", type=Path, required=True, help="Directory containing original session records")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    session_bytes = args.sessions.read_bytes()
    comparison = Comparison.model_validate_json(session_bytes)
    manifest_bytes = args.manifest.read_bytes()
    manifest_hash = sha256(manifest_bytes).hexdigest()
    if manifest_hash != args.manifest_sha256:
        parser.error("The scenario manifest differs from the independently registered digest")
    manifest = json.loads(manifest_bytes)
    adjudication_bytes = args.adjudication.read_bytes()
    adjudication = Adjudication.model_validate_json(adjudication_bytes)
    comparison.check_registered_builds(manifest)
    comparison.check_evidence(manifest, manifest_hash, adjudication, args.evidence_root)
    result = analyze(comparison)
    result["manifest_sha256"] = manifest_hash
    result["session_receipt_sha256"] = sha256(session_bytes).hexdigest()
    result["adjudication_sha256"] = sha256(adjudication_bytes).hexdigest()
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
