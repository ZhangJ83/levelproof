"""Publish a completed LevelProof observation using only trusted workflow metadata."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode
from zipfile import ZipFile


ARTIFACT_NAME = "levelproof-contract-report"
VERDICTS = {"PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET", "FAIL_PATCH_INVALID", "UNKNOWN"}
REPLAY = {"PARITY_MATCH", "PARITY_MISMATCH", "SCOPE_INSUFFICIENT", "NO_REPLAY_EVIDENCE", "DISABLED"}
REPAIR = {"NOT_NEEDED", "SUGGESTION_VERIFIED", "NO_VERIFIED_REPAIR", "LLM_SERVICE_UNAVAILABLE", "NOT_RUN",
          "EVIDENCE_INSUFFICIENT"}


def gh(endpoint: str, *, body: dict | None = None) -> bytes:
    cmd = ["gh", "api", endpoint]
    if body is not None:
        cmd.extend(["--method", "POST", "--input", "-"])
    return subprocess.run(cmd, input=json.dumps(body).encode("utf-8") if body is not None else None,
                          check=True, stdout=subprocess.PIPE, timeout=30).stdout


def paged(endpoint: str) -> list:
    result = subprocess.run(["gh", "api", "--paginate", "--slurp", endpoint], check=True,
                            stdout=subprocess.PIPE, timeout=45)
    return [item for page in json.loads(result.stdout) for item in page]


def pull_requests(repo: str, run: dict) -> list[dict]:
    if candidates := run.get("pull_requests"):
        return candidates
    # Workflow events can omit PR associations for a fork. Query the exact head via GitHub.
    owner = run["head_repository"]["owner"]["login"]
    branch = run["head_branch"]
    return paged(f"repos/{repo}/pulls?" + urlencode({"state": "open", "head": f"{owner}:{branch}", "per_page": 100}))


def matched_pr(repo: str, run: dict) -> int | None:
    if run.get("event") != "pull_request" or run.get("conclusion") != "success":
        return None
    head_repository = (run.get("head_repository") or {}).get("full_name")
    if not head_repository:
        return None
    numbers = set()
    for candidate in pull_requests(repo, run):
        number = candidate.get("number")
        if type(number) is not int or number <= 0:
            continue
        pr = json.loads(gh(f"repos/{repo}/pulls/{number}"))
        base, head = pr["base"], pr["head"]
        if (pr["state"] == "open" and base["repo"]["full_name"] == repo and head["sha"] == run["head_sha"]
                and (head.get("repo") or {}).get("full_name") == head_repository and head["ref"] == run["head_branch"]):
            numbers.add(number)
    return next(iter(numbers)) if len(numbers) == 1 else None


def read_summary(payload: bytes, head_sha: str) -> dict:
    with ZipFile(BytesIO(payload)) as archive:
        members = [entry for entry in archive.infolist() if entry.filename == "summary.json"]
        if len(members) != 1 or members[0].file_size > 128 * 1024:
            raise ValueError("Observation artifact lacks a unique bounded summary")
        summary = json.loads(archive.read(members[0]))
    if summary.get("mode") != "OBSERVE" or summary.get("commit") != head_sha:
        raise ValueError("Observation summary does not identify the current PR head")
    return summary


def comment_body(summary: dict, repo: str, run: dict, server_url: str) -> str:
    run_id = int(run["id"])
    marker = f"<!-- levelproof-observation:{run_id} -->"
    rows = [marker, "### LevelProof contract observation", "",
            f"Commit `{run['head_sha']}` · [Run and replay artifact]({server_url}/{repo}/actions/runs/{run_id})", ""]
    if summary.get("input_error"):
        rows += ["The observation inputs could not be validated. See the run for details."]
    else:
        contracts = summary.get("contracts", [])
        if not isinstance(contracts, list):
            raise ValueError("Observation has invalid contract rows")
        if not contracts:
            rows += ["No registered contract matched the changed paths."]
        else:
            rows += ["| Contract | Verdict | Godot replay | Repair |", "| --- | --- | --- | --- |"]
            for contract in contracts[:50]:
                name = contract.get("contract_id", "")
                if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", name):
                    raise ValueError("Observation contains an invalid contract ID")
                fields = [contract.get("verifier"), contract.get("status"), contract.get("repair")]
                safe = [value if isinstance(value, str) and value in allowed else "—"
                        for value, allowed in zip(fields, (VERDICTS, REPLAY, REPAIR), strict=True)]
                rows.append("| " + " | ".join([f"`{name}`", *safe]) + " |")
            if len(contracts) > 50:
                rows += ["", "See the complete artifact for the remaining contracts."]
    return chr(10).join(rows)


def publish(event: dict, server_url: str) -> bool:
    repo = event["repository"]["full_name"]
    run = event["workflow_run"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not re.fullmatch(r"[a-f0-9]{40}", run["head_sha"]):
        raise ValueError("Invalid repository or commit in the workflow event")
    number = matched_pr(repo, run)
    if number is None:
        return False
    run_id = int(run["id"])
    endpoint = f"repos/{repo}/issues/{number}/comments"
    marker = f"<!-- levelproof-observation:{run_id} -->"
    if any(row["user"]["login"] == "github-actions[bot]" and row["body"].startswith(marker)
           for row in paged(endpoint + "?per_page=100")):
        return False
    artifacts = json.loads(gh(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"))["artifacts"]
    matches = [row for row in artifacts if row["name"] == ARTIFACT_NAME and not row["expired"]]
    if len(matches) != 1 or not 0 < matches[0]["size_in_bytes"] <= 10 * 1024 * 1024:
        return False
    artifact, = matches
    payload = gh(f"repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip")
    if artifact.get("digest") != f"sha256:{sha256(payload).hexdigest()}":
        raise ValueError("Observation artifact differs from its GitHub digest")
    summary = read_summary(payload, run["head_sha"])
    body = comment_body(summary, repo, run, server_url.rstrip("/"))
    if matched_pr(repo, run) != number:
        return False
    gh(endpoint, body={"body": body})
    return True


if __name__ == "__main__":
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    print("Observation comment published" if publish(event, os.environ["GITHUB_SERVER_URL"]) else "No current PR comment needed")
