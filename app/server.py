"""FastAPI server for LevelProof (Track A / Track C interactive workbench)."""
from __future__ import annotations
from collections import Counter
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAIError
from pydantic import BaseModel, Field, ValidationError
import uvicorn

from app.repair_jobs import RepairJobs
from agent.llm_client import configured_model
from agent.intent_compiler import compile_intent_to_predicates, validate_behavioral_predicates
from agent.protection import resolve_protection
from agent.repair_loop import run_cegis_repair
from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import ConfirmedRepairPayload, ConstraintLock, Level, PatchProposal, Predicate, ReproBundle
from core.verifier import bfs_search, verify_level
from app.studio import router as studio_router
from scenarios import PRESET_INTENTS, bridge_fixture, load_scenario, one_way_fixture

STATIC_DIR = Path(__file__).with_name("static")
INDEX_PAGE = STATIC_DIR / "index.html"

app = FastAPI(title="LevelProof", version="2.0")
app.include_router(studio_router)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _build_traces(repaired: Level, report: ReproBundle) -> tuple[list[dict], list[dict] | None]:
    engine = GridEngine(repaired)
    primary_actions: list[str] = []
    secondary_actions: list[str] = []
    for pr in report.predicate_results:
        if pr.secondary_actions and not secondary_actions:
            primary_actions = pr.witness_actions
            secondary_actions = pr.secondary_actions
            break
    if not primary_actions:
        for pr in report.predicate_results:
            if pr.passed and pr.witness_actions:
                primary_actions = pr.witness_actions
                break
        if not primary_actions and report.predicate_results:
            primary_actions = report.predicate_results[0].witness_actions
    primary_trace = engine.replay(primary_actions)
    secondary_trace = engine.replay(secondary_actions) if secondary_actions else None
    return primary_trace, secondary_trace


def make_result(level: Level, repaired: Level, diff: list[dict], report: ReproBundle, *,
                max_nodes: int = 150_000) -> dict[str, Any]:
    before = bfs_search(level, max_nodes=max_nodes)
    after_trace, secondary_trace = _build_traces(repaired, report)
    return {
        "before": level.model_dump(mode="json"),
        "after": repaired.model_dump(mode="json"),
        "before_status": before.status.value,
        "before_trace": GridEngine(level).replay(before.actions),
        "before_failure_event": before.terminal_failure_event.model_dump(mode="json") if before.terminal_failure_event else None,
        "after_trace": after_trace,
        "secondary_trace": secondary_trace,
        "diff": diff,
        "report": report.model_dump(mode="json"),
    }


def evaluate(mode: str, cost: int = 2) -> dict[str, Any]:
    if mode == "one_way":
        level = load_scenario("one_way")
        predicates, patch = one_way_fixture()
    elif mode in ("lower_only", "both") and cost in (1, 2, 3):
        level = load_scenario("bridge")
        level.tiles[0].move_cost = cost
        predicates, patch = bridge_fixture(mode)
    else:
        raise ValueError("请选择有效关卡，并填写 1–3 的桥耗能。")

    locked = [p for pred in predicates if pred.type == "locked_fields" for p in pred.paths]
    lock_viols = check_lock_violations(patch, locked, base_level=level)
    struct_errs = validate_patch_placement(level, patch)
    repaired, diff = apply_patch(level, patch)
    report = verify_level(
        repaired,
        predicates,
        patch=patch,
        lock_violations=lock_viols,
        structural_errors=struct_errs,
        base_level=level,
    )
    return make_result(level, repaired, diff, report)


def _agent_level_from_mode(mode: str | None, cost: Any) -> tuple[Level, list[str]]:
    if mode == "one_way":
        return load_scenario("one_way"), ["tiles[4,2]", "entities[k1]", "entities[d1]"]
    if mode not in ("lower_only", "both") or type(cost) is not int or cost not in (1, 2, 3):
        raise ValueError("关卡或桥耗能无效。")
    level = load_scenario("bridge")
    level.tiles[0].move_cost = cost
    return level, ["tiles[3,2].move_cost"]


def _resolve_level_and_locks(body: dict[str, Any]) -> tuple[Level, list[str]]:
    if isinstance(body.get("level"), dict):
        level = Level.model_validate(body["level"])
        raw_locks = body.get("locked_fields")
        if raw_locks is None:
            locks = []
        elif isinstance(raw_locks, list) and all(isinstance(item, str) for item in raw_locks):
            locks = raw_locks
        else:
            raise ValueError("locked_fields 必须是字符串数组。")
        return level, locks
    return _agent_level_from_mode(body.get("mode"), body.get("cost"))


def _positional_locks(level: Level, locks: list[ConstraintLock]) -> list[ConstraintLock]:
    if any(not (0 <= lock.x < level.width and 0 <= lock.y < level.height) for lock in locks):
        raise ValueError("位置锁的坐标必须在关卡内。")
    return list({(lock.type, lock.x, lock.y, lock.radius): lock for lock in locks}.values())


