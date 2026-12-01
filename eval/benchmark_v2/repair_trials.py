"""Compare five repair groups with equal inputs and disclosed request budgets."""
from __future__ import annotations

import argparse
from hashlib import file_digest, sha256
from importlib.metadata import version
import json
from math import isfinite
import os
import platform
import sqlite3
import subprocess
from pathlib import Path
from statistics import mean, median, stdev
from time import perf_counter
from urllib.parse import urlsplit

from openai import OpenAIError

from agent.llm_client import configured_model
from agent.repair_loop import candidate_repairs, route_diagnostics, run_cegis_repair
from core.patch_ranker import impact_priority
from core.verifier import verify_level
from eval.benchmark_v2.repair_evidence import audit_patch
from eval.benchmark_v2.annotation import audit_holdout
from eval.benchmark_v2.checkpoint import TrialCheckpoint
from eval.benchmark_v2.pricing import Pricing
from eval.benchmark_v2.protocol import load_manifest, registered_software, task_level


GROUPS = ("single_shot", "best_of_n", "rule_search", "cegis", "hybrid")


def run_group(group: str, level, task, budget: int, *, godot: Path | None = None,
              compile_ms: float | None = None, input_price: float | None = None,
              output_price: float | None = None, expected_response_model: str | None = None,
              pricing: Pricing | None = None, capture_responses: bool = False) -> dict:
    start = perf_counter()
    request_cap = {"single_shot": 1, "rule_search": 0, "hybrid": 3}.get(group, budget)
    transport_error = None
    locks_present = any(p.type == "locked_fields" and (p.paths or p.constraint_locks) for p in task.predicates)
    candidates_checked = {}
    if group == "rule_search":
        hints = route_diagnostics(level, task.predicates, task.max_nodes)
        telemetry = {"telemetry": candidates_checked} if locks_present else {}
        candidates = candidate_repairs(level, task.predicates, hints, task.max_nodes, **telemetry)
        fallback = False
        accepted = candidates[0][3] if candidates else None
        requests = []
        rounds = []
        attempts = None  # This group enumerates structured operations rather than model responses.
        deterministic_ms = (perf_counter() - start) * 1000
    else:
        c = run_cegis_repair(level, task.predicates, task.intent, max_rounds=request_cap,
                             max_nodes=task.max_nodes, allow_fallback=group == "hybrid",
                             use_feedback=group in {"cegis", "hybrid"}, retain_failed_requests=True,
                             capture_responses=capture_responses)
        transport_error = c.transport_error
        accepted = c.rounds[-1].report if c.success and c.rounds else None
        requests = c.model_requests
        rounds = [round_ for round_ in c.rounds if round_.source == "model_proposal"]
        attempts = len(requests)
        fallback = bool(c.rounds and c.rounds[-1].source == "ranked_verified_candidate")
        deterministic_ms = sum(item.verify_ms for item in rounds) + c.candidate_search_ms
    lock_conflicts = sum(any(check.predicate.type == "locked_fields" and not check.passed
                             for check in item.report.predicate_results) for item in rounds)
    patch = accepted.patch_applied if accepted else None
    row = {
        "group": group, "deterministic_candidate_found": bool(patch and accepted.overall_passed),
        "used_fallback": fallback,
        "locked_task": locks_present,
        "lock_eligible_proposals": (len(rounds) if attempts is not None else
                                    candidates_checked.get("structural_candidates", 0)) if locks_present else 0,
        "lock_conflicts_on_locked_tasks": (lock_conflicts if attempts is not None else
                                         candidates_checked.get("lock_conflicts", 0)) if locks_present else 0,
        "request_cap": request_cap, "model_calls": len(requests),
        "model_responses": sum(item.transport_error is None for item in requests),
        "response_models": [item.response_model for item in requests if item.transport_error is None],
        "requested_response_schemas": [req.response_schema for req in requests],
        "valid_schema_proposal_count": len(rounds) if attempts is not None else None,
        "lock_conflict_attempt_count": lock_conflicts if attempts is not None else None,
        "finally_applied": False, "final_applied_lock_violation": None,
        "selected_patch": patch.model_dump(mode="json", exclude_none=True) if patch else None,
        "impact": accepted.blast_radius_summary if patch else None,
        "compile_ms": compile_ms, "godot_export_ms": None, "godot_replay_ms": None, "final_verifier_ms": None,
        "llm_inference_ms": sum(req.elapsed_ms for req in requests),
        "prompt_tokens": sum(req.prompt_tokens for req in requests) if all(req.prompt_tokens is not None for req in requests) else None,
        "completion_tokens": sum(req.completion_tokens for req in requests) if all(req.completion_tokens is not None for req in requests) else None,
        "token_cost": None, "proposal_verify_ms": sum(item.verify_ms for item in rounds) if attempts is not None else None,
        "deterministic_ms": deterministic_ms, "repair_ms": (perf_counter() - start) * 1000,
    }
    if capture_responses:
        row["model_raw_replies"] = [{"model": req.response_model, "schema": req.response_schema, "content": req.raw_content}
                                    for req in requests if req.raw_content is not None]
        if group != "rule_search":
            row["proposal_verdicts"] = [
                {"round": item.round_idx, "status": item.report.overall_status,
                 "operations": [op.model_dump(exclude_none=True) for op in item.proposal.operations],
                 "failed": [check.predicate.type for check in item.report.predicate_results if not check.passed]}
                for item in rounds
            ]
    if expected_response_model is not None and group != "rule_search":
        row["model_identity_verified"] = bool(row["response_models"]) and set(row["response_models"]) == {expected_response_model}
    if transport_error:
        row["run_error"] = transport_error
    elif row.get("model_identity_verified") is False:
        row["run_error"] = "MODEL_IDENTITY_UNVERIFIED"
    prompt, completion = row["prompt_tokens"], row["completion_tokens"]
    if input_price is not None and output_price is not None and prompt is not None and completion is not None:
        row["token_cost"] = (prompt * input_price + completion * output_price) / 1_000_000
    if pricing is not None:
        local = urlsplit(os.getenv("LLM_BASE_URL", "")).hostname in {"localhost", "127.0.0.1", "::1"}
        row.update(pricing.costs(prompt, completion, local=local or group == "rule_search"))
    if patch and godot and "run_error" not in row:
        try:
            row.update(audit_patch(level, patch, task.predicates, task.max_nodes, godot))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            row.update(audit_error=f"{type(error).__name__}: {error}", godot_verified=False)
    row["success"] = "run_error" not in row and row["deterministic_candidate_found"] and (
        godot is None or (row.get("godot_verified") is True and row.get("final_applied_lock_violation") is not True)
    )
    row["repair_and_audit_ms"] = (perf_counter() - start) * 1000
    row["end_to_end_ms"] = row["repair_and_audit_ms"] + compile_ms if compile_ms is not None else None
    return row


