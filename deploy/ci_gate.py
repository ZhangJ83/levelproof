"""Admission and evaluation of rule gates governed by a trusted CI policy."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.schema import Predicate, PredicateReport
from deploy.gate_readiness import TeamEvidence, assess, observations, relevant_replays, requires_trigger_trace, rule_id

Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Promotion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: Nonempty
    contract_sha256: Digest
    owner: Nonempty
    decision_ref: Nonempty


class GatePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    observation_index: Nonempty
    observation_index_sha256: Digest
    team_evidence: Nonempty
    team_evidence_sha256: Digest
    promotions: list[Promotion] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_promotions(self):
        if len({item.rule_id for item in self.promotions}) != len(self.promotions):
            raise ValueError("A rule can be promoted only once")
        return self


def load_promotions(repo: Path, policy_path: Path, expected_sha256: str) -> dict[str, Promotion]:
    policy_path = policy_path.resolve()
    if policy_path.is_relative_to(repo.resolve()):
        raise ValueError("Gate policy must be supplied outside the checkout")
    content = policy_path.read_bytes()
    if sha256(content).hexdigest() != expected_sha256:
        raise ValueError("Gate policy SHA-256 does not match the protected configuration")
    policy = GatePolicy.model_validate_json(content)

    def attachment(name: str) -> Path:
        relative = PurePosixPath(name)
        target = (policy_path.parent / name).resolve()
        if relative.is_absolute() or not target.is_relative_to(policy_path.parent) or target.is_relative_to(repo.resolve()):
            raise ValueError("Gate evidence must be inside the trusted policy directory and outside the checkout")
        return target

    index = attachment(policy.observation_index)
    team_content = attachment(policy.team_evidence).read_bytes()
    if sha256(team_content).hexdigest() != policy.team_evidence_sha256:
        raise ValueError(f"Trusted attachment SHA-256 does not match: {policy.team_evidence}")
    team = TeamEvidence.model_validate_json(team_content)
    history = observations(index, expected_sha256=policy.observation_index_sha256)
    readiness = {row["rule_id"]: row for row in assess(history, team)}
    for promotion in policy.promotions:
        row = readiness.get(promotion.rule_id)
        if row is None or not row["eligible_for_owner_review"]:
            reasons = row["reasons"] if row else ["NO_OBSERVATION_HISTORY"]
            raise ValueError(f"Rule {promotion.rule_id} is not ready for BLOCKING: " + ", ".join(reasons))
    return {item.rule_id: item for item in policy.promotions}


def check_pins(repo: Path, contracts: list, promotions: dict[str, Promotion]) -> None:
    declared = {}
    for contract, relative in contracts:
        for predicate in contract.predicates:
            identity = rule_id(contract.id, predicate)
            if identity in promotions:
                declared[identity] = (relative, contract.mode)
    for identity, promotion in promotions.items():
        if identity not in declared:
            raise ValueError(f"Promoted rule is missing from the checkout: {identity}")
        relative, mode = declared[identity]
        if mode != "OBSERVE" or sha256((repo / relative).read_bytes()).hexdigest() != promotion.contract_sha256:
            raise ValueError(f"Promoted contract changed and needs protected review: {relative}")


def evaluate_gate(scene: str, predicate: Predicate, evidence: dict, promotion: Promotion) -> dict:
    bundle = evidence.get("repro_bundle", {})
    results = [PredicateReport.model_validate(raw) for raw in bundle.get("predicate_results", [])]
    matches = [item for item in results if item.predicate == predicate]
    decision = "UNVERIFIED"
    if evidence["status"] == "PARITY_MATCH" and len(matches) == 1 and matches[0].status.value != "UNKNOWN":
        result = matches[0]
        _, verified = relevant_replays(result, evidence["replays"], require_triggers=requires_trigger_trace(predicate.type))
        if verified:
            decision = "PASS" if result.passed else "BLOCKED"
    return {
        "rule_id": rule_id(scene, predicate), "contract_id": scene, "mode": "BLOCKING", "decision": decision,
        "build_id": bundle.get("build_id"), "owner_decision_ref": promotion.decision_ref,
    }

