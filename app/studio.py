"""Local review workspace over archived LevelProof evidence."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import compare_digest
import sqlite3
from typing import Literal
from zipfile import ZipFile

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from core.contract_id import rule_id
from core.schema import Predicate, PredicateReport

router = APIRouter()
STATIC = Path(__file__).with_name("static")
REPLAY_PROJECTS = {
    "dispatch": ("examples/signal_dispatch", "res://levels/dispatch.tscn"),
    "amber": ("pilot/godot", "res://levels/amber.tscn"),
}
CASES = {
    "dispatch": ("Signal Dispatch", "交货场", "signal_dispatch/reproduction-evidence.zip",
                 "accepted_patch.json", "signal_dispatch/planned.png", "signal_dispatch/delivered.png"),
    "amber": ("Labyrinth Relay", "Amber Gallery", "review_amber.json",
              None, "amber_runtime/initial.png", "amber_runtime/final.png"),
}


def evidence_root() -> Path:
    configured = os.getenv("LEVELPROOF_STUDIO_ROOT")
    if not configured:
        raise HTTPException(404, "本地工作台尚未启用")
    root = Path(configured).resolve()
    if not root.is_dir():
        raise HTTPException(503, "工作台证据目录不可用")
    return root


def source_file(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404, "证据文件不存在")
    return path


def approved_case(root: Path, case_id: str, requested: str | None = None) -> dict:
    pair = CASES.get(case_id)
    if pair is None:
        raise HTTPException(404, "未知关卡")
    project, label, relative, member, _, _ = pair
    extra = ("signal_dispatch/studio_candidate_a.json", "signal_dispatch/studio_candidate_b.json")
    if case_id == "dispatch" and all((root / filename).is_file() for filename in extra):
        items = [(label, name, None) for label, name in zip(("A", "B"), extra)]
    else:
        items = [("A", relative, member)]

    options = []
    for choice, filename, member_name in items:
        file = source_file(root, filename)
        if member_name:
            with ZipFile(file) as archive:
                archived_name = member_name if member_name in archive.namelist() else f"reproduction/{member_name}"
                review = json.loads(archive.read(archived_name))
        else:
            review = json.loads(file.read_text(encoding="utf-8-sig"))
        outcome = review["candidate"]["repro_bundle"]
        patch = outcome["patch_applied"]
        candidate_id = sha256(json.dumps(patch, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        baseline = review["base"]["repro_bundle"]
        scene = baseline["level_id"]
        failed = {rule_id(scene, Predicate.model_validate(item["predicate"])) for item in baseline["predicate_results"]
                  if not item["passed"] and item["status"] != "UNKNOWN"}
        repaired = {rule_id(scene, Predicate.model_validate(item["predicate"])) for item in outcome["predicate_results"]
                    if item["passed"]}
        verified = (review["status"] == "READY_FOR_REVIEW" and review["base"]["status"] == "PARITY_MATCH"
                    and review["candidate"]["status"] == "PARITY_MATCH" and outcome["overall_passed"])
        options.append({"rule_ids": sorted(failed & repaired), "runtime_verified": verified, "candidate_id": candidate_id, "label": choice, "review": review,
                        "operations": patch["operations"], "impact": outcome["blast_radius_summary"]})
    selected = options[0] if requested is None else next((entry for entry in options if entry["candidate_id"] == requested), None)
    if selected is None:
        raise HTTPException(404, "未知补丁证据")
    return {
        "id": case_id, "project": project, "label": label, "candidate_id": selected["candidate_id"],
        "candidate_options": [{key: value for key, value in option.items() if key != "review"} for option in options],
        "review": selected["review"],
        "images": {"before": f"/api/studio/assets/{case_id}/before", "after": f"/api/studio/assets/{case_id}/after"},
        "image_scope": "正常关卡实机截图",
        "replay_project": REPLAY_PROJECTS[case_id][0],
        "replay_scene": REPLAY_PROJECTS[case_id][1],
        "runtime_profile": selected["review"]["base"]["identity"].get("runtime_profile_sha256"),
        "candidate_filename": f"{case_id}-candidate-{selected['label'].lower()}-repro.json",
    }


def diagnostic_controls(root: Path, case_id: str) -> dict:
    if case_id != "amber":
        return {}
    controls = {}
    scope_file = "godot_scope_control.json"
    if (root / scope_file).is_file():
        scope = json.loads(source_file(root, scope_file).read_bytes())["unsupported_preflight"]
        controls["preflight"] = scope
    parity_file = "godot_trigger_control.json"
    if (root / parity_file).is_file():
        control = json.loads(source_file(root, parity_file).read_bytes())["trigger_order_negative_control"]
        if control["status"] == "PARITY_MISMATCH" and control["repro_bundle"]["level_id"] == case_id:
            mismatches = [item for item in control["replays"] if item["mismatch"] is not None]
            first = min(mismatches, key=lambda item: item["mismatch"]["step"], default=None)
            if first:
                controls["parity"] = {"build_id": control["repro_bundle"]["build_id"], "kind": first["kind"],
                                      "status": control["status"], "trace_protocol": first["trace_protocol"],
                                      "mismatch": first["mismatch"]}
    return controls


def gate_evidence(root: Path) -> dict:
    return json.loads(source_file(root, "gate_readiness.json").read_text(encoding="utf-8-sig"))


def ledger_path() -> Path:
    path = os.getenv("LEVELPROOF_STUDIO_LEDGER")
    if not path:
        raise HTTPException(503, "工作台审批记录尚未配置")
    return Path(path).resolve()


class NamedReviewer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,79}$")
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    role: Literal["reviewer", "designer", "owner"] = "reviewer"


class ReviewerRoster(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewers: list[NamedReviewer]

    @model_validator(mode="after")
    def independent_credentials(self):
        if len({row.id for row in self.reviewers}) != len(self.reviewers):
            raise ValueError("Duplicate reviewer IDs")
        if len({row.token_sha256 for row in self.reviewers}) != len(self.reviewers):
            raise ValueError("Duplicate reviewer credentials")
        return self


def local_reviewers() -> list[NamedReviewer]:
    filename = os.getenv("LEVELPROOF_STUDIO_REVIEWERS")
    if not filename:
        return []
    try:
        return ReviewerRoster.model_validate_json(Path(filename).read_bytes()).reviewers
    except (OSError, ValidationError) as error:
        raise HTTPException(503, "审核人名单配置不可用") from error


def authenticate(authorization: str | None, allowed: set[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "需要工作台令牌")
    token = authorization.removeprefix("Bearer ").encode("utf-8")
    matches = []
    for role in ("designer", "owner"):
        known = os.getenv(f"LEVELPROOF_STUDIO_{role.upper()}_TOKEN")
        if known and compare_digest(token, known.encode("utf-8")):
            name = os.getenv(f"LEVELPROOF_STUDIO_{role.upper()}_NAME", role)
            matches.append((role, name))
    digest = sha256(token).hexdigest()
    for entry in local_reviewers():
        if compare_digest(digest, entry.token_sha256):
            matches.append((entry.role, entry.id))
    if len(matches) != 1 or matches[0][0] not in allowed:
        raise HTTPException(403, "该身份无法执行此操作")
    role, name = matches[0]
    return f"{role}/{name}"


def events(case_id: str | None = None, *, confirmations: bool = False,
           latest_patches: bool = False, case_category: str = "patch") -> list[dict]:
    if not os.getenv("LEVELPROOF_STUDIO_LEDGER"):
        return []
    path = ledger_path()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as database:
        database.row_factory = sqlite3.Row
        if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            return []
        if confirmations:
            rows = database.execute("""SELECT events.* FROM events INNER JOIN (
                SELECT MAX(id) AS latest FROM events WHERE category = 'confirmation' GROUP BY subject, actor
            ) AS current ON current.latest = events.id WHERE events.decision = 'CONFIRM' ORDER BY events.id""")
        elif latest_patches:
            rows = latest_patch_events(database, case_id)
        elif case_id is None:
            rows = database.execute("""SELECT * FROM events WHERE category IN ('confirmation', 'mode_request')
                                    ORDER BY id DESC LIMIT 200""")
        else:
            limit = 30 if case_category == "patch" else -1
            rows = database.execute("SELECT * FROM events WHERE category = ? AND scope = ? ORDER BY id DESC LIMIT ?",
                                    (case_category, case_id, limit))
        return [dict(row) for row in rows]


def latest_patch_events(database: sqlite3.Connection, case_id: str | None):
    return database.execute("""SELECT events.* FROM events INNER JOIN (
        SELECT MAX(id) AS latest FROM events WHERE category = 'patch' AND scope = ?
        GROUP BY subject, decision IN ('ADOPT', 'WITHDRAW_ADOPTION')
    ) AS current ON current.latest = events.id ORDER BY events.id""", (case_id,))


def patch_states(rows) -> dict[str, dict]:
    states = {}
    for event in rows:
        decision = event["decision"]
        action = "adoption" if decision in {"ADOPT", "WITHDRAW_ADOPTION"} else "review"
        states.setdefault(event["subject"], {})[action] = event
    return states


def adoption_summary(case: dict) -> list[dict]:
    states = patch_states(events(case["id"], latest_patches=True))
    counters = {}
    for candidate in case["candidate_options"]:
        state = states.get(candidate["candidate_id"], {})
        review, adoption = state.get("review"), state.get("adoption")
        if adoption and adoption["decision"] == "ADOPT":
            status = "ADOPTED"
        elif adoption and (not review or adoption["id"] > review["id"]):
            status = "WITHDRAWN"
        else:
            status = {"ACCEPT": "APPROVED", "REJECT": "REJECTED"}.get(review["decision"] if review else "", "PENDING")
        candidate["lifecycle"] = status
        candidate["can_adopt"] = bool(candidate["runtime_verified"] and review
                                      and review["decision"] == "ACCEPT" and status != "ADOPTED")
        for rule in candidate["rule_ids"]:
            counts = counters.setdefault(rule, {"rule_id": rule, "candidates": 0, "decided": 0,
                                               "adopted": 0, "withdrawn": 0})
            counts["candidates"] += 1
            withdrawn = adoption is not None and adoption["decision"] == "WITHDRAW_ADOPTION"
            counts["decided"] += status in {"ADOPTED", "REJECTED"} or withdrawn
            counts["adopted"] += status == "ADOPTED"
            counts["withdrawn"] += withdrawn
    return sorted(counters.values(), key=lambda row: row["rule_id"])


def active_confirmations(gate: dict) -> dict[str, list[dict]]:
    rule_ids = {rule["rule_id"] for rule in gate["rules"]}
    actors = {f"reviewer/{entry.id}" for entry in local_reviewers() if entry.role == "reviewer"}
    by_rule = {rule: [] for rule in rule_ids}
    for row in events(confirmations=True):
        if row["subject"] in rule_ids and row["actor"] in actors:
            by_rule[row["subject"]].append(row)
    return by_rule


def append_event(category: str, scope: str, subject: str, actor: str, decision: str, reason: str,
                 *, regression: dict | None = None) -> dict:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    created = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(path)) as database, database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN IMMEDIATE")
        database.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, category TEXT NOT NULL, scope TEXT NOT NULL, subject TEXT NOT NULL,
            actor TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        if category == "confirmation":
            latest = database.execute("""SELECT decision FROM events
                WHERE category = ? AND subject = ? AND actor = ? ORDER BY id DESC LIMIT 1""",
                                      (category, subject, actor)).fetchone()
            confirmed = latest is not None and latest[0] == "CONFIRM"
            if (decision == "CONFIRM") == confirmed:
                raise HTTPException(409, "已确认此规则" if confirmed else "没有可以撤销的确认")
        if category == "appeal":
            latest = database.execute("""SELECT decision, actor FROM events
                WHERE category = ? AND scope = ? AND subject = ? ORDER BY id DESC LIMIT 1""",
                                      (category, scope, subject)).fetchone()
            if decision == "APPEAL" and latest:
                raise HTTPException(409, "此构建和规则已有申诉记录")
            if decision != "APPEAL" and (not latest or latest["decision"] != "APPEAL"):
                raise HTTPException(409, "没有待复核的申诉")
            if decision != "APPEAL" and latest["actor"] == actor:
                raise HTTPException(409, "申诉须由另一身份复核")
        if category == "patch":
            states = patch_states(latest_patch_events(database, scope))
            state = states.get(subject, {})
            review, adoption = state.get("review"), state.get("adoption")
            active = adoption is not None and adoption["decision"] == "ADOPT"
            if decision == "ADOPT":
                if any(item.get("adoption") and item["adoption"]["decision"] == "ADOPT" for item in states.values()):
                    raise HTTPException(409, "此关卡已有采纳记录，请先撤销")
                if not review or review["decision"] != "ACCEPT":
                    raise HTTPException(409, "补丁须先通过人工审阅")
            elif decision == "WITHDRAW_ADOPTION" and not active:
                raise HTTPException(409, "没有可以撤销的采纳")
            elif decision == "REJECT" and active:
                raise HTTPException(409, "请先撤销采纳，再驳回补丁")
        cursor = database.execute("""INSERT INTO events (category, scope, subject, actor, decision, reason, created_at)
                                  VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                  (category, scope, subject, actor, decision, reason, created))
        event_id = cursor.lastrowid
        if regression is not None:
            history = database.execute("""SELECT * FROM events
                WHERE category = ? AND scope = ? AND subject = ? ORDER BY id""",
                                       (category, scope, subject))
            regression["events"] = [dict(row) for row in history]
            database.execute("""CREATE TABLE IF NOT EXISTS regression_candidates (
                event_id INTEGER PRIMARY KEY REFERENCES events(id), snapshot TEXT NOT NULL
            )""")
            database.execute("INSERT INTO regression_candidates (event_id, snapshot) VALUES (?, ?)",
                             (event_id, json.dumps(regression, ensure_ascii=False)))
    return {"id": event_id, "category": category, "scope": scope, "subject": subject, "actor": actor,
            "decision": decision, "reason": reason, "created_at": created}


