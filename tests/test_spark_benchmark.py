from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import runpy

import pytest


@pytest.fixture
def spark():
    script = Path(__file__).resolve().parents[1] / "deploy/dgx-spark/benchmark_spark.py"
    return runpy.run_path(str(script))["load_phase"].__globals__


def test_load_collects_200_http_outcomes_without_hiding_failed_requests(spark, monkeypatch):
    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            if self.path == "/v1/models":
                self.reply(200, b'{"data":[{"id":"Qwen/Qwen3-8B"},{"id":null}]}')
                return
            payload = (
                b'# HELP sglang:kv_used_tokens used\n'
                b'sglang:kv_used_tokens{model_name="local-control"} 0\n'
                b'sglang:num_running_reqs{model_name="local-control"} 0\n'
                b'sglang:num_queue_reqs{model_name="local-control"} 0\n'
                b'sglang:kv_evictable_tokens{model_name="local-control"} 512\n'
            )
            self.reply(200, payload)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["case"] == "transport":
                self.reply(503, b"local control")
            elif body["case"] == "api":
                self.reply(200, b'{"repair_status":"LLM_SERVICE_UNAVAILABLE","report":{"overall_status":"FAIL_DEADLOCK"}}')
            elif body["case"] == "malformed":
                self.reply(200, b"[]")
            else:
                self.reply(200, b'{"repair_status":"SUGGESTION_VERIFIED","report":{"overall_status":"PASS"},"model_activity":{"attempted":1,"completed":1,"models":{"Qwen/Qwen3-8B":1}}}')

        def reply(self, code, body):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setitem(spark, "memory", lambda: {"unified_used_estimate_bytes": 420, "swap_used_bytes": 0,
                                                "gpu_reported_used_bytes": None})
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = f"http://127.0.0.1:{server.server_port}"
        try:
            assert spark["model_catalog"](root + "/health") == {"models": ["Qwen/Qwen3-8B"]}
            result = spark["load_phase"](root + "/repair", [{"case": item} for item in
                                         ("verified", "transport", "api", "malformed")], 8, 200, 5, root + "/metrics",
                                         task_ids=["A", "B", "C", "D"])
        finally:
            server.shutdown()
            thread.join()
    assert result["request_count"] == 200
    assert [row["task_id"] for row in result["requests"]] == ["A", "B", "C", "D"] * 50
    assert result["verified_repairs"] == result["transport_failures"] == 50
    assert result["model_unavailable_responses"] == result["invalid_repair_responses"] == 50
    assert result["model_completions"] == 50 and result["responses_without_model_evidence"] == 0
    assert result["response_models"] == {"Qwen/Qwen3-8B": 50}
    assert result["p95_ms"] >= result["p50_ms"] >= 0
    assert result["sampled_peaks_bytes"]["gpu_reported_used_bytes"] is None
    assert result["active_kv_samples"] == 0
    assert result["memory_samples"][0]["scheduler"]["kv_evictable_tokens"] == 512


def test_idle_evidence_distinguishes_reclaimable_cache_restart_and_oom(spark):
    started = {"container_id": "same", "started_at": "time", "running": True,
               "restart_count": 0, "oom_killed": False}
    zero_active = [{"scheduler": {"kv_used_tokens": 0, "kv_evictable_tokens": 512}}] * 3
    assess = spark["long_run_findings"]
    healthy = assess(zero_active, zero_active, {"oom_lines": 0}, started, started)
    assert healthy["idle_active_kv_status"] == "NO_ACTIVE_KV_AT_IDLE"
    retained = [{"scheduler": {"kv_used_tokens": 64}}] * 3
    assert assess(zero_active, retained, {"oom_lines": 0}, started, started)[
        "idle_active_kv_status"] == "ACTIVE_KV_REMAINS_AT_IDLE"
    restarted = assess(zero_active, zero_active, {"oom_lines": 0}, started, {**started, "restart_count": 1})
    assert restarted["oom_status"] == restarted["idle_active_kv_status"] == "INSUFFICIENT_EVIDENCE"
    oom = assess([], [], {}, started, {**started, "running": False, "oom_killed": True})
    assert oom["oom_status"] == "OOM_OBSERVED"


