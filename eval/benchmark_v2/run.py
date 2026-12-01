"""Run compiler or deterministic verifier measurements against a versioned partition."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from urllib.parse import urlsplit
from pathlib import Path
from statistics import median
from time import perf_counter

from openai import OpenAIError

from agent.intent_compiler import compile_intent_to_predicates
from agent.llm_client import configured_model
from core.patcher import normalize_lock_paths
from core.schema import Predicate
from core.verifier import verify_level
from eval.benchmark_v2.annotation import audit_holdout
from eval.benchmark_v2.pricing import Pricing
from eval.benchmark_v2.protocol import load_manifest, registered_software, task_level


def _semantic_key(predicate: Predicate) -> str:
    kind = "all_win_pass_zone" if predicate.type == "only_pass_zone" else predicate.type
    values = {"type": kind}
    if kind in {"exists_pass_zone", "all_win_pass_zone"}:
        values["zone"] = predicate.zone
    elif kind == "ordered_pass":
        values.update(sequence=predicate.sequence, quantifier=predicate.quantifier)
    elif kind == "joint_pass_zones":
        values.update(zones=sorted(set(predicate.zones)), quantifier=predicate.quantifier)
    elif kind == "require_distinct_routes":
        values.update(zones=sorted(predicate.referenced_zones()), isolation_mode=predicate.isolation_mode)
    elif kind == "route_budget_guard":
        values.update(quantifier=predicate.quantifier, min_steps=predicate.min_steps,
                      max_steps=predicate.max_steps, max_remaining_energy=predicate.max_remaining_energy)
    return json.dumps(values, sort_keys=True, ensure_ascii=False)


def _operational_constraints(predicates: list[Predicate], *, default_budget: int | None = None) -> dict:
    locks = [item for item in predicates if item.type == "locked_fields"]
    paths, malformed = normalize_lock_paths([path for item in locks for path in item.paths])
    positional = {
        (lock.type, lock.x, lock.y, lock.radius if lock.type == "no_compensate_adjacent" else None)
        for item in locks for lock in item.constraint_locks
    }
    return {
        "solvable": any(item.type == "solvable" for item in predicates),
        "locked_paths": sorted(paths),
        "invalid_lock_paths": bool(malformed),
        "positional_locks": [list(lock) for lock in sorted(positional)],
        "edit_budget": min((item.budget for item in predicates if item.type == "max_edit_cost"), default=default_budget),
    }


def evaluate(manifest, stage: str, *, expected_response_model: str | None = None,
             pricing: Pricing | None = None) -> list[dict]:
    rows = []
    for task in manifest.tasks:
        level = task_level(manifest, task)
        start = perf_counter()
        row = {"id": task.task_id, "tags": sorted(task.tags)}
        if stage == "compiler":
            locks, budget = [], 3
            if manifest.split == "dev":
                locks = [path for pred in task.predicates if pred.type == "locked_fields" for path in pred.paths]
                budget = next((p.budget for p in task.predicates if p.type == "max_edit_cost"), 3)
            expected = [p for p in task.predicates if p.type not in {"max_edit_cost", "locked_fields", "solvable"}]
            row["universal_constraint_count"] = sum(
                p.type in {"only_pass_zone", "all_win_pass_zone"} or
                (p.type in {"joint_pass_zones", "ordered_pass", "route_budget_guard"} and p.quantifier == "all_winning")
                for p in expected
            )
            if any(p.type == "ordered_pass" for p in expected):
                row["ordered_pass_path"] = {"stage_a": "intent_to_ordered_pass_predicate",
                                            "stage_c": "OrderedEditSelection when the repair menu is available"}
            row["expected_behavior"] = [json.loads(_semantic_key(p)) for p in expected]
            row["constraint_input_source"] = "development_reference" if manifest.split == "dev" else "formal_defaults"
            expected_constraints = _operational_constraints(task.predicates, default_budget=3)
            row["expected_constraints"] = expected_constraints
            models: list[str | None] = []
            measurements = []
            local = urlsplit(os.getenv("LLM_BASE_URL", "")).hostname in {"localhost", "127.0.0.1", "::1"}
            def track_usage(prompt, completion):
                measurements.append((prompt, completion))
            try:
                options = {"observe_usage": track_usage} if pricing else {}
                compiled = compile_intent_to_predicates(level, task.intent, locks, budget, observe_model=models.append, **options)
            except OpenAIError as error:
                row.update(confirmation_required=False, exact_match=False, constraints_exact_match=False,
                           full_contract_exact_match=False, model_error=type(error).__name__)
            except ValueError as error:
                row.update(confirmation_required=True, exact_match=False, constraints_exact_match=False,
                           full_contract_exact_match=False, diagnostic=str(error))
            else:
                actual = [p for p in compiled if p.type not in {"max_edit_cost", "locked_fields", "solvable"}]
                row["compiled_behavior"] = [json.loads(_semantic_key(p)) for p in actual]
                quantifier_errors = sum(
                    any(
                        (g.type in {"all_win_pass_zone", "only_pass_zone"} and p.type == "exists_pass_zone" and p.zone == g.zone)
                        or (g.type in {"joint_pass_zones", "ordered_pass", "route_budget_guard"} and
                            g.quantifier == "all_winning" and p.type == g.type and p.quantifier == "exists" and
                            (p.referenced_zones() == g.referenced_zones() if g.type != "joint_pass_zones" else set(p.zones) == set(g.zones)))
                        for p in actual
                    )
                    for g in expected
                )
                behavioral_match = Counter(map(_semantic_key, expected)) == Counter(map(_semantic_key, actual))
                actual_constraints = _operational_constraints(compiled)
                constraints_match = actual_constraints == expected_constraints and not actual_constraints['invalid_lock_paths']
                row.update(confirmation_required=False, exact_match=behavioral_match,
                           compiled_constraints=actual_constraints, constraints_exact_match=constraints_match,
                           full_contract_exact_match=behavioral_match and constraints_match,
                           weakened_quantifier_count=quantifier_errors)
            if pricing:
                totals = [sum(counts) if measurements and all(value is not None for value in counts) else None
                          for counts in (tuple(p for p, _ in measurements), tuple(c for _, c in measurements))]
                row.update(prompt_tokens=totals[0], completion_tokens=totals[1], **pricing.costs(*totals, local=local))
            row["response_models"] = models
            if expected_response_model is not None:
                row["model_identity_verified"] = bool(models) and set(models) == {expected_response_model}
            row["compile_ms"] = (perf_counter() - start) * 1000
        else:
            result = verify_level(level, task.predicates, max_nodes=task.max_nodes)
            row.update(verdict=result.overall_status, expected=task.expected_verdict,
                       verifier_ms=(perf_counter() - start) * 1000, expanded_nodes=result.search_budget["expanded_nodes"])
        rows.append(row)
    return rows


def summarize(rows: list[dict], stage: str) -> dict:
    if stage == "compiler":
        total = len(rows)
        universal = sum(row["universal_constraint_count"] for row in rows)
        behavior = sum(row["exact_match"] for row in rows)
        constraints = sum(row["constraints_exact_match"] for row in rows)
        full = sum(row["full_contract_exact_match"] for row in rows)
        return {"count": total, "exact_match": behavior,
                "exact_match_rate": behavior / total if total else None,
                "constraints_exact_match": constraints,
                "constraints_exact_match_rate": constraints / total if total else None,
                "full_contract_exact_match": full,
                "full_contract_exact_match_rate": full / total if total else None,
                "confirmation_required_rate": sum(r["confirmation_required"] for r in rows) / total if total else None,
                "weakened_quantifier_rate": sum(r.get("weakened_quantifier_count", 0) for r in rows) / universal if universal else None,
                "universal_constraint_count": universal,
                "confirmation_required": sum(r["confirmation_required"] for r in rows),
                "model_error_count": sum("model_error" in row for row in rows),
                "model_identity_failures": sum(row.get("model_identity_verified") is False for row in rows),
                "weakened_quantifier_count": sum(r.get("weakened_quantifier_count", 0) for r in rows),
                "compile_median_ms": median(r["compile_ms"] for r in rows)}
    rejects = [r for r in rows if r["expected"].startswith("FAIL")]
    benign = [r for r in rows if r["expected"] == "PASS"]
    budget_cases = [r for r in rows if r["expected"] == "UNKNOWN"]
    return {"count": len(rows),
            "true_positive_rate": sum(r["verdict"].startswith("FAIL") for r in rejects) / len(rejects) if rejects else None,
            "false_positive_rate": sum(r["verdict"].startswith("FAIL") for r in benign) / len(benign) if benign else None,
            "unknown_rate": sum(r["verdict"] == "UNKNOWN" for r in rows) / len(rows) if rows else None,
            "budget_false_passes": sum(r["verdict"] == "PASS" for r in budget_cases),
            "budget_unknown_as_expected": sum(r["verdict"] == "UNKNOWN" for r in budget_cases),
            "budget_cases": len(budget_cases),
            "exact_verdicts": sum(r["verdict"] == r["expected"] for r in rows),
            "violation_detected": sum(r["verdict"].startswith("FAIL") for r in rejects), "violation_total": len(rejects),
            "unresolved_violations": sum(r["verdict"] == "UNKNOWN" for r in rejects),
            "unresolved_benign": sum(r["verdict"] == "UNKNOWN" for r in benign),
            "false_passes": sum(r["verdict"] == "PASS" for r in rejects),
            "false_alarms": sum(r["verdict"].startswith("FAIL") for r in benign), "benign_total": len(benign),
            "unknown": sum(r["verdict"] == "UNKNOWN" for r in rows),
            "verifier_median_ms": median(r["verifier_ms"] for r in rows)}


def verifier_gate_passed(summary: dict) -> bool:
    fpr = summary["false_positive_rate"]
    return (
        summary["violation_total"] > 0
        and summary["violation_detected"] == summary["violation_total"]
        and summary["false_passes"] == summary["budget_false_passes"] == summary["unresolved_benign"] == 0
        and fpr is not None and fpr < 0.02
        and summary["budget_cases"] > 0
        and summary["budget_unknown_as_expected"] == summary["budget_cases"]
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("compiler", "verifier"))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--expected-software-sha256")
    parser.add_argument("--expected-response-model", help="Exact model ID returned by the compiler backend")
    parser.add_argument("--dev-manifest", type=Path)
    parser.add_argument("--custody", type=Path, help="Private directory holding the source submissions")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pricing-json", type=Path, help="Override the USD cloud reference table")
    args = parser.parse_args()
    manifest, checksum = load_manifest(args.manifest, args.expected_sha256)
    try:
        software = registered_software(manifest.split, args.expected_software_sha256)
    except ValueError as error:
        parser.error(str(error))
    audit = None
    if manifest.split == "holdout":
        if not args.dev_manifest or not args.custody:
            parser.error("holdout requires --dev-manifest and the original submissions in --custody")
        audit = audit_holdout(manifest, args.manifest, checksum, args.dev_manifest, args.custody)
    identity = None
    if args.stage == "compiler":
        identity = args.expected_response_model.strip() if args.expected_response_model is not None else configured_model()
        if not identity:
            parser.error("Expected response model must be nonempty")
    elif args.expected_response_model is not None:
        parser.error("--expected-response-model applies to the compiler only")
    try:
        pricing = Pricing.load(args.pricing_json) if identity is not None else None
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    rows = evaluate(manifest, args.stage, expected_response_model=identity, pricing=pricing)
    summary = summarize(rows, args.stage)
    if manifest.split == "holdout":
        registered_software(manifest.split, software["sha256"])
    result = {"split": manifest.split, "manifest_sha256": checksum, "stage": args.stage,
              "software": software,
              "summary": summary, "tasks": rows}
    if pricing:
        result["pricing"] = pricing.metadata()
        result["token_cost_summary"] = {field: {"known": sum(r[field] is not None for r in rows),
                "total": sum(r[field] for r in rows if r[field] is not None)}
            for field in ("token_cost", "local_ollama_api_cost_usd", "cloud_reference_cost_usd")}
    if identity is not None:
        result.update(requested_model=configured_model(), expected_response_model=identity)
    if audit:
        result["custody_audit"] = audit
    if manifest.split == "holdout" and args.stage == "verifier":
        result["verifier_gate_passed"] = verifier_gate_passed(summary)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if result.get("verifier_gate_passed") is False:
        raise SystemExit("Formal verifier gate failed; see the retained report")
    if manifest.split == "holdout" and args.stage == "compiler" and (
        summary["model_error_count"] or summary["model_identity_failures"]
    ):
        raise SystemExit("Formal compiler evaluation has incomplete model evidence; see the retained report")


if __name__ == "__main__":
    main()
