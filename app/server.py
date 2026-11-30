"""FastAPI server for LevelProof (Track A / Track C interactive workbench)."""
from __future__ import annotations
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAIError
from pydantic import BaseModel, Field, ValidationError
import uvicorn

from agent.intent_compiler import compile_intent_to_predicates
from agent.repair_loop import run_cegis_repair
from core.engine import GridEngine
from core.patcher import apply_patch, check_lock_violations, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate, ReproBundle
from core.verifier import bfs_search, verify_level
from scenarios import PRESET_INTENTS, bridge_fixture, load_scenario, one_way_fixture

STATIC_DIR = Path(__file__).with_name("static")
INDEX_PAGE = STATIC_DIR / "index.html"

app = FastAPI(title="LevelProof", version="1.0")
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


def make_result(level: Level, repaired: Level, diff: list[dict], report: ReproBundle) -> dict[str, Any]:
    before = bfs_search(level)
    after_trace, secondary_trace = _build_traces(repaired, report)
    return {
        "before": level.model_dump(mode="json"),
        "after": repaired.model_dump(mode="json"),
        "before_status": before.status.value,
        "before_trace": GridEngine(level).replay(before.actions),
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


def agent_request(path: str, body: dict[str, Any]) -> dict[str, Any]:
    intent = body.get("intent")
    if not isinstance(intent, str) or not 1 <= len(intent.strip()) <= 500:
        raise ValueError("请输入 1–500 字的设计意图。")
    level, locks = _resolve_level_and_locks(body)
    edit_budget = body.get("edit_budget", 3)
    if type(edit_budget) is not int or not 1 <= edit_budget <= 10:
        raise ValueError("edit_budget 须为 1–10 的整数。")

    if not os.getenv("LLM_API_KEY"):
        raise RuntimeError("模型未配置（LLM_API_KEY 未设置）。可点击「离线预设演示」体验完整验证与回放。")

    if path == "/api/compile":
        predicates = compile_intent_to_predicates(level, intent.strip(), locks, edit_budget=edit_budget)
        return {"predicates": [p.model_dump(mode="json", exclude_none=True) for p in predicates]}

    raw = body.get("predicates")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
        raise ValueError("请先编译并确认至少一条验收条件。")
    predicates = [Predicate.model_validate(item) for item in raw]

    allowed_behavioral = {"solvable", "must_pass_zone", "only_pass_zone", "require_distinct_routes"}
    behavioral = [p for p in predicates if p.type in allowed_behavioral]
    for predicate in behavioral:
        zones = (predicate.zone_a, predicate.zone_b) if predicate.type == "require_distinct_routes" else (predicate.zone,)
        if predicate.type != "solvable" and any(zone not in level.zones for zone in zones):
            raise ValueError(f"验收条件引用了无效区域：{zones}。")

    confirmed = [
        Predicate(type="solvable"),
        *[p for p in behavioral if p.type != "solvable"],
    ]
    if locks:
        confirmed.append(Predicate(type="locked_fields", paths=locks))
    confirmed.append(Predicate(type="max_edit_cost", budget=edit_budget))

    result = run_cegis_repair(level, confirmed, intent.strip())
    last_round = result.rounds[-1] if result.rounds else None
    if result.success and result.final_level is not None:
        response = make_result(
            level,
            result.final_level,
            last_round.diffs if last_round else [],
            last_round.report if last_round else result.baseline_report,
        )
    else:
        response = make_result(
            level,
            level,
            [],
            last_round.report if last_round else result.baseline_report,
        )
    response["agent_success"] = result.success
    response["rounds"] = [r.model_dump(mode="json") for r in result.rounds]
    response["rejected_outputs"] = result.rejected_outputs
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
        "model": os.getenv("LLM_MODEL", "Qwen/Qwen3-8B"),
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


@app.post("/api/repair")
def post_repair(body: dict[str, Any]) -> dict[str, Any]:
    return _handle_agent_endpoint("/api/repair", body)


def main() -> None:
    host = os.getenv("LEVELPROOF_HOST", "127.0.0.1")
    port = int(os.getenv("LEVELPROOF_PORT", "7860"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