def annotate_impact_comparison(rows: list[dict]) -> None:
    """Compare known reachability effects only across viable plans for the same trial."""
    def score(row):
        impact = row.get("impact")
        if not row.get("success") or not impact or row.get("godot_verified") is False:
            return None
        priority = impact_priority(impact)
        return priority[1:] if priority[0] == 0 else None

    pools = {}
    for row in rows:
        if (value := score(row)) is not None:
            pools.setdefault((row["id"], row["trial"]), []).append((row, value))
    for pool in pools.values():
        if len(pool) >= 2 and len({json.dumps(row["selected_patch"]["operations"], sort_keys=True) for row, _ in pool}) >= 2:
            best = min(value for _, value in pool)
            for row, value in pool:
                row["blast_radius_win"] = value == best


def summarize_group(entries: list[dict]) -> dict:
    completed = [row for row in entries if "run_error" not in row]
    by_trial = {}
    for row in entries:
        successes = by_trial.setdefault(row["trial"], [])
        successes.append("run_error" not in row and row.get("success") is True
                         and row.get("godot_verified") is not False
                         and row.get("final_applied_lock_violation") is not True)
    trial_rates = [mean(attempts) for _, attempts in sorted(by_trial.items())]
    trial_success = [{"trial": trial, "attempted": len(attempts), "successful": sum(attempts)}
                     for trial, attempts in sorted(by_trial.items())]
    requests = sum(row.get("model_calls", 0) for row in entries)
    responses = sum(row.get("model_responses", row.get("model_calls", 0)) for row in entries)
    valid = sum(row.get("valid_schema_proposal_count") or 0 for row in entries)
    lock_proposals = sum(row.get("lock_eligible_proposals", 0) for row in entries)
    conflicts = sum(row.get("lock_conflicts_on_locked_tasks", 0) for row in entries)
    applied = [row for row in completed if row["finally_applied"]]
    locked = [row for row in applied if row["final_applied_lock_violation"] is not None]
    impact = [row["blast_radius_win"] for row in completed if "blast_radius_win" in row]
    timings = {}
    for field in ("compile_ms", "llm_inference_ms", "proposal_verify_ms", "final_verifier_ms",
                  "godot_export_ms", "godot_replay_ms", "repair_and_audit_ms", "end_to_end_ms"):
        measured = [row[field] for row in entries if row.get(field) is not None]
        timings[field] = {"measured": len(measured), "median": median(measured) if measured else None}
    costs = [row["token_cost"] for row in completed if row["token_cost"] is not None]
    return {"attempted": len(entries), "completed": len(completed), "errors": len(entries) - len(completed),
            "successful_repairs": sum(trial["successful"] for trial in trial_success),
            "per_trial": trial_success,
            "trial_rate_mean": mean(trial_rates) if trial_rates else None,
            "trial_rate_stdev": stdev(trial_rates) if len(trial_rates) > 1 else None,
            "model_calls": requests, "model_responses": responses, "model_request_errors": requests - responses,
            "model_identity_failures": sum(row.get("model_identity_verified") is False for row in entries),
            "valid_schema_proposal_rate": valid / responses if responses else None,
            "lock_conflict_attempt_rate": conflicts / lock_proposals if lock_proposals else None,
            "lock_eligible_proposals": lock_proposals, "lock_conflicts": conflicts,
            "locked_tasks_attempted": sum(row.get("locked_task", False) for row in entries),
            "applied_in_audit_fixture": len(applied), "applied_with_locks": len(locked),
            "final_applied_lock_violation_rate": mean(row["final_applied_lock_violation"] for row in locked) if locked else None,
            "godot_verified": sum(row.get("godot_verified") is True for row in completed),
            "godot_audit_failures": sum(row.get("godot_verified") is False for row in completed),
            "fallback_count": sum(row["used_fallback"] for row in completed),
            "blast_radius_win_rate": mean(impact) if impact else None,
            "impact_comparisons": len(impact), "timings": timings,
            "token_cost": {"measured": len(costs), "total": sum(costs) if costs else None},
            "cost_by_basis": {field: {"measured": len(values), "total": sum(values) if values else None}
                              for field in ("local_ollama_api_cost_usd", "cloud_reference_cost_usd")
                              for values in [[row[field] for row in entries if row.get(field) is not None]]}}


