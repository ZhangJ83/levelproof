from __future__ import annotations

from hashlib import sha256
import shutil
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from adapters.godot.extractor import ScopeInsufficient
from deploy import ci_check, gate_readiness


def contract(root: Path, name: str) -> Path:
    path = root / f"{name}.yaml"
    path.write_text(f"""id: {name}
scene: res://levels/{name}.tscn
watch: [game/levels/{name}.json]
predicates:
  - type: solvable
intent: Allow a playable route
""", encoding="utf-8")
    return path


def test_selects_only_affected_contract_and_reports_unmapped_files(monkeypatch, tmp_path):
    directory = tmp_path / "contracts"
    directory.mkdir()
    contract(directory, "first")
    contract(directory, "second")
    attempted = []

    def check(project, scene, godot, predicates):
        attempted.append(scene)
        raise ScopeInsufficient("unsupported test fixture")

    monkeypatch.setattr(ci_check, "check_scene", check)
    report = ci_check.run(tmp_path, directory, tmp_path / "game", Path("godot"),
                          ["game\\levels\\first.json", "maps/unmapped.json"], tmp_path / "out")
    assert attempted == ["res://levels/first.tscn"]
    assert report["contracts"][0]["status"] == "SCOPE_INSUFFICIENT"
    assert report["unmapped_level_assets"] == ["maps/unmapped.json"]
    assert (tmp_path / "out/observations/first.json").is_file()


def test_missing_model_keeps_computed_deadlock(monkeypatch, tmp_path):
    directory = tmp_path / "contracts"
    directory.mkdir()
    contract(directory, "first")

    def check(*args):
        return {"status": "PARITY_MATCH", "repro_bundle": {"level_id": "first", "overall_status": "FAIL_DEADLOCK"}}

    monkeypatch.setattr(ci_check, "check_scene", check)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    report = ci_check.run(tmp_path, directory, tmp_path / "game", Path("godot"), ["core/verifier.py"],
                          tmp_path / "out", allow_repair=True)
    row = report["contracts"][0]
    assert row["verifier"] == "FAIL_DEADLOCK"
    assert row["repair"] == "LLM_SERVICE_UNAVAILABLE"


def test_duplicate_policy_keys_are_rejected(tmp_path):
    path = contract(tmp_path, "first")
    with path.open("a", encoding="utf-8") as stream:
        stream.write("mode: OBSERVE\nmode: DISABLED\n")
    with pytest.raises(ValueError, match="unique"):
        ci_check.load_contracts(tmp_path, tmp_path)


def test_scope_observations_are_unresolved_and_bound_to_receipt(tmp_path):
    archive = tmp_path / "trace.zip"
    commit = "a" * 40
    with ZipFile(archive, "w") as output:
        output.writestr("summary.json", json.dumps({"mode": "OBSERVE", "commit": commit,
                       "contracts": [{"evidence": "observations/first.json"}]}))
        output.writestr("observations/first.json", json.dumps({
            "status": "SCOPE_INSUFFICIENT",
            "contract": {"id": "first", "predicates": [{"type": "solvable"}]},
        }))
    index = tmp_path / "index.json"
    artifact = {"archive": archive.name, "sha256": sha256(archive.read_bytes()).hexdigest(), "commit": commit,
                "observed_at": "2026-01-01T00:00:00Z", "run_id": 1, "artifact_id": 2}
    index.write_text(json.dumps({"artifacts": [artifact]}))
    observation = gate_readiness.observations(index)[0]
    assert observation.result == "UNRESOLVED" and not observation.replay_matched
    artifact["commit"] = "b" * 40
    index.write_text(json.dumps({"artifacts": [artifact]}))
    with pytest.raises(ValueError, match="receipt does not match commit"):
        gate_readiness.observations(index)



def test_saves_all_contract_evidence_before_first_repair(monkeypatch, tmp_path):
    directory = tmp_path / "contracts"
    directory.mkdir()
    for name in ("first", "second"):
        contract(directory, name)

    def check(project, scene, godot, predicates):
        level_id = Path(scene).stem
        return {"status": "PARITY_MATCH", "repro_bundle": {
            "level_id": level_id, "overall_status": "FAIL_DEADLOCK",
        }}

    destination = tmp_path / "out"
    invoked = []

    def repair(selected, project, godot, evidence, runtime_hash):
        invoked.append(selected.id)
        report = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
        assert len(report["contracts"]) == 2
        for row in report["contracts"]:
            evidence = json.loads((destination / row["evidence"]).read_text(encoding="utf-8"))
            assert row["verifier"] == "FAIL_DEADLOCK" and evidence["status"] == "PARITY_MATCH"
        return {"status": "LLM_SERVICE_UNAVAILABLE"}

    monkeypatch.setattr(ci_check, "check_scene", check)
    monkeypatch.setattr(ci_check, "_repair", repair)
    ci_check.run(tmp_path, directory, tmp_path / "game", Path("godot"),
                 ["core/verifier.py"], destination, allow_repair=True)
    assert invoked == ["first", "second"]