def agent_request(path: str, body: dict[str, Any]) -> dict[str, Any]:
    intent = body.get("intent")
    if not isinstance(intent, str) or not 1 <= len(intent.strip()) <= 500:
        raise ValueError("请输入 1–500 字的设计意图。")
    level, locks = _resolve_level_and_locks(body)
    edit_budget = body.get("edit_budget", 3)
    if type(edit_budget) is not int or not 0 <= edit_budget <= 10:
        raise ValueError("edit_budget 须为 0–10 的整数。")
    raw_positions = body.get("constraint_locks", [])
    if not isinstance(raw_positions, list):
        raise ValueError("constraint_locks 必须是位置锁数组。")
    positions = _positional_locks(level, [ConstraintLock.model_validate(item) for item in raw_positions])

    previous = body.get("approved_baseline")
    approved_baseline = Level.model_validate(previous) if previous is not None else None

    if path == "/api/compile":
        if not os.getenv("LLM_API_KEY"):
            raise RuntimeError("模型未配置（LLM_API_KEY 未设置）。可点击「离线预设演示」体验完整验证与回放。")
        options = {}
        if approved_baseline is not None:
            options["approved_baseline"] = approved_baseline
        if positions:
            options["positional_locks"] = positions
        predicates = compile_intent_to_predicates(level, intent.strip(), locks, edit_budget=edit_budget, **options)
        if locks or positions or approved_baseline is not None:
            authored = [item for item in predicates if item.type == "locked_fields"]
            locks, positions = resolve_protection(
                level, intent.strip(), [*locks, *(field for item in authored for field in item.paths)],
                approved_baseline=approved_baseline,
                positional_locks=[*positions, *(lock for item in authored for lock in item.constraint_locks)],
            )
            predicates = [item for item in predicates if item.type != "locked_fields"]
            if locks or positions:
                predicates.append(Predicate(type="locked_fields", paths=locks, constraint_locks=positions))
        return {"predicates": [p.model_dump(mode="json", exclude_none=True) for p in predicates]}

    raw = body.get("predicates")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
        raise ValueError("请先编译并确认至少一条验收条件。")
    predicates = [Predicate.model_validate(item) for item in raw]

    behavioral = validate_behavioral_predicates(level, predicates, allow_legacy=True)

    confirmed = [
        Predicate(type="solvable"),
        *[p for p in behavioral if p.type != "solvable"],
    ]
    received_locks = [item for item in predicates if item.type == "locked_fields"]
    locks, positions = resolve_protection(
        level, intent.strip(), [*locks, *(path for item in received_locks for path in item.paths)],
        approved_baseline=approved_baseline,
        positional_locks=_positional_locks(level, [*positions, *(lock for item in received_locks for lock in item.constraint_locks)]),
    )
    if locks or positions:
        confirmed.append(Predicate(type="locked_fields", paths=locks, constraint_locks=positions))
    budgets = [item.budget for item in predicates if item.type == "max_edit_cost"]
    confirmed.append(Predicate(type="max_edit_cost", budget=min([edit_budget, *budgets])))

    return repair_confirmed(level, confirmed, intent.strip())


def repair_confirmed(level: Level, predicates: list[Predicate], intent: str, *,
                     max_nodes: int = 150_000) -> dict[str, Any]:
    result = None
    if os.getenv("LLM_API_KEY"):
        try:
            result = run_cegis_repair(level, predicates, intent, max_nodes=max_nodes, retain_failed_requests=True)
        except OpenAIError:
            pass
    requests = result.model_requests if result is not None else []
    completed = [item for item in requests if item.transport_error is None]
    activity = {
        "attempted": len(requests),
        "completed": len(completed),
        "models": dict(Counter(item.response_model for item in completed if item.response_model is not None)),
    }
    performance = {
        "inference_ms": round(sum(item.elapsed_ms for item in completed), 3),
        "round_inference_ms": [round(item.elapsed_ms, 3) for item in completed],
        "prompt_tokens": sum(item.prompt_tokens or 0 for item in completed) if completed and
                         all(item.prompt_tokens is not None for item in completed) else None,
    }
    if result is None or result.transport_error:
        baseline = result.baseline_report if result is not None else verify_level(
            level, predicates, base_level=level, max_nodes=max_nodes)
        response = make_result(level, level, [], baseline, max_nodes=max_nodes)
        response.update(agent_success=False, rounds=[], rejected_outputs=[],
                        repair_status="LLM_SERVICE_UNAVAILABLE", model_activity=activity, model_performance=performance)
        return response

    last_round = result.rounds[-1] if result.rounds else None
    if result.success and result.final_level is not None:
        response = make_result(
            level,
            result.final_level,
            last_round.diffs if last_round else [],
            last_round.report if last_round else result.baseline_report,
            max_nodes=max_nodes,
        )
    else:
        response = make_result(
            level,
            level,
            [],
            result.baseline_report,
            max_nodes=max_nodes,
        )
    response["agent_success"] = result.success
    response["repair_status"] = (
        "SUGGESTION_VERIFIED" if result.success and result.rounds else
        "NOT_NEEDED" if result.success else "NO_VERIFIED_REPAIR"
    )
    response["rounds"] = [r.model_dump(mode="json") for r in result.rounds]
    response["rejected_outputs"] = result.rejected_outputs
    response["model_activity"] = activity
    response["model_performance"] = performance
    return response