def test_cold_start_requires_an_actual_container_launch(spark, monkeypatch, tmp_path):
    from datetime import datetime, timezone

    health = "http://127.0.0.1:30000/health"
    ready = {"container_id": "container", "running": True, "restart_count": 0,
             "published_model_ports": [{"HostIp": "127.0.0.1", "HostPort": "30000"}]}
    monkeypatch.setitem(spark, "container", lambda _path: ready)
    monkeypatch.setitem(spark, "request", lambda *_args: {"http_status": 200})
    warm = spark["startup"](tmp_path / "compose.yaml", health, 5, True)
    assert warm["state"] == "ALREADY_HEALTHY" and warm["elapsed_ms"] is None
    assert warm["container_to_ready_ms"] is None

    with pytest.raises(ValueError, match="not a published port"):
        spark["startup"](tmp_path / "compose.yaml", "http://127.0.0.1:30001/health", 5, True)

    observed = iter([None, ready, ready])
    responses = iter([503, 200])
    called = []
    monkeypatch.setitem(spark, "container", lambda _path: next(observed))
    monkeypatch.setitem(spark, "request", lambda *_args: {"http_status": next(responses)})

    def launch(arguments, **options):
        called.append(arguments)
        ready["started_at"] = datetime.now(timezone.utc).isoformat()

    monkeypatch.setattr(spark["subprocess"], "run", launch)
    cold = spark["startup"](tmp_path / "compose.yaml", health, 5, True)
    assert cold["state"] == "STARTED_TO_HEALTHY"
    assert 0 <= cold["container_to_ready_ms"] <= cold["elapsed_ms"]
    assert datetime.fromisoformat(cold["ready_time_utc"]) >= datetime.fromisoformat(ready["started_at"])
    assert called[0][-4:] == ["up", "--detach", "--no-deps", "model"]
    restarted = {**ready, "restart_count": 1}
    observed = iter([None, ready, restarted])
    responses = iter([503, 200])
    with pytest.raises(ValueError, match="restarted before it reported ready"):
        spark["startup"](tmp_path / "compose.yaml", health, 5, True)




