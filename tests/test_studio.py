from hashlib import sha256
import json
from pathlib import Path
import shutil

import pytest
from fastapi.testclient import TestClient

from adapters.godot.bundle_replay import ReplaySnapshot, replay_bundle
from app.server import app
from core.schema import ReproBundle

EVIDENCE = Path(__file__).resolve().parents[1] / "docs" / "enterprise_evidence"
REVIEWER = {"Authorization": "Bearer isolated-designer"}
OWNER = {"Authorization": "Bearer isolated-owner"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.delenv("LEVELPROOF_STUDIO_REVIEWERS", raising=False)
    monkeypatch.setenv("LEVELPROOF_STUDIO_ROOT", str(EVIDENCE))
    monkeypatch.setenv("LEVELPROOF_STUDIO_LEDGER", str(tmp_path / "events.sqlite"))
    monkeypatch.setenv("LEVELPROOF_STUDIO_DESIGNER_TOKEN", "isolated-designer")
    monkeypatch.setenv("LEVELPROOF_STUDIO_OWNER_TOKEN", "isolated-owner")
    monkeypatch.setenv("LEVELPROOF_STUDIO_DESIGNER_NAME", "Reviewer One")
    with TestClient(app) as session:
        yield session


def test_studio_requires_explicit_local_evidence_root(client, monkeypatch):
    monkeypatch.delenv("LEVELPROOF_STUDIO_ROOT")
    assert client.get("/studio").status_code == 404
    assert client.get("/api/studio").status_code == 404
    assert client.get("/api/health").status_code == 200


def test_studio_case_links_return_only_registered_assets(client):
    page = client.get("/studio")
    assert page.status_code == 200 and "验证工作台" in page.text
    choice = client.get("/api/studio/cases/dispatch").json()
    assert choice["review"]["candidate"]["status"] == "PARITY_MATCH"
    response = client.get("/api/studio/bundles/dispatch/base")
    assert response.json()["overall_status"] == "FAIL_DEADLOCK"
    assert "dispatch-base-repro.json" in response.headers["Content-Disposition"]
    assert client.get(choice["images"]["after"]).headers["content-type"] == "image/png"
    assert client.get("/api/studio/bundles/holdout/base").status_code == 404


def test_studio_can_open_the_latest_standalone_reproduction_archive(client, monkeypatch, tmp_path):
    root = tmp_path / "evidence"
    archive = root / "signal_dispatch/reproduction-evidence.zip"
    archive.parent.mkdir(parents=True)
    shutil.copyfile(EVIDENCE / "signal_dispatch/reproduction-evidence.zip", archive)
    monkeypatch.setenv("LEVELPROOF_STUDIO_ROOT", str(root))
    response = client.get("/api/studio/cases/dispatch")
    assert response.status_code == 200
    assert response.json()["review"]["status"] == "READY_FOR_REVIEW"


def test_patch_review_requires_current_candidate_and_authentication(client):
    path = "/api/studio/cases/dispatch/decisions"
    current = client.get("/api/studio/cases/dispatch").json()
    request = {"candidate_id": current["candidate_id"], "action": "ACCEPT", "reason": "verified local replay"}
    assert client.post(path, json=request).status_code == 401
    assert client.post(path, json={**request, "candidate_id": "0" * 64}, headers=REVIEWER).status_code == 409
    accepted = client.post(path, json=request, headers=REVIEWER)
    assert accepted.status_code == 201 and accepted.json()["actor"] == "designer/Reviewer One"
    assert client.get("/api/studio/cases/dispatch").json()["reviews"][0]["decision"] == "ACCEPT"
    assert client.get("/api/studio/cases/amber").json()["reviews"] == []


def test_gate_requests_distinguish_owner_authority_and_ci_state(client):
    path = "/api/studio/gate-events"
    first = client.get("/api/studio").json()["gate"]["rules"][0]
    fields = {"rule_id": first["rule_id"], "reason": "observation fixture"}
    assert client.post(path, json={**fields, "action": "DISABLED"}, headers=REVIEWER).status_code == 403
    assert client.post(path, json={**fields, "action": "BLOCKING"}, headers=OWNER).status_code == 409
    assert client.post(path, json={**fields, "action": "CONFIRM"}, headers=REVIEWER).status_code == 201
    assert client.post(path, json={**fields, "action": "DISABLED"}, headers=OWNER).status_code == 201
    updated = client.get("/api/studio").json()
    assert updated["gate"]["rules"][0]["reported_mode"] == "OBSERVE"
    assert [event["decision"] for event in updated["gate_events"]] == ["DISABLED", "CONFIRM"]



def test_dispatch_comparison_matches_the_selected_runtime_bundle(client):
    path = "/api/studio/cases/dispatch"
    result = client.get(path).json()
    first, second = result["candidate_options"]
    assert first["impact"]["touched_zones"] == []
    assert second["impact"]["touched_zones"] == ["signal_station"]
    for option, x in [(first, 3), (second, 4)]:
        params = {"candidate_id": option["candidate_id"]}
        bundle = client.get("/api/studio/bundles/dispatch/candidate", params=params).json()
        assert bundle["patch_applied"]["operations"][0]["entity"]["x"] == x
        case = client.get(path, params=params).json()
        assert case["review"]["candidate"]["status"] == "PARITY_MATCH"
        assert case["review"]["base"]["repro_bundle"]["overall_status"] == "FAIL_DEADLOCK"


@pytest.mark.parametrize("tamper, expected", [
    ("rules", "rules digest"),
    ("witness", "contract or witness"),
])
def test_replay_rejects_modified_archive_before_godot(client, tamper, expected):
    payload = client.get("/api/studio/bundles/amber/base").json()
    snapshot = ReplaySnapshot.model_validate(payload["godot_replay"])
    bundle = ReproBundle.model_validate(payload)
    assert sha256(snapshot.base_rules.encode("utf-8")).hexdigest() == snapshot.base_rules_sha256
    if tamper == "rules":
        snapshot.base_rules += " "
    else:
        result = next(row for row in bundle.predicate_results if row.terminal_failure_event)
        result.witness_actions.append("E")
    source = EVIDENCE.parents[1] / "pilot" / "godot"
    with pytest.raises(ValueError, match=expected):
        replay_bundle(source, Path("unused-godot"), bundle, snapshot)


def test_named_confirmations_are_unique_revocable_and_ready_to_export(client, tmp_path, monkeypatch):
    roster = tmp_path / "reviewers.json"
    entries = [
        {"id": "qa-one", "token_sha256": sha256(b"named-reviewer-one").hexdigest()},
        {"id": "qa-two", "token_sha256": sha256(b"named-reviewer-two").hexdigest()},
    ]
    roster.write_text(json.dumps({"reviewers": entries}), encoding="utf-8")
    monkeypatch.setenv("LEVELPROOF_STUDIO_REVIEWERS", str(roster))
    first = {"Authorization": "Bearer named-reviewer-one"}
    second = {"Authorization": "Bearer named-reviewer-two"}
    path = "/api/studio/gate-events"
    export = "/api/studio/confirmations/export"
    rule = client.get("/api/studio").json()["gate"]["rules"][0]
    payload = {"rule_id": rule["rule_id"], "action": "CONFIRM", "reason": "reviewed on local control"}
    assert client.post(path, json=payload, headers=first).status_code == 201
    assert client.post(path, json=payload, headers=first).status_code == 409
    assert client.post(path, json={**payload, "action": "OBSERVE"}, headers=first).status_code == 403
    assert client.post(path, json=payload, headers=second).status_code == 201
    assert client.get(export, headers=first).status_code == 403

    current = client.get("/api/studio").json()["gate"]["rules"][0]
    assert current["local_confirmation_count"] == 2
    assert current["contract_confirmation_count"] == rule["contract_confirmation_count"]
    assert not current["eligible_for_owner_review"]
    exported = client.get(export, headers=OWNER).json()
    assert {row["reviewer"] for row in exported["confirmations"]} == {"qa-one", "qa-two"}

    withdrawal = {**payload, "action": "REVOKE_CONFIRMATION", "reason": "local control revocation"}
    assert client.post(path, json=withdrawal, headers=first).status_code == 201
    assert client.post(path, json=withdrawal, headers=first).status_code == 409
    remaining = client.get(export, headers=OWNER).json()["confirmations"]
    assert [row["reviewer"] for row in remaining] == ["qa-two"]

    entries[1]["token_sha256"] = entries[0]["token_sha256"]
    roster.write_text(json.dumps({"reviewers": entries}), encoding="utf-8")
    assert client.get(export, headers=OWNER).status_code == 503


def test_adoption_requires_review_and_counts_withdrawal_per_repaired_rule(client):
    path = "/api/studio/cases/dispatch"
    first, second = client.get(path).json()["candidate_options"]
    assert first["rule_ids"] == second["rule_ids"] and first["rule_ids"]

    def act(candidate, action, token):
        return client.post(path + "/decisions", headers=token, json={
            "candidate_id": candidate["candidate_id"], "action": action, "reason": "local lifecycle control",
        }).status_code

    assert act(first, "ADOPT", OWNER) == 409
    assert act(first, "ACCEPT", REVIEWER) == 201
    assert act(second, "ACCEPT", REVIEWER) == 201
    assert act(first, "ADOPT", REVIEWER) == 403
    assert act(first, "ADOPT", OWNER) == 201
    assert act(second, "ADOPT", OWNER) == 409
    assert act(first, "REJECT", REVIEWER) == 409
    result = client.get(path).json()
    assert {item["lifecycle"] for item in result["candidate_options"]} == {"ADOPTED", "APPROVED"}
    assert all(row["decided"] == row["adopted"] == 1 for row in result["adoption_by_rule"])

    assert act(first, "WITHDRAW_ADOPTION", OWNER) == 201
    assert act(second, "ADOPT", OWNER) == 201
    final = client.get(path).json()
    assert {item["lifecycle"] for item in final["candidate_options"]} == {"WITHDRAWN", "ADOPTED"}
    assert all(row["decided"] == 2 and row["adopted"] == row["withdrawn"] == 1
               for row in final["adoption_by_rule"])
    assert client.get("/api/studio/cases/amber").json()["reviews"] == []


def test_local_appeal_registers_a_pinned_negative_candidate_without_changing_the_rule(client, monkeypatch):
    case = client.get("/api/studio/cases/dispatch").json()
    rule = next(item for item in case["appeals"] if item["predicate"]["type"] == "solvable")
    path = "/api/studio/cases/dispatch/appeals"
    item = {"candidate_id": case["candidate_id"], "rule_id": rule["rule_id"],
            "action": "APPEAL", "reason": "QA controlled appeal"}
    assert client.post(path, json=item).status_code == 401
    submitted = client.post(path, json=item, headers=REVIEWER)
    assert submitted.status_code == 201
    assert client.post(path, json=item, headers=REVIEWER).status_code == 409
    owner = {**item, "action": "REGISTER_NEGATIVE", "reason": "Owner control acknowledgment"}
    assert client.post(path, json=owner, headers=REVIEWER).status_code == 403
    confirmed = client.post(path, json=owner, headers=OWNER)
    assert confirmed.status_code == 201
    body = confirmed.json()
    candidate = body["regression_candidate"]
    assert candidate["proposed_expected_verdict"] == "PASS"
    assert candidate["observed"]["repro_bundle"]["overall_status"] == "FAIL_DEADLOCK"
    assert [row["decision"] for row in candidate["events"]] == ["APPEAL", "REGISTER_NEGATIVE"]
    assert client.post(path, json=owner, headers=OWNER).status_code == 409
    saved = f"/api/studio/regression-candidates/{body['event']['id']}"
    assert client.get(saved, headers=REVIEWER).status_code == 403
    monkeypatch.delenv("LEVELPROOF_STUDIO_ROOT")
    assert client.get(saved, headers=OWNER).json() == candidate


def test_file_backed_roles_keep_owner_actions_and_independent_confirmations_separate(client, tmp_path, monkeypatch):
    roster = tmp_path / "reviewers.json"
    credentials = {"designer": "file-designer", "reviewer": "file-qa", "owner": "file-owner"}
    roster.write_text(json.dumps({"reviewers": [
        {"id": name, "role": role, "token_sha256": sha256(name.encode()).hexdigest()}
        for role, name in credentials.items()
    ]}), encoding="utf-8")
    monkeypatch.setenv("LEVELPROOF_STUDIO_REVIEWERS", str(roster))
    monkeypatch.delenv("LEVELPROOF_STUDIO_DESIGNER_TOKEN")
    monkeypatch.delenv("LEVELPROOF_STUDIO_OWNER_TOKEN")
    headers = {role: {"Authorization": f"Bearer {name}"} for role, name in credentials.items()}
    path = "/api/studio/gate-events"
    rule = client.get("/api/studio").json()["gate"]["rules"][0]
    payload = {"rule_id": rule["rule_id"], "action": "CONFIRM", "reason": "Local control"}
    for role in headers:
        result = client.post(path, json=payload, headers=headers[role])
        assert result.status_code == 201
        assert result.json()["actor"] == f"{role}/{credentials[role]}"
    export = "/api/studio/confirmations/export"
    assert client.get(export, headers=headers["designer"]).status_code == 403
    assert client.get(export, headers=headers["reviewer"]).status_code == 403
    result = client.get(export, headers=headers["owner"])
    assert result.status_code == 200
    assert [row["reviewer"] for row in result.json()["confirmations"]] == ["file-qa"]
    assert client.get("/api/studio").json()["gate"]["rules"][0]["local_confirmation_count"] == 1


def test_diagnostic_controls_remain_separate_from_approved_builds(client, tmp_path, monkeypatch):
    amber = client.get("/api/studio/cases/amber").json()
    assert amber["review"]["candidate"]["status"] == "PARITY_MATCH"
    controls = amber["diagnostic_controls"]
    assert controls["parity"]["status"] == "PARITY_MISMATCH"
    assert controls["parity"]["trace_protocol"] == "state+triggers-v1"
    assert controls["parity"]["mismatch"]["field"] == "triggers_fired"
    assert controls["parity"]["build_id"] != amber["review"]["candidate"]["repro_bundle"]["build_id"]
    assert controls["preflight"]["status"] == "SCOPE_INSUFFICIENT"
    assert {item["node_type"] for item in controls["preflight"]["unsupported_nodes"]} == {
        "RigidBody2D", "Timer", "TileMapLayer",
    }
    assert client.get("/api/studio/cases/dispatch").json()["diagnostic_controls"] == {}

    shutil.copyfile(EVIDENCE / "review_amber.json", tmp_path / "review_amber.json")
    monkeypatch.setenv("LEVELPROOF_STUDIO_ROOT", str(tmp_path))
    assert client.get("/api/studio/cases/amber").json()["diagnostic_controls"] == {}
