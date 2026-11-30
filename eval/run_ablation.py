"""Four-group ablation study runner for the 8 LevelProof benchmark tasks."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openai import OpenAIError
from pydantic import ValidationError
from agent.intent_compiler import BEHAVIORAL_PREDICATES
from agent.llm_client import build_llm_client, extract_json, model_options
from agent.repair_loop import run_cegis_repair
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from core.verifier import verify_level
from scenarios import load_scenario

TASKS_PATH = Path(__file__).with_name("tasks.json")


def build_task_case(raw: dict) -> tuple[Level, list[Predicate], PatchProposal]:
    base = load_scenario(raw["map_name"])
    if raw["mutations"]:
        level, _ = apply_patch(base, PatchProposal(rationale="task mutation", operations=raw["mutations"]))
    else:
        level = base
    predicates = [Predicate(type="solvable")]
    for bp in raw["behavioral_predicates"]:
        predicates.append(Predicate.model_validate(bp))
    if raw["locked_fields"]:
        predicates.append(Predicate(type="locked_fields", paths=raw["locked_fields"]))
    predicates.append(Predicate(type="max_edit_cost", budget=raw["edit_budget"]))
    ref_patch = PatchProposal.model_validate(raw["reference_patch"])
    return level, predicates, ref_patch


def evaluate_patch(level: Level, patch: PatchProposal, full_predicates: list[Predicate]) -> dict:
    locked = [p for pred in full_predicates if pred.type == "locked_fields" for p in pred.paths]
    lock_viols = check_lock_violations(patch, locked, base_level=level)
    struct_errs = validate_patch_placement(level, patch)
    patched, diffs = apply_patch(level, patch) if not struct_errs else (level, [])
    t0 = time.perf_counter()
    report = verify_level(
        patched,
        full_predicates,
        patch=patch,
        lock_violations=lock_viols,
        structural_errors=struct_errs,
        base_level=level,
    )
    verify_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    checks = {r.predicate.type: r.passed for r in report.predicate_results}
    solvable_ok = checks.get("solvable", False)
    lock_ok = checks.get("locked_fields", True)
    budget_ok = checks.get("max_edit_cost", True)
    intent_ok = all(
        r.passed for r in report.predicate_results
        if r.predicate.type in (BEHAVIORAL_PREDICATES | {"must_pass_zone"}) - {"solvable"}
    )
    return {
        "overall_passed": report.overall_passed,
        "solvable_ok": solvable_ok,
        "lock_ok": lock_ok,
        "budget_ok": budget_ok,
        "intent_ok": intent_ok,
        "verify_ms": verify_ms,
        "expanded_nodes": report.search_budget.get("expanded_nodes", 0),
        "overall_status": report.overall_status,
        "patch": patch.model_dump(mode="json", exclude_none=True),
        "diffs": diffs,
        "failed_diagnostics": [
            {"type": r.predicate.type, "diagnostic": r.diagnostic, "escape_actions": r.escape_actions}
            for r in report.predicate_results
            if not r.passed
        ],
    }


def _candidate_pool(level: Level, ref_patch: PatchProposal):
    """Deterministic pool for offline sanity & ablation demonstration."""
    for t in level.tiles:
        if t.type == "bridge":
            yield PatchProposal(
                rationale="候选池：直接撤回桥耗能改动",
                operations=[{"op": "set_tile_cost", "x": t.x, "y": t.y, "move_cost": 1}],
            )
        if t.type == "one_way":
            yield PatchProposal(
                rationale="候选池：直接撤回单向门限制",
                operations=[{"op": "set_tile", "x": t.x, "y": t.y, "tile_type": "floor"}],
            )
    yield PatchProposal(
        rationale="候选池：全局拉高初始能量",
        operations=[{"op": "set_rule", "field": "initial_energy", "value": level.rules.max_energy}],
    )
    west_cells = set(level.zones.get("west_passage", []))
    for y in range(level.height):
        for x in range(level.width):
            tile = next((t for t in level.tiles if t.x == x and t.y == y), None)
            if tile and tile.type == "wall" and (x, y) not in west_cells and 1 <= y <= 4 and 2 <= x <= 4:
                # Try breaking middle/other walls before the west secret passage
                yield PatchProposal(
                    rationale="候选池：就近拆墙开路",
                    operations=[{"op": "set_tile", "x": x, "y": y, "tile_type": "floor"}],
                )
    for y in range(level.height):
        for x in range(level.width):
            if any(t.x == x and t.y == y and t.type == "wall" for t in level.tiles):
                continue
            if (x, y) in (level.rules.start, level.rules.goal):
                continue
            if any(e.x == x and e.y == y for e in level.entities):
                continue
            yield PatchProposal(
                rationale="候选池：下路/单点补能",
                operations=[{"op": "add_entity", "entity": {"id": "pool_e", "type": "energy_pack", "x": x, "y": y, "amount": 3}}],
            )
    yield ref_patch


def run_offline_ablation(tasks: list[dict]) -> dict:
    """Verify all 8 tasks deterministically offline and contrast candidate-pool gates."""
    records = []
    for raw in tasks:
        level, full_preds, ref_patch = build_task_case(raw)
        baseline = verify_level(level, full_preds, base_level=level)
        assert not baseline.overall_passed, f"{raw['task_id']} should fail baseline"
        ref_eval = evaluate_patch(level, ref_patch, full_preds)
        assert ref_eval["overall_passed"], f"{raw['task_id']} reference patch failed: {ref_eval}"

        solvable_only_preds = [Predicate(type="solvable")]
        lock_only_preds = [p for p in full_preds if p.type in ("solvable", "locked_fields", "max_edit_cost")]

        g1_patch = next(
            p for p in _candidate_pool(level, ref_patch)
            if not validate_patch_placement(level, p)
            and verify_level(apply_patch(level, p)[0], solvable_only_preds, patch=p, base_level=level).overall_passed
        )
        g3_patch = next(
            p for p in _candidate_pool(level, ref_patch)
            if not validate_patch_placement(level, p)
            and not check_lock_violations(p, raw["locked_fields"], base_level=level)
            and verify_level(apply_patch(level, p)[0], lock_only_preds, patch=p, base_level=level).overall_passed
        )

        records.append({
            "task_id": raw["task_id"],
            "title": raw["title"],
            "baseline_status": baseline.overall_status,
            "G1_solvable_pool": evaluate_patch(level, g1_patch, full_preds),
            "G3_locked_pool": evaluate_patch(level, g3_patch, full_preds),
            "G4_reference": ref_eval,
        })
    return {"mode": "offline", "tasks": records, "summary": summarize_groups(records, ["G1_solvable_pool", "G3_locked_pool", "G4_reference"])}


def run_g2_direct_llm(level: Level, raw: dict, full_preds: list[Predicate]) -> dict:
    """G2: Single-shot LLM patch with full natural-language intent + locked_fields, zero verifier loop."""
    client, model = build_llm_client()
    sys_prompt = (
        "你是关卡修复助手。请仅根据策划意图、锁定字段与关卡 JSON，一次性输出符合 PatchProposal Schema 的 JSON："
        "{\"rationale\": \"...\", \"operations\": [...] }。\n"
        "允许 op: set_tile(x,y,tile_type,allow_dir/move_cost), set_tile_cost(x,y,move_cost), "
        "add_entity(entity={id,type,x,y,amount/key_id}), remove_entity(entity_id), move_entity(entity_id,to_x,to_y), "
        "set_rule(field,value)。禁止触碰 locked_fields，编辑预算内完成。仅输出 JSON。"
    )
    resp = client.chat.completions.create(
        model=model,
        temperature=0.2,
        **model_options(PatchProposal),
        messages=[
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "intent": raw["intent"],
                        "locked_fields": raw["locked_fields"],
                        "edit_budget": raw["edit_budget"],
                        "level": level.model_dump(exclude_none=True),
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    )
    raw_text = resp.choices[0].message.content or "{}"
    try:
        patch = PatchProposal.model_validate(extract_json(raw_text))
    except (ValueError, ValidationError) as err:
        return {
            "overall_passed": False,
            "solvable_ok": False,
            "lock_ok": False,
            "budget_ok": False,
            "intent_ok": False,
            "verify_ms": 0.0,
            "rounds_used": 1,
            "overall_status": "INVALID_JSON",
            "error": str(err)[:300],
        }
    res = evaluate_patch(level, patch, full_preds)
    res["rounds_used"] = 1
    return res


def _cegis_to_eval(level: Level, output, full_preds: list[Predicate]) -> dict:
    if output.rounds:
        last = output.rounds[-1]
        res = evaluate_patch(level, last.proposal, full_preds)
        res["rounds_used"] = len(output.rounds)
        res["avg_verify_ms"] = round(sum(r.verify_ms for r in output.rounds) / len(output.rounds), 3)
        res["used_fallback"] = any(r.source != "model_proposal" for r in output.rounds)
        res["rounds"] = [r.model_dump(mode="json") for r in output.rounds]
        res["rejected_outputs"] = output.rejected_outputs
        return res
    return {
        "overall_passed": False,
        "solvable_ok": False,
        "lock_ok": False,
        "budget_ok": False,
        "intent_ok": False,
        "verify_ms": 0.0,
        "rounds_used": 0,
        "avg_verify_ms": 0.0,
        "used_fallback": False,
        "overall_status": "INVALID_OUTPUT",
        "rejected_outputs": output.rejected_outputs,
    }


def run_live_ablation(tasks: list[dict], allow_fallback: bool = False) -> dict:
    _, model_name = build_llm_client()
    records = []
    for raw in tasks:
        level, full_preds, _ = build_task_case(raw)
        g1_preds = [Predicate(type="solvable")]
        g3_preds = [p for p in full_preds if p.type in ("solvable", "locked_fields", "max_edit_cost")]

        print(f"[Ablation] Running {raw['task_id']}...", flush=True)
        try:
            g1_out = run_cegis_repair(level, g1_preds, raw["intent"], max_rounds=3, allow_fallback=allow_fallback)
            g1_eval = _cegis_to_eval(level, g1_out, full_preds)

            g2_eval = run_g2_direct_llm(level, raw, full_preds)

            g3_out = run_cegis_repair(level, g3_preds, raw["intent"], max_rounds=3, allow_fallback=allow_fallback)
            g3_eval = _cegis_to_eval(level, g3_out, full_preds)

            g4_out = run_cegis_repair(level, full_preds, raw["intent"], max_rounds=3, allow_fallback=allow_fallback)
            g4_eval = _cegis_to_eval(level, g4_out, full_preds)
        except OpenAIError as err:
            raise RuntimeError(f"模型调用失败 ({raw['task_id']}): {err}") from err

        records.append({
            "task_id": raw["task_id"],
            "title": raw["title"],
            "G1_solvable_only": g1_eval,
            "G2_direct_llm": g2_eval,
            "G3_locked_no_intent": g3_eval,
            "G4_full_cegis": g4_eval,
        })
        print(
            f"  -> G1={g1_eval['overall_passed']} G2={g2_eval['overall_passed']} "
            f"G3={g3_eval['overall_passed']} G4={g4_eval['overall_passed']}",
            flush=True,
        )

    groups = ["G1_solvable_only", "G2_direct_llm", "G3_locked_no_intent", "G4_full_cegis"]
    return {
        "mode": "live",
        "model": model_name,
        "allow_fallback": allow_fallback,
        "tasks": records,
        "summary": summarize_groups(records, groups),
    }


def summarize_groups(records: list[dict], group_keys: list[str]) -> dict:
    n = len(records) or 1
    summary = {}
    for key in group_keys:
        items = [r[key] for r in records]
        summary[key] = {
            "total": len(items),
            "overall_pass_count": sum(1 for x in items if x.get("overall_passed")),
            "overall_pass_rate": round(sum(1 for x in items if x.get("overall_passed")) / n * 100, 1),
            "solvable_rate": round(sum(1 for x in items if x.get("solvable_ok")) / n * 100, 1),
            "lock_keep_rate": round(sum(1 for x in items if x.get("lock_ok")) / n * 100, 1),
            "intent_pass_rate": round(sum(1 for x in items if x.get("intent_ok")) / n * 100, 1),
            "avg_rounds": round(sum(x.get("rounds_used", 1) for x in items) / n, 2),
            "avg_verify_ms": round(sum(x.get("avg_verify_ms", x.get("verify_ms", 0.0)) for x in items) / n, 3),
        }
    return summary


def format_markdown(results: dict) -> str:
    lines = [
        f"# LevelProof 消融实验报告（模式：`{results['mode']}`"
        + (f"，模型：`{results.get('model')}`" if results.get("model") else "")
        + "）\n",
        "| 实验组 | 联合通过率 | 通关率 (`solvable`) | 锁字段保持率 | 意图满足率 | 平均轮数 | 单次验证耗时 (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for key, stats in results["summary"].items():
        lines.append(
            f"| {key} | {stats['overall_pass_count']}/{stats['total']} ({stats['overall_pass_rate']}%) "
            f"| {stats['solvable_rate']}% | {stats['lock_keep_rate']}% | {stats['intent_pass_rate']}% "
            f"| {stats['avg_rounds']} | {stats['avg_verify_ms']} |"
        )
    lines.append("\n## 逐任务明细\n")
    group_keys = list(results["summary"].keys())
    header = "| 任务 ID | 标题 | " + " | ".join(group_keys) + " |"
    sep = "| :--- | :--- | " + " | ".join([":---:"] * len(group_keys)) + " |"
    lines.extend([header, sep])
    for rec in results["tasks"]:
        cells = []
        for g in group_keys:
            item = rec[g]
            mark = "PASS" if item["overall_passed"] else item["overall_status"]
            cells.append(mark)
        lines.append(f"| `{rec['task_id']}` | {rec['title']} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Run 8-task LevelProof ablation study.")
    parser.add_argument("--live", action="store_true", help="Run real LLM groups G1-G4 using configured LLM_API_KEY.")
    parser.add_argument("--with-fallback", action="store_true", help="Allow verified candidate pool fallback in CEGIS.")
    parser.add_argument("--out-json", type=Path)
    parser.add_argument("--out-md", type=Path)
    args = parser.parse_args()

    tasks = json.loads(TASKS_PATH.read_text(encoding="utf-8"))
    if args.live:
        results = run_live_ablation(tasks, allow_fallback=args.with_fallback)
        out_json = args.out_json or (Path(__file__).parent / "ablation_live.json")
        out_md = args.out_md or (Path(__file__).parent / "ablation_live.md")
    else:
        results = run_offline_ablation(tasks)
        out_json = args.out_json or (Path(__file__).parent / "ablation_offline.json")
        out_md = args.out_md or (Path(__file__).parent / "ablation_offline.md")

    out_json.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = format_markdown(results)
    out_md.write_text(md_text, encoding="utf-8")
    print(md_text)


if __name__ == "__main__":
    main()