def read_compile_times(source: Path | bytes, checksum: str, task_ids: set[str],
                       custody_audit: dict | None = None, *,
                       expected_software: dict | None = None,
                       expected_response_model: str | None = None) -> dict[str, float]:
    report = json.loads(source.read_bytes() if isinstance(source, Path) else source)
    if report.get("stage") != "compiler" or report.get("manifest_sha256") != checksum:
        raise ValueError("Compiler report must come from the same registered corpus")
    if custody_audit is not None and report.get("custody_audit") != custody_audit:
        raise ValueError("Compiler report must have verified the same custody evidence")
    if expected_software is not None and report.get("software") != expected_software:
        raise ValueError("Compiler report must use the same preregistered evaluation software")
    if custody_audit is not None and any("model_error" in row for row in report["tasks"]):
        raise ValueError("Compiler report contains incomplete model evidence")
    if expected_response_model is not None and (
        report.get("expected_response_model") != expected_response_model
        or any(not row.get("response_models") or any(model != expected_response_model for model in row["response_models"])
               for row in report["tasks"])
    ):
        raise ValueError("Compiler report must record replies from the same expected response model")
    times = {row["id"]: row["compile_ms"] for row in report["tasks"]}
    if (len(times) != len(report["tasks"]) or times.keys() != task_ids
            or any(not isfinite(value) or value < 0 for value in times.values())):
        raise ValueError("Compiler report must cover every task exactly once with measured times")
    return times


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--expected-software-sha256")
    parser.add_argument("--expected-response-model", help="Exact model ID returned by the repair backend")
    parser.add_argument("--dev-manifest", type=Path)
    parser.add_argument("--custody", type=Path, help="Private directory holding the source submissions")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget", type=int, default=3, choices=(3, 4, 5))
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--groups", nargs="+", choices=GROUPS, default=GROUPS)
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--godot-bin", type=Path)
    parser.add_argument("--compile-report", type=Path)
    parser.add_argument("--checkpoint", type=Path, help="Private SQLite file for resuming the same evaluation configuration")
    parser.add_argument("--input-price-per-million", type=float)
    parser.add_argument("--output-price-per-million", type=float)
    parser.add_argument("--pricing-json", type=Path, help="Override cloud USD reference rates")
    parser.add_argument("--capture-responses", action="store_true", help="Retain model response bodies for local development diagnosis")
    args = parser.parse_args()
    if args.checkpoint and args.checkpoint.resolve() in {
        item.resolve() for item in (args.out, args.manifest, args.compile_report) if item
    }:
        parser.error("Checkpoint must use a separate path")
    if args.trials < 1:
        parser.error("at least one run is required")
    prices = (args.input_price_per_million, args.output_price_per_million)
    if any(value is not None for value in prices) and not all(value is not None and isfinite(value) and value >= 0 for value in prices):
        parser.error("Provide both finite nonnegative token prices, or neither")
    if args.pricing_json and any(value is not None for value in prices):
        parser.error("--pricing-json and individual rates are mutually exclusive")
    try:
        pricing = Pricing.load(args.pricing_json) if prices[0] is None else Pricing(*prices, source="explicit CLI")
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    if len(set(args.groups)) != len(args.groups):
        parser.error("Each group may only be run once per trial")
    if args.godot_bin and not args.godot_bin.is_file():
        parser.error("--godot-bin must point to the Godot executable")
    manifest, checksum = load_manifest(args.manifest, args.expected_sha256)
    try:
        software = registered_software(manifest.split, args.expected_software_sha256)
    except ValueError as error:
        parser.error(str(error))
    custody_audit = None
    if manifest.split == "holdout":
        if args.capture_responses:
            parser.error("Raw reply capture is limited to the development partition")
        if not args.dev_manifest or not args.custody:
            parser.error("holdout requires --dev-manifest and the original submissions in --custody")
        if args.trials < 3 or args.task or set(args.groups) != set(GROUPS):
            parser.error("holdout requires the dev partition, at least three runs, all cases and all five groups")
        if not args.godot_bin or not args.compile_report:
            parser.error("Formal holdout requires the Godot executable and the same-corpus compiler report")
        custody_audit = audit_holdout(manifest, args.manifest, checksum, args.dev_manifest, args.custody)
    model = configured_model() if set(args.groups) - {"rule_search"} else None
    identity = args.expected_response_model.strip() if args.expected_response_model is not None else model
    if model is not None and not identity:
        parser.error("Expected response model must be nonempty")
    if model is None and args.expected_response_model is not None:
        parser.error("--expected-response-model requires a model-backed group")

    times = {}
    compiler_bytes = args.compile_report.read_bytes() if args.compile_report else None
    if compiler_bytes is not None:
        times = read_compile_times(
            compiler_bytes, checksum, {task.task_id for task in manifest.tasks},
            custody_audit, expected_software=software if custody_audit else None,
            expected_response_model=identity if custody_audit else None,
        )
    checkpoint = None
    if args.checkpoint:
        godot_hash = None
        if args.godot_bin:
            with args.godot_bin.open("rb") as binary:
                godot_hash = file_digest(binary, "sha256").hexdigest()
        model_environment = [os.getenv(name) for name in (
            "LLM_BASE_URL", "LLM_MAX_TOKENS", "LLM_JSON_SCHEMA", "LLM_DISABLE_THINKING",
            "LLM_REASONING_EFFORT", "LLM_TIMEOUT",
        )]
        runtime = [platform.node(), platform.platform(), platform.python_version(),
                   version("openai"), version("pydantic"), version("httpx"), version("PyYAML")]
        configuration = {
            "manifest_sha256": checksum, "software_sha256": software["sha256"], "custody_audit": custody_audit,
            "model": model, "expected_response_model": identity, "godot_sha256": godot_hash,
            "runtime_sha256": sha256(json.dumps(runtime).encode()).hexdigest(),
            "model_options_sha256": sha256(json.dumps(model_environment).encode()).hexdigest() if model else None,
            "compiler_sha256": sha256(compiler_bytes).hexdigest() if compiler_bytes is not None else None,
            "trials": args.trials, "groups": list(args.groups), "tasks": sorted(set(args.task)),
            "budget": args.budget, "pricing": pricing.metadata(), "capture_responses": args.capture_responses,
        }
        try:
            checkpoint = TrialCheckpoint(args.checkpoint, configuration)
        except (ValueError, OSError, sqlite3.Error) as error:
            parser.error(str(error))
    rows, exclusions, reused = [], [], 0
    for task in manifest.tasks:
        if args.task and task.task_id not in args.task:
            continue
        level = task_level(manifest, task)
        baseline = verify_level(level, task.predicates, max_nodes=task.max_nodes)
        sample_verdict = task.expected_verdict if custody_audit else baseline.overall_status
        if sample_verdict in {"PASS", "UNKNOWN"}:
            exclusions.append({"id": task.task_id, "reason": sample_verdict,
                               "verifier": baseline.overall_status})
            continue
        baseline_missed = bool(custody_audit and baseline.overall_status in {"PASS", "UNKNOWN"})
        for trial in range(args.trials):
            shift = trial % len(args.groups)
            for group in args.groups[shift:] + args.groups[:shift]:
                def measure():
                    if baseline_missed:
                        return {"group": group, "run_error": "BASELINE_MISSED_VIOLATION", "baseline": baseline.overall_status}
                    attempt_started = perf_counter()
                    compile_ms = times.get(task.task_id)
                    try:
                        return run_group(group, level, task, args.budget, godot=args.godot_bin, compile_ms=compile_ms,
                                         expected_response_model=identity, pricing=pricing, capture_responses=args.capture_responses)
                    except OpenAIError as error:
                        elapsed = (perf_counter() - attempt_started) * 1000
                        return {"group": group, "run_error": type(error).__name__, "repair_and_audit_ms": elapsed,
                                "compile_ms": compile_ms,
                                "end_to_end_ms": elapsed + compile_ms if compile_ms is not None else None}

                key = (task.task_id, trial + 1, group)
                row, resumed = checkpoint.run_trial(key, measure) if checkpoint else (measure(), False)
                reused += resumed
                rows.append({"id": task.task_id, "tags": sorted(task.tags), "trial": trial + 1, **row})
                print(*key, row.get("success", row.get("run_error")), "(checkpoint)" if resumed else "", flush=True)

    annotate_impact_comparison(rows)
    summary = {group: summarize_group([row for row in rows if row["group"] == group]) for group in args.groups}
    godot_version = subprocess.run([str(args.godot_bin.resolve()), "--version"], capture_output=True, text=True,
                                   check=True, timeout=10).stdout.strip() if args.godot_bin else None
    if manifest.split == "holdout":
        registered_software(manifest.split, software["sha256"])
    result = {"split": manifest.split, "manifest_sha256": checksum, "model": model, "godot_version": godot_version,
              "software": software, "expected_response_model": identity,
              "request_cap_by_group": {"single_shot": 1, "best_of_n": args.budget, "rule_search": 0, "cegis": args.budget, "hybrid": 3},
              "compiler_time_source": "matching Stage A artifact" if args.compile_report else None,
              "pricing": pricing.metadata(),
              "token_cost_scope": "local API charge or cloud reference conversion, repair inference only",
              "schema_rate_denominator": "received model responses",
              "lock_conflict_scope": "Explicitly locked tasks. Model groups: schema-valid proposals; rule search: structurally valid candidates before lock filtering.",
              "by_tag": {tag: {group: summarize_group([row for row in rows
                                                       if row["group"] == group and tag in row["tags"]])
                               for group in args.groups}
                         for tag in sorted({tag for row in rows for tag in row["tags"]})},
              "success_scope": "Godot parity of an applied patch" if args.godot_bin else "abstract candidate verification",
              "success_denominator": "all planned task attempts, including execution errors",
              "applied_scope": "isolated Godot audit fixture",
              "summary": summary, "exclusions": exclusions, "rows": rows}

    if checkpoint:
        result["checkpoint"] = {"reused_attempts": reused, "new_attempts": len(rows) - reused}
    if custody_audit:
        result["custody_audit"] = custody_audit
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if manifest.split == "holdout" and any(row["errors"] or row["godot_audit_failures"]
                                            or row["final_applied_lock_violation_rate"]
                                            for row in summary.values()):
        raise SystemExit("Formal evaluation has failed or incomplete evidence; see the report")


if __name__ == "__main__":
    main()
