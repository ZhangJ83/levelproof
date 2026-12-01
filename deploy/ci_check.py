"""Observe affected Godot contracts and retain deterministic findings and review evidence."""
from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import NamedTemporaryFile
from typing import Literal
from zipfile import BadZipFile

from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

from adapters.godot.extractor import ScopeInsufficient, extract_scene
from adapters.godot.replay import check_scene
from adapters.godot.review import review_patch
from agent.repair_loop import run_cegis_repair
from core.schema import Predicate
from deploy.ci_gate import Promotion, check_pins, evaluate_gate, load_promotions
from deploy.gate_readiness import rule_id

SHARED_ENGINE = ("core/**", "adapters/godot/**", "addons/levelproof_runner/**")
LEVEL_ASSETS = ("levels/**", "maps/**", "configs/level_*.json", "scenes/**/*.tscn", "scenes/*.tscn",
                "pilot/godot/levels/**")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    scene: str = Field(pattern=r"^res://[^\\]+\.tscn$")
    watch: list[str] = Field(min_length=1)
    predicates: list[Predicate] = Field(min_length=1)
    mode: Literal["DISABLED", "OBSERVE"] = "OBSERVE"
    intent: str | None = None

    @model_validator(mode="after")
    def check_inputs(self):
        if any(predicate.schema_version != "2.0" for predicate in self.predicates):
            raise ValueError("Use explicit v2 predicates in CI contracts")
        self.watch = [normalized_repo_path(path) for path in self.watch]
        return self


def normalized_repo_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    parsed = PurePosixPath(normalized)
    if not parsed.parts or parsed.is_absolute() or ":" in normalized or ".." in parsed.parts or "\0" in normalized:
        raise ValueError("Change and watch paths must be relative to the repository")
    return parsed.as_posix()