def test_gate_rejects_actual_observation_history_before_promotion(tmp_path):
    from deploy.ci_gate import load_promotions

    source = Path(__file__).resolve().parents[1] / "docs/enterprise_evidence"
    protected = tmp_path / "protected"
    protected.mkdir()
    index = protected / "ci_observation_index.json"
    shutil.copyfile(source / index.name, index)
    index_data = json.loads(index.read_bytes())
    for item in index_data["artifacts"]:
        name = item["archive"]
        shutil.copyfile(source / name, protected / name)
    team = protected / "team.json"
    team.write_text("{}", encoding="utf-8")
    first = gate_readiness.observations(index)[0]
    policy = protected / "policy.json"
    policy.write_text(json.dumps({
        "observation_index": index.name, "observation_index_sha256": sha256(index.read_bytes()).hexdigest(),
        "team_evidence": team.name, "team_evidence_sha256": sha256(team.read_bytes()).hexdigest(),
        "promotions": [{"rule_id": first.rule_id, "contract_sha256": "0" * 64,
                        "owner": "local-control", "decision_ref": "local-control"}],
    }), encoding="utf-8")
    digest = sha256(policy.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="INSUFFICIENT_DISTINCT_BUILDS"):
        load_promotions(tmp_path / "checkout", policy, digest)
    index.write_bytes(index.read_bytes() + b" ")
    with pytest.raises(ValueError, match="Trusted observation index SHA-256"):
        load_promotions(tmp_path / "checkout", policy, digest)
    index.write_bytes(index.read_bytes()[:-1])
    team.write_text('{"confirmations":[]}', encoding="utf-8")
    with pytest.raises(ValueError, match="Trusted attachment SHA-256"):
        load_promotions(tmp_path / "checkout", policy, digest)


@pytest.mark.parametrize(("mode", "expected_posts"), [("current", 1), ("stale", 0), ("duplicate", 0), ("bad_digest", 0)])
def test_github_observation_comment_binds_real_archive_to_current_pr(monkeypatch, mode, expected_posts):
    from deploy.ci import github_comment

    root = Path(__file__).resolve().parents[1] / "docs/enterprise_evidence"
    index = json.loads((root / "ci_observation_index.json").read_bytes())
    source = next(item for item in index["artifacts"] if item["archive"] == "ci_observation_rendered.zip")
    payload = (root / source["archive"]).read_bytes()
    repo = "Owner/project"
    commit = source["commit"]
    event = {"repository": {"full_name": repo}, "workflow_run": {
        "id": source["run_id"], "head_sha": commit, "head_branch": "changes", "head_repository": {"full_name": repo},
        "event": "pull_request", "conclusion": "success", "pull_requests": [{"number": 9}],
    }}
    writes = []
    def mock_api(endpoint, *, body=None):
        if body is not None:
            assert endpoint == f"repos/{repo}/issues/9/comments"
            writes.append(body["body"])
            return b"{}"
        if endpoint.endswith("/pulls/9"):
            return json.dumps({"state": "open", "base": {"repo": {"full_name": repo}}, "head": {
                "sha": "a"*40 if mode == "stale" else commit, "ref": "changes", "repo": {"full_name": repo},
            }}).encode()
        if "/artifacts?" in endpoint:
            return json.dumps({"artifacts": [{"id": source["artifact_id"], "name": github_comment.ARTIFACT_NAME,
                               "size_in_bytes": len(payload), "expired": False,
                               "digest": "sha256:" + ("0"*64 if mode == "bad_digest" else source["sha256"])}]}).encode()
        assert endpoint.endswith(f"/artifacts/{source['artifact_id']}/zip")
        return payload
    monkeypatch.setattr(github_comment, "gh", mock_api)
    monkeypatch.setattr(github_comment, "paged", lambda _: [
        {"user": {"login": "github-actions[bot]"},
         "body": f"<!-- levelproof-observation:{source['run_id']} -->"}] if mode == "duplicate" else [])
    if mode == "bad_digest":
        with pytest.raises(ValueError, match="GitHub digest"):
            github_comment.publish(event, "https://github.com")
    else:
        assert github_comment.publish(event, "https://github.com") is bool(expected_posts)
    assert len(writes) == expected_posts
    if writes:
        assert commit in writes[0] and "PARITY_MATCH" in writes[0] and "sluice" in writes[0]


def test_github_observation_comment_ignores_free_text_from_the_artifact():
    from deploy.ci.github_comment import comment_body

    report = {"mode": "OBSERVE", "contracts": [
        {"contract_id": "fixture", "status": "PARITY_MATCH", "verifier": "@team", "repair": "[external](https://example.invalid)"},
    ]}
    body = comment_body(report, "Owner/project", {"head_sha": "a"*40, "id": 50}, "https://github.com")
    assert "@team" not in body and "example.invalid" not in body
    assert "| `fixture` | — | PARITY_MATCH | — |" in body