class PatchDecision(BaseModel):
    candidate_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["ACCEPT", "REJECT", "ADOPT", "WITHDRAW_ADOPTION"]
    reason: str = Field(min_length=1, max_length=500)


class GateDecision(BaseModel):
    action: Literal["CONFIRM", "REVOKE_CONFIRMATION", "DISABLED", "OBSERVE", "BLOCKING"]
    rule_id: str
    reason: str = Field(min_length=1, max_length=500)


class AppealDecision(BaseModel):
    candidate_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_id: str = Field(min_length=1, max_length=200)
    action: Literal["APPEAL", "REGISTER_NEGATIVE", "DISMISS_APPEAL"]
    reason: str = Field(min_length=1, max_length=500)


def appeal_targets(case: dict) -> dict:
    base = case["review"]["base"]
    bundle = base["repro_bundle"]
    if base["status"] != "PARITY_MATCH":
        return {}
    targets = {}
    for raw in bundle["predicate_results"]:
        result = PredicateReport.model_validate(raw)
        if result.passed or result.status.value == "UNKNOWN":
            continue
        actions = result.escape_actions if result.escape_coords else result.witness_actions
        if result.terminal_failure_event:
            actions = [*actions, result.terminal_failure_event.attempted_action]
        if not any(
            item["predicate"] == result.predicate.type and item["kind"] == result.evidence_kind
            and item["status"] == "PARITY_MATCH" and item["mismatch"] is None
            and [step["action"] for step in item["runtime_trace"][1:]] == actions
            and (result.predicate.type != "ordered_pass" or item.get("trace_protocol") == "state+triggers-v1")
            for item in base["replays"]
        ):
            continue
        identity = rule_id(bundle["level_id"], result.predicate)
        subject = sha256(json.dumps([bundle["build_id"], bundle["patched_level_sha256"], identity],
                                    separators=(",", ":")).encode("utf-8")).hexdigest()
        targets[identity] = {"subject": subject, "predicate": raw["predicate"]}
    return targets