def matches(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def git_changes(repo: Path, base: str, head: str) -> tuple[str, list[str]]:
    def resolve(revision: str) -> str:
        return subprocess.run(["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
                              cwd=repo, check=True, capture_output=True, text=True, timeout=15).stdout.strip()

    base_commit, head_commit = resolve(base), resolve(head)
    if resolve("HEAD") != head_commit:
        raise ValueError("The workspace is not checked out at the supplied head commit")
    dirty = subprocess.run(["git", "status", "--porcelain=v1", "-z"], cwd=repo, check=True,
                           capture_output=True, timeout=15).stdout
    if dirty:
        raise ValueError("The workspace has uncommitted changes; provide an explicit change list for local observation")
    ancestor = subprocess.run(["git", "merge-base", base_commit, head_commit], cwd=repo, check=True,
                              capture_output=True, text=True, timeout=15).stdout.strip()
    changed = subprocess.run(["git", "diff", "--no-renames", "--name-only", "-z", ancestor, head_commit, "--"],
                             cwd=repo, check=True, capture_output=True, timeout=30).stdout
    return head_commit, [path.decode("utf-8") for path in changed.split(b"\0") if path]


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class ContractLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        mapping = {}
        for key, value in pairs:
            if not isinstance(key, str) or key in mapping:
                raise ValueError("Contract keys must be strings and unique")
            mapping[key] = value
        return mapping


def load_contracts(repo: Path, directory: Path) -> list[tuple[Contract, str]]:
    if not directory.resolve().is_relative_to(repo.resolve()):
        raise ValueError("Contract directory must be inside the repository")
    paths = sorted({*directory.glob("*.yaml"), *directory.glob("*.yml")})
    if not paths:
        raise ValueError("No CI contracts were found")
    registered = []
    seen = set()
    for path in paths:
        contract_file = path.resolve()
        relative = contract_file.relative_to(repo.resolve()).as_posix()
        contract = Contract.model_validate(yaml.load(contract_file.read_text(encoding="utf-8-sig"), Loader=ContractLoader))
        if contract.id in seen:
            raise ValueError(f"Repeated contract ID {contract.id}")
        seen.add(contract.id)
        registered.append((contract, relative))
    return registered


def _repair(contract: Contract, project: Path, godot: Path, affected: dict, approved_script_sha256: str | None) -> dict:
    if not os.getenv("LLM_API_KEY"):
        return {"status": "LLM_SERVICE_UNAVAILABLE", "reason": "NO_CREDENTIAL_CONFIGURED"}
    if not contract.intent:
        return {"status": "REPAIR_INTENT_REQUIRED"}
    try:
        level, current = extract_scene(project, contract.scene, approved_script_sha256=approved_script_sha256)
        identity = affected["identity"]
        if any(current[name] != identity[name] for name in ("scene_sha256", "rules_sha256")):
            return {"status": "SCENE_CHANGED_AFTER_CHECK"}
        result = run_cegis_repair(level, contract.predicates, contract.intent)
        if not result.success or not result.rounds:
            return {"status": "NO_VERIFIED_REPAIR"}
        last = result.rounds[-1]
        review = review_patch(project, contract.scene, godot, contract.predicates, last.proposal,
                              identity["scene_sha256"], identity["rules_sha256"],
                              approved_script_sha256=approved_script_sha256)
    except OpenAIError as error:
        return {"status": "LLM_SERVICE_UNAVAILABLE", "reason": type(error).__name__}
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        return {"status": "REPAIR_REVIEW_UNAVAILABLE", "reason": type(error).__name__}
    return {"status": "READY_FOR_REVIEW", "impact": last.report.blast_radius_summary, "review": review}


def _check(contract: Contract, project: Path, godot: Path, allow_repair: bool,
           approved_script_sha256: str | None = None, capture_dir: Path | None = None) -> dict:
    try:
        runtime = {"approved_script_sha256": approved_script_sha256} if approved_script_sha256 is not None else {}
        if capture_dir is not None:
            runtime["capture_dir"] = capture_dir
        evidence = check_scene(project, contract.scene, godot, contract.predicates, **runtime)
    except ScopeInsufficient as error:
        return {**error.as_report(), "repair": {"status": "NOT_RUN"}}
    except FileNotFoundError as error:
        return {"status": "SCOPE_INSUFFICIENT", "diagnostic": str(error), "unsupported_nodes": [],
                "repair": {"status": "NOT_RUN"}}
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        return {"status": "OBSERVATION_ERROR", "diagnostic": str(error), "repair": {"status": "NOT_RUN"}}

    if evidence["repro_bundle"]["level_id"] != contract.id:
        return {"status": "SCOPE_INSUFFICIENT", "diagnostic": "Contract ID does not match the Godot level ID",
                "repair": {"status": "NOT_RUN"}}
    report = evidence["repro_bundle"]["overall_status"]
    repair = {"status": "DISABLED"}
    if allow_repair:
        if evidence["status"] == "PARITY_MATCH" and report.startswith("FAIL"):
            repair = {"status": "PENDING"}
        else:
            repair = {"status": "NOT_NEEDED" if report == "PASS" else "EVIDENCE_INSUFFICIENT"}
    evidence["repair"] = repair
    return evidence


def run(repo: Path, directory: Path, project: Path, godot: Path, changed: list[str], destination: Path,
        *, all_contracts: bool = False, allow_repair: bool = False, commit: str | None = None,
        approved_script_sha256: str | None = None, promotions: dict[str, Promotion] | None = None,
        capture: bool = False) -> dict:
    paths = sorted({normalized_repo_path(path) for path in changed})
    contracts = load_contracts(repo, directory)
    promotions = promotions or {}
    if promotions:
        check_pins(repo, contracts, promotions)
    rule_gates = []
    project_root = project.resolve().relative_to(repo.resolve())
    project_files = {(project_root / filename).as_posix() for filename in ("project.godot", "game.gd", "export_presets.cfg")}
    results = []
    pending_repairs = []
    watched = set()
    for contract, relative in contracts:
        scene_path = (project / contract.scene.removeprefix("res://")).resolve().relative_to(repo.resolve()).as_posix()
        relevant = [p for p in paths if p in (relative, scene_path) or p in project_files or matches(p, contract.watch) or matches(p, SHARED_ENGINE)]
        watched.update(relevant)
        if not all_contracts and not relevant:
            continue
        if contract.mode == "DISABLED":
            results.append({"contract_id": contract.id, "changed_files": relevant, "status": "DISABLED"})
            continue
        capture_path = f"captures/{contract.id}"
        evidence = _check(contract, project, godot, allow_repair, approved_script_sha256,
                          destination / capture_path if capture else None)
        capture_info = evidence.get("capture")
        if capture_info and capture_info["status"] == "CAPTURE_MATCH":
            for frame in capture_info["files"]:
                frame["path"] = capture_path + "/" + frame["name"]
        for predicate in contract.predicates:
            promotion = promotions.get(rule_id(contract.id, predicate))
            if promotion:
                rule_gates.append(evaluate_gate(contract.id, predicate, evidence, promotion))
        evidence["contract"] = {"id": contract.id, "scene": contract.scene,
                                "predicates": [item.model_dump(mode="json") for item in contract.predicates]}
        evidence_path = f"observations/{contract.id}.json"
        write_json(destination / evidence_path, evidence)
        row = {"contract_id": contract.id, "changed_files": relevant, "status": evidence["status"],
               "verifier": evidence.get("repro_bundle", {}).get("overall_status"),
               "repair": evidence["repair"]["status"], "evidence": evidence_path}
        if capture:
            row["capture"] = capture_info["status"] if capture_info else "NOT_RUN"
        results.append(row)
        if row["repair"] == "PENDING":
            pending_repairs.append((contract, evidence, row))

    report = {"mode": "ENFORCE" if promotions else "OBSERVE", "commit": commit,
              "changed_files": paths, "contracts": results, "rule_gates": rule_gates,
              "unmapped_level_assets": [p for p in paths if matches(p, LEVEL_ASSETS) and p not in watched]}
    if pending_repairs:
        # Preserve all deterministic verdicts and their runtime traces before calling the model.
        write_report(destination, report)
    for contract, evidence, row in pending_repairs:
        evidence["repair"] = _repair(contract, project, godot, evidence, approved_script_sha256)
        row["repair"] = evidence["repair"]["status"]
        write_json(destination / row["evidence"], evidence)
        write_report(destination, report)
    return report


def write_report(destination: Path, result: dict) -> None:
    write_json(destination / "summary.json", result)
    lines = [f"## LevelProof · {result['mode']}", ""]
    if result.get("input_error"):
        lines.append("输入未通过检查。详情见 summary.json。")
    elif not result["contracts"]:
        lines.append("没有命中已登记的关卡契约。")
    else:
        keys = ["contract_id", "verifier", "status", "repair"]
        labels = ["契约", "确定性检查", "Godot 回放", "修复建议"]
        if any("capture" in row for row in result["contracts"]):
            keys.append("capture")
            labels.append("截图")
        lines.extend(["| " + " | ".join(labels) + " |", "| " + " | ".join(["---"] * len(labels)) + " |"])
        for row in result["contracts"]:
            lines.append("| " + " | ".join(str(row.get(key) or "—") for key in keys) + " |")
    if result.get("rule_gates"):
        lines += ["", "| 已准入规则 | 判定 |", "| --- | --- |"]
        for gate in result["rule_gates"]:
            lines.append(f"| {gate['rule_id']} | {gate['decision']} |")
    if result.get("unmapped_level_assets"):
        lines += ["", f"有 {len(result['unmapped_level_assets'])} 个关卡文件未映射到契约，详见 summary.json。"]
    (destination / "comment.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--contract-dir", type=Path, default=Path(".levelproof/contracts"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--godot-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--changed-file", action="append", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--allow-repair", action="store_true")
    parser.add_argument("--capture", action="store_true", help="Archive two frames from a verified rendered replay")
    parser.add_argument("--gate-policy", type=Path, help="Protected rule promotion policy outside the checkout")
    parser.add_argument("--gate-policy-sha256", help="SHA-256 pin obtained from protected CI configuration")
    parser.add_argument("--approved-script-sha256")


def observe(args: argparse.Namespace) -> int:
    if args.out.exists():
        raise ValueError("Use a new report directory for each CI observation")
    args.out.mkdir(parents=True)
    gated = bool(args.gate_policy or args.gate_policy_sha256)
    try:
        if gated and not (args.gate_policy and args.gate_policy_sha256):
            raise ValueError("The gate policy and its protected SHA-256 are both required")
        if gated and not (args.base and args.head):
            raise ValueError("Rule enforcement requires a clean, verified Git head and base")
        modes = int(bool(args.base or args.head)) + int(bool(args.changed_file)) + int(args.all)
        if modes != 1 or bool(args.base) != bool(args.head):
            raise ValueError("Provide --base and --head, --changed-file, or --all")
        commit, changed = git_changes(args.repo, args.base, args.head) if args.base else (None, args.changed_file)
        promotions = load_promotions(args.repo, args.gate_policy, args.gate_policy_sha256) if gated else None
        result = run(args.repo, args.repo / args.contract_dir, args.repo / args.project, args.godot_bin, changed, args.out,
                     all_contracts=args.all, allow_repair=args.allow_repair, commit=commit,
                     approved_script_sha256=args.approved_script_sha256, promotions=promotions, capture=args.capture)
    except (ValueError, OSError, yaml.YAMLError, subprocess.SubprocessError, BadZipFile, KeyError) as error:
        result = {"mode": "ENFORCE" if gated else "OBSERVE", "input_error": str(error), "contracts": []}
    write_report(args.out, result)
    decisions = {row["decision"] for row in result.get("rule_gates", [])}
    if gated and (result.get("input_error") or "UNVERIFIED" in decisions):
        return 3
    return 2 if "BLOCKED" in decisions else 0

