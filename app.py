"""Local, offline LevelProof demo server."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openai import OpenAIError
from agent.repair_loop import compile_intent_to_predicates, run_cegis_repair
from core.engine import GridEngine
from core.patcher import apply_patch
from core.schema import PatchProposal, Predicate
from core.verifier import bfs_search, verify_level
from scenarios import bridge_fixture, load_scenario

PAGE = Path(__file__).with_name("index.html")


def evaluate(mode: str, cost: int) -> dict:
    if mode == "one_way":
        level = load_scenario("one_way")
        predicates = [Predicate(type="solvable"), Predicate(type="only_pass_zone", zone="key_route")]
        patch = PatchProposal(rationale="调整单向门的入口方向", operations=[
            {"op": "set_tile", "x": 2, "y": 1, "tile_type": "one_way", "allow_dir": "E"},
        ])
    elif mode in ("lower_only", "both") and cost in (1, 2, 3):
        level = load_scenario("bridge")
        level.tiles[0].move_cost = cost
        predicates, patch = bridge_fixture(mode)
    else:
        raise ValueError("请选择有效关卡，并填写 1–3 的桥耗能。")

    repaired, diff = apply_patch(level, patch)
    report = verify_level(repaired, predicates, patch=patch)
    return make_result(level, repaired, diff, report)


def make_result(level, repaired, diff, report):
    before = bfs_search(level)
    after = bfs_search(repaired)
    return {
        "before": level.model_dump(mode="json"),
        "after": repaired.model_dump(mode="json"),
        "before_status": before.status.value,
        "before_trace": GridEngine(level).replay(before.actions),
        "after_trace": GridEngine(repaired).replay(after.actions),
        "diff": diff,
        "report": report.model_dump(mode="json"),
    }



def agent_level(mode, cost):
    if mode == "one_way":
        return load_scenario("one_way"), ["entities[key]", "entities[door]"]
    if mode not in ("lower_only", "both") or type(cost) is not int or cost not in (1, 2, 3):
        raise ValueError("关卡或桥耗能无效。")
    level = load_scenario("bridge")
    level.tiles[0].move_cost = cost
    return level, ["tiles[2,0].move_cost"]


def agent_request(path, body):
    intent = body.get("intent")
    if not isinstance(intent, str) or not 1 <= len(intent.strip()) <= 500:
        raise ValueError("请输入 1–500 字的设计意图。")
    level, locks = agent_level(body.get("mode"), body.get("cost"))
    if not os.getenv("LLM_API_KEY"):
        raise RuntimeError("模型未配置。可先使用离线示例。")
    if path == "/api/compile":
        predicates = compile_intent_to_predicates(level, intent, locks, edit_budget=3)
    else:
        raw = body.get("predicates")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
            raise ValueError("请先确认生成的验收条件。")
        predicates = [Predicate.model_validate(item) for item in raw]

    allowed = {"solvable", "must_pass_zone", "only_pass_zone", "require_distinct_routes"}
    behavioral = [p for p in predicates if p.type in allowed]
    for predicate in behavioral:
        zones = (predicate.zone_a, predicate.zone_b) if predicate.type == "require_distinct_routes" else (predicate.zone,)
        if predicate.type != "solvable" and any(zone not in level.zones for zone in zones):
            raise ValueError("验收条件引用了无效区域。")
    confirmed = [
        Predicate(type="solvable"),
        *[p for p in behavioral if p.type != "solvable"],
        Predicate(type="locked_fields", paths=locks),
        Predicate(type="max_edit_cost", budget=3),
    ]
    if path == "/api/compile":
        return {"predicates": [p.model_dump(mode="json", exclude_none=True) for p in confirmed]}
    result = run_cegis_repair(level, confirmed, intent)
    last_round = result.rounds[-1] if result.rounds else None
    if result.success:
        response = make_result(level, result.final_level, last_round.diffs if last_round else [],
                               last_round.report if last_round else result.baseline_report)
    else:
        response = make_result(level, level, [], last_round.report if last_round else result.baseline_report)
    response["agent_success"] = result.success
    response["rounds"] = [r.model_dump(mode="json") for r in result.rounds]
    return response


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/api/compile", "/api/repair"):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16000:
                raise ValueError("请求大小无效。")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象。")
            payload = agent_request(path, body)
        except (OpenAIError, RuntimeError):
            payload = {"error": "模型调用不可用，请检查服务端配置后重试。"}
            status = 503
        except ValueError as error:
            payload = {"error": str(error)[:300]}
            status = 400
        else:
            status = 200
        self.respond(status, "application/json", json.dumps(payload).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            self.respond(200, "text/html; charset=utf-8", PAGE.read_bytes())
        elif url.path == "/api/evaluate":
            query = parse_qs(url.query)
            try:
                result = evaluate(query.get("mode", ["lower_only"])[0], int(query.get("cost", ["2"])[0]))
            except ValueError as error:
                self.respond(400, "application/json", json.dumps({"error": str(error)}).encode())
            else:
                self.respond(200, "application/json", json.dumps(result).encode())
        else:
            self.send_error(404)

    def respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    host = os.getenv("LEVELPROOF_HOST", "127.0.0.1")
    port = int(os.getenv("LEVELPROOF_PORT", "7860"))
    with ThreadingHTTPServer((host, port), Handler) as server:
        print(f"LevelProof: http://{host}:{port}", flush=True)
        server.serve_forever()