def require_reason(reason: str) -> str:
    if not reason.strip():
        raise HTTPException(422, "请填写理由")
    return reason.strip()


@router.get("/studio", include_in_schema=False)
def studio_page():
    evidence_root()
    return FileResponse(STATIC / "studio.html")


@router.get("/api/studio")
def studio_data():
    root = evidence_root()
    gate = gate_evidence(root)
    approvals = active_confirmations(gate)
    for rule in gate["rules"]:
        rule["local_confirmation_count"] = len(approvals[rule["rule_id"]])
    return {"cases": [{"id": case, "project": item[0], "label": item[1]} for case, item in CASES.items()],
            "local_reviews_enabled": bool(os.getenv("LEVELPROOF_STUDIO_LEDGER")),
            "gate": gate, "gate_events": events()}


@router.get("/api/studio/cases/{case_id}")
def studio_case(case_id: str, candidate_id: str | None = None):
    root = evidence_root()
    result = approved_case(root, case_id, candidate_id)
    result["diagnostic_controls"] = diagnostic_controls(root, case_id)
    result["reviews"] = events(case_id)
    result["adoption_by_rule"] = adoption_summary(result)
    appeals = events(case_id, case_category="appeal")
    result["appeals"] = [
        {"rule_id": identity, "predicate": target["predicate"],
         "history": [row for row in appeals if row["subject"] == target["subject"]]}
        for identity, target in appeal_targets(result).items()
    ]
    return result