def test_confirmed_repair_retains_exact_contract_and_search_budget(monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import app

    monkeypatch.delenv("LLM_API_KEY", raising=False)
    payload = {
        "level": {"level_id": "control", "name": "Control", "width": 4, "height": 1,
                  "rules": {"start": [0, 0], "goal": [3, 0], "initial_energy": 4}},
        "intent": "Keep each confirmed constraint while checking reachability",
        "max_nodes": 0,
        "predicates": [
            {"type": "solvable"},
            {"type": "locked_fields", "paths": ["rules.initial_energy"],
             "constraint_locks": [{"type": "no_compensate_adjacent", "x": 1, "y": 0, "radius": 2}]},
            {"type": "max_edit_cost", "budget": 0},
        ],
    }
    with TestClient(app) as client:
        response = client.post("/api/repair/confirmed", json=payload)
    response.raise_for_status()
    result = response.json()
    report = result["report"]
    assert result["repair_status"] == "LLM_SERVICE_UNAVAILABLE" and result["before_status"] == "UNKNOWN"
    assert result["model_activity"] == {"attempted": 0, "completed": 0, "models": {}}
    assert report["overall_status"] == "UNKNOWN" and report["search_budget"]["max_nodes"] == 0
    _, locked, budget = [row["predicate"] for row in report["predicate_results"]]
    assert locked["paths"] == ["rules.initial_energy"]
    assert locked["constraint_locks"] == payload["predicates"][1]["constraint_locks"]
    assert budget["budget"] == 0


def test_formal_evidence_requires_cold_start_and_model_work_in_every_phase(spark):
    phase = {"transport_failures": 0, "invalid_repair_responses": 0, "model_unavailable_responses": 0,
             "model_completions": 200, "responses_without_model_evidence": 0,
             "response_models": {"Qwen/Qwen3-8B": 200},
             "active_kv_samples": 1,
             "sampled_peaks_bytes": {"unified_used_estimate_bytes": 40, "gpu_model_process_used_bytes": 25}}
    report = {"input_scope": "sealed_holdout_export", "cold_start_verified": True, "app_model_binding_verified": True, "phases": [phase] * 4,
              "model_catalog": {"models": ["Qwen/Qwen3-8B"]},
              "long_run": phase.copy(), "idle": {"unified_used_estimate_bytes": 20, "gpu_model_process_used_bytes": 10},
              "long_run_evidence": {"oom_status": "NO_OOM_OBSERVED", "idle_active_kv_status": "NO_ACTIVE_KV_AT_IDLE"}}
    assert all(spark["acceptance_checks"](report).values())

    for response_models in ({"Qwen/Qwen3-4B": 200}, {"Qwen/Qwen3-8B": 199}, {}):
        report["long_run"]["response_models"] = response_models
        assert not spark["acceptance_checks"](report)["model_identity"]
    report["long_run"]["response_models"] = phase["response_models"]
    report["model_catalog"] = {"models": ["Qwen/Qwen3-4B"]}
    assert not spark["acceptance_checks"](report)["model_identity"]
    report["model_catalog"] = {"models": ["Qwen/Qwen3-8B"]}
    report["cold_start_verified"] = False
    report["long_run"]["active_kv_samples"] = 0
    report["long_run"]["model_completions"] = 0  # 200 fast HTTP responses that never called the model
    report["long_run"]["sampled_peaks_bytes"] = {"unified_used_estimate_bytes": None}
    assert {key for key, passed in spark["acceptance_checks"](report).items() if not passed} == {
        "cold_start", "model_activity", "model_identity", "memory_samples",
        "gpu_memory_samples", "active_kv_under_load",
    }


@pytest.mark.parametrize("model_http_status", [200, 503])
def test_confirmed_repair_reports_real_model_http_activity(monkeypatch, model_http_status):
    from fastapi.testclient import TestClient
    from app.server import app

    proposal = {"rationale": "restore energy", "operations": [
        {"op": "add_entity", "entity": {"id": "supply", "type": "energy_pack", "x": 1, "y": 0, "amount": 1}},
    ]}
    model_calls = []

    class Backend(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            model_calls.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            response = {"model": "Qwen/Qwen3-8B", "choices": [{"message": {"content": json.dumps(proposal)}}]}
            if model_http_status == 503:
                response = {"error": {"message": "unavailable"}}
            raw = json.dumps(response).encode("utf-8")
            self.send_response(model_http_status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

    payload = {"level": {"level_id": "energy", "name": "Energy", "width": 3, "height": 1,
                         "rules": {"start": [0, 0], "goal": [2, 0], "initial_energy": 1}},
               "intent": "Restore energy", "predicates": [{"type": "solvable"}], "max_nodes": 100}
    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("LLM_API_KEY", "local-control")
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        try:
            with TestClient(app) as client:
                response = client.post("/api/repair/confirmed", json=payload)
        finally:
            server.shutdown()
            thread.join()

    response.raise_for_status()
    result = response.json()
    assert model_calls == ["/v1/chat/completions"]
    served_models = {"Qwen/Qwen3-8B": 1} if model_http_status == 200 else {}
    assert result["model_activity"] == {"attempted": 1, "completed": int(model_http_status == 200),
                                        "models": served_models}
    if model_http_status == 200:
        assert result["repair_status"] == "SUGGESTION_VERIFIED"
        assert result["report"]["overall_status"] == "PASS"
    else:
        assert result["repair_status"] == "LLM_SERVICE_UNAVAILABLE"
        assert result["report"]["overall_status"] == "FAIL_DEADLOCK"


@pytest.mark.parametrize(("apps", "expected"), [
    ("104, 1500\n448, N/A\n123, 500\n", 2000 * 1024**2),
    ("104, 1500\n123, [N/A]\n", None),
    ("448, 7200\n", None),
])
def test_spark_gpu_process_memory_filters_other_containers(spark, monkeypatch, apps, expected):
    from types import SimpleNamespace

    commands = []

    def command(args, **options):
        commands.append(args)
        assert options["check"] and options["timeout"] == 2
        stdout = "PID\n104\n123\n" if args[0] == "docker" else apps
        return SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(spark["subprocess"], "run", command)
    assert spark["model_process_memory"]("model-container") == expected
    assert commands[0] == ["docker", "top", "model-container", "-eo", "pid"]
    assert commands[1][1] == "--query-compute-apps=pid,used_gpu_memory"


def test_long_phase_observes_positive_kv_through_real_metrics_http(spark, monkeypatch):
    from threading import Lock
    from time import sleep

    active = 0
    mutex = Lock()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            with mutex:
                data = (f"sglang:num_running_reqs {active}\nsglang:kv_used_tokens {active * 32}\n"
                        "sglang:num_queue_reqs 0\n")
            self.reply(data.encode())

        def do_POST(self):
            nonlocal active
            self.rfile.read(int(self.headers["Content-Length"]))
            with mutex:
                active += 1
            try:
                sleep(0.15)
                self.reply(b'{"repair_status":"SUGGESTION_VERIFIED","report":{"overall_status":"PASS"},'
                           b'"model_activity":{"attempted":1,"completed":1,"models":{"Qwen/Qwen3-8B":1}}}')
            finally:
                with mutex:
                    active -= 1

        def reply(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setitem(spark, "memory", lambda: {"unified_used_estimate_bytes": 420,
                                                "swap_used_bytes": 0, "gpu_reported_used_bytes": None})
    monkeypatch.setitem(spark, "model_process_memory", lambda identifier: 8192 if identifier == "model-container" else None)
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        root = f"http://127.0.0.1:{server.server_port}"
        try:
            report = spark["load_phase"](root + "/repair", [{"fixture": 1}], 2, 16, 5, root + "/metrics",
                                         model_container_id="model-container")
        finally:
            server.shutdown()
            worker.join()
    assert report["transport_failures"] == 0 and report["model_completions"] == 16
    assert report["active_kv_samples"] > 0
    assert report["sampled_peaks_bytes"]["gpu_model_process_used_bytes"] == 8192
    assert report["sampled_peaks_bytes"]["gpu_reported_used_bytes"] is None


def test_repair_post_does_not_follow_redirect(spark):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(303)
            self.send_header("Location", "/nonapproved")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            port = server.server_address[1]
            result = spark["request"](f"http://127.0.0.1:{port}/repair", {"case": "local control"}, 3)
            assert result["http_status"] == 303 and paths == ["/repair"]
        finally:
            server.shutdown()
            worker.join()