class BaselinePayload(BaseModel):
    level: Level
    predicates: list[Predicate] = Field(default_factory=lambda: [Predicate(type="solvable")])


@app.get("/", response_class=HTMLResponse)
def get_index() -> HTMLResponse:
    return HTMLResponse(INDEX_PAGE.read_text(encoding="utf-8"))


@app.get("/api/health")
def get_health() -> dict[str, Any]:
    return {
        "ok": True,
        "llm_configured": bool(os.getenv("LLM_API_KEY")),
        "model": configured_model(),
        "base_url": os.getenv("LLM_BASE_URL", "https://api-inference.modelscope.cn/v1"),
    }


@app.get("/api/levels")
def get_levels() -> dict[str, Any]:
    bridge = load_scenario("bridge")
    one_way = load_scenario("one_way")
    return {
        "levels": {
            "bridge": {
                "level": bridge.model_dump(mode="json"),
                "default_locks": ["tiles[3,2].move_cost"],
                "presets": [
                    {
                        "id": "lower_only",
                        "label": "下路唯一解",
                        "intent": PRESET_INTENTS["bridge"]["lower_only"],
                        "eval_mode": "lower_only",
                    },
                    {
                        "id": "both",
                        "label": "保住双路线",
                        "intent": PRESET_INTENTS["bridge"]["both"],
                        "eval_mode": "both",
                    },
                ],
            },
            "one_way": {
                "level": one_way.model_dump(mode="json"),
                "default_locks": ["tiles[4,2]", "entities[k1]", "entities[d1]"],
                "presets": [
                    {
                        "id": "west_return",
                        "label": "西侧密道返回",
                        "intent": PRESET_INTENTS["one_way"]["west_return"],
                        "eval_mode": "one_way",
                    },
                ],
            },
        }
    }


@app.post("/api/baseline")
def post_baseline(payload: BaselinePayload) -> dict[str, Any]:
    report = verify_level(payload.level, payload.predicates, base_level=payload.level)
    search = bfs_search(payload.level)
    trace = GridEngine(payload.level).replay(search.actions)
    return {
        "level": payload.level.model_dump(mode="json"),
        "before_status": search.status.value,
        "trace": trace,
        "repro_bundle": report.model_dump(mode="json"),
    }


@app.get("/api/evaluate")
def get_evaluate(mode: str = Query("lower_only"), cost: int = Query(2)) -> dict[str, Any]:
    try:
        return evaluate(mode, cost)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err


def _handle_agent_endpoint(path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        return agent_request(path, body)
    except RuntimeError as err:
        raise HTTPException(status_code=503, detail=str(err)) from err
    except OpenAIError as err:
        raise HTTPException(status_code=502, detail=f"上游模型调用失败：{type(err).__name__}") from err
    except (ValueError, ValidationError) as err:
        raise HTTPException(status_code=400 if "意图" in str(err) or "区域" in str(err) or "无效" in str(err) else 422, detail=str(err)[:300]) from err


@app.post("/api/compile")
def post_compile(body: dict[str, Any]) -> dict[str, Any]:
    return _handle_agent_endpoint("/api/compile", body)


repair_jobs = RepairJobs(lambda path, body: _handle_agent_endpoint(path, body))


@app.post("/api/repair")
def post_repair(body: dict[str, Any], prefer: str = Header(default="")):
    if "respond-async" in {token.strip().casefold() for token in prefer.split(",")}:
        return repair_jobs.submit(body)
    return _handle_agent_endpoint("/api/repair", body)


@app.get("/api/repair/jobs/{job_id}")
def get_repair_job(job_id: str):
    return repair_jobs.read(job_id)


@app.post("/api/repair/confirmed")
def post_confirmed_repair(payload: ConfirmedRepairPayload) -> dict[str, Any]:
    try:
        validate_behavioral_predicates(payload.level, payload.predicates)
        _positional_locks(payload.level, [lock for predicate in payload.predicates for lock in predicate.constraint_locks])
        if not payload.intent.strip() or any(item.schema_version != "2.0" for item in payload.predicates):
            raise ValueError("Confirmed repair requires intent and v2 predicates")
        return repair_confirmed(payload.level, payload.predicates, payload.intent.strip(), max_nodes=payload.max_nodes)
    except ValueError as error:
        raise HTTPException(422, detail=str(error)[:300]) from error


def main() -> None:
    host = os.getenv("LEVELPROOF_HOST", "127.0.0.1")
    port = int(os.getenv("LEVELPROOF_PORT", "7860"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