@router.get("/api/studio/assets/{case_id}/{frame}")
def studio_frame(case_id: str, frame: Literal["before", "after"]):
    root = evidence_root()
    if case_id not in CASES:
        raise HTTPException(404, "未知关卡")
    path = source_file(root, CASES[case_id][4 if frame == "before" else 5])
    return FileResponse(path, media_type="image/png")


@router.get("/api/studio/bundles/{case_id}/{version}")
def studio_bundle(case_id: str, version: Literal["base", "candidate"], candidate_id: str | None = None):
    root = evidence_root()
    result = approved_case(root, case_id, candidate_id)
    archive = result["review"]
    base = archive["base"]["identity"]
    target = archive[version]["identity"]
    rules = json.loads(source_file(root, "studio/replay_rules.json").read_text(encoding="utf-8"))[case_id]
    snapshot = {
        "scene": REPLAY_PROJECTS[case_id][1],
        "base_scene_sha256": base["scene_sha256"],
        "base_rules_sha256": base["rules_sha256"],
        "base_rules": rules,
        "scene_sha256": target["scene_sha256"],
        "rules_sha256": target["rules_sha256"],
    }
    payload = json.dumps({**archive[version]["repro_bundle"], "godot_replay": snapshot}, ensure_ascii=False, indent=2)
    filename = f"{case_id}-base-repro.json" if version == "base" else result["candidate_filename"]
    return Response(payload, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/api/studio/cases/{case_id}/decisions", status_code=201)
def studio_decision(case_id: str, item: PatchDecision, authorization: str | None = Header(default=None)):
    root = evidence_root()
    adopting = item.action in {"ADOPT", "WITHDRAW_ADOPTION"}
    actor = authenticate(authorization, {"owner"} if adopting else {"designer", "owner", "reviewer"})
    case = approved_case(root, case_id)
    candidate = next((option for option in case["candidate_options"]
                      if option["candidate_id"] == item.candidate_id), None)
    if item.action != "WITHDRAW_ADOPTION" and candidate is None:
        raise HTTPException(409, "补丁证据已更新，请重新加载")
    if item.action == "ADOPT" and not candidate["runtime_verified"]:
        raise HTTPException(409, "缺少一致的 Godot 构建复核")
    return append_event("patch", case_id, item.candidate_id, actor, item.action, require_reason(item.reason))


@router.post("/api/studio/cases/{case_id}/appeals", status_code=201)
def studio_appeal(case_id: str, item: AppealDecision, authorization: str | None = Header(default=None)):
    root = evidence_root()
    actor = authenticate(authorization, {"designer", "reviewer"} if item.action == "APPEAL" else {"owner"})
    case = approved_case(root, case_id, item.candidate_id)
    target = appeal_targets(case).get(item.rule_id)
    if target is None:
        raise HTTPException(409, "此规则缺少匹配的失败回放")
    regression = None
    if item.action == "REGISTER_NEGATIVE":
        regression = {
            "scope": "local false-positive regression candidate",
            "rule_id": item.rule_id, "proposed_expected_verdict": "PASS",
            "case_id": case_id, "project": case["replay_project"], "scene": case["replay_scene"],
            "observed": case["review"]["base"],
        }
    event = append_event("appeal", case_id, target["subject"], actor, item.action,
                         require_reason(item.reason), regression=regression)
    return {"event": event, "regression_candidate": regression}


@router.get("/api/studio/regression-candidates/{event_id}")
def studio_regression_candidate(event_id: int, authorization: str | None = Header(default=None)):
    authenticate(authorization, {"owner"})
    path = ledger_path()
    if path.is_file():
        with closing(sqlite3.connect(path)) as database:
            if database.execute("SELECT 1 FROM sqlite_master WHERE name = 'regression_candidates'").fetchone():
                snapshot = database.execute("SELECT snapshot FROM regression_candidates WHERE event_id = ?",
                                            (event_id,)).fetchone()
                if snapshot:
                    return json.loads(snapshot[0])
    raise HTTPException(404, "回归候选不存在")


@router.post("/api/studio/gate-events", status_code=201)
def studio_gate_decision(item: GateDecision, authorization: str | None = Header(default=None)):
    root = evidence_root()
    confirmation = item.action in {"CONFIRM", "REVOKE_CONFIRMATION"}
    actor = authenticate(authorization, {"designer", "owner", "reviewer"} if confirmation else {"owner"})
    rule = next((row for row in gate_evidence(root)["rules"] if row["rule_id"] == item.rule_id), None)
    if rule is None:
        raise HTTPException(404, "未知规则")
    if item.action == "BLOCKING" and not rule["eligible_for_owner_review"]:
        raise HTTPException(409, "当前证据未达到阻断准入门槛")
    category = "confirmation" if confirmation else "mode_request"
    return append_event(category, rule["scene"], item.rule_id, actor, item.action, require_reason(item.reason))



@router.get("/api/studio/confirmations/export")
def studio_confirmation_export(authorization: str | None = Header(default=None)):
    root = evidence_root()
    authenticate(authorization, {"owner"})
    gate = gate_evidence(root)
    approvals = active_confirmations(gate)
    return {"confirmations": [
        {"rule_id": rule, "reviewer": row["actor"].removeprefix("reviewer/"),
         "evidence": f"studio-event/{row['id']}/{row['created_at']}"}
        for rule, rows in sorted(approvals.items()) for row in rows
    ]}
