"""Exercise CI and the repair API against real local HTTP failure responses."""
from __future__ import annotations

import argparse
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter, sleep

from fastapi.testclient import TestClient

from adapters.godot.extractor import extract_scene
from app.server import app
from deploy.ci_check import load_contracts, write_json
from examples.signal_dispatch.verify import SCENE, SOURCE, change_case


class FaultHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, fault: str, receipt: Path, requests: list, **kwargs):
        self.fault = fault
        self.receipt = receipt
        self.requests = requests
        super().__init__(*args, **kwargs)

    def log_message(self, *_args):
        return

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        summary = json.loads(self.receipt.read_text(encoding="utf-8"))
        row = summary["contracts"][0]
        evidence = self.receipt.parent / row["evidence"]
        archived = json.loads(evidence.read_text(encoding="utf-8"))
        self.requests.append({
            "path": self.path, "verifier_at_request": row["verifier"],
            "runtime_at_request": archived["status"], "repair_at_request": row["repair"],
        })
        if self.fault == "timeout":
            sleep(2)
        try:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"Injected local service outage","type":"service_unavailable"}}')
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


def exercise(repo: Path, godot: Path, scratch: Path, fault: str, case: str, expected: str) -> dict:
    project = scratch / "project"
    shutil.copytree(SOURCE, project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    changed = change_case(project, case)
    trusted = (project / ".levelproof/runtime.sha256").read_text(encoding="utf-8").strip()
    destination = scratch / "evidence"
    seen = []
    handler = partial(FaultHandler, fault=fault, receipt=destination / "summary.json", requests=seen)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        options = {
            "LLM_API_KEY": "local-fault-fixture",
            "LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
            "LLM_MODEL": "fault-fixture",
            "LLM_TIMEOUT": "0.4",
        }
        try:
            started = perf_counter()
            result = subprocess.run([
                sys.executable, str(repo / "cli.py"), "ci-check", "--repo", str(project), "--project", ".",
                "--godot-bin", str(godot), "--changed-file", changed, "--out", str(destination), "--allow-repair",
                "--approved-script-sha256", trusted,
            ], cwd=repo, env=os.environ | options, capture_output=True, text=True, timeout=120, check=True)
            ci_seconds = perf_counter() - started
            summary = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
            row, = summary["contracts"]
            observation = json.loads((destination / row["evidence"]).read_text(encoding="utf-8"))
            assert row["verifier"] == expected and row["status"] == "PARITY_MATCH"
            kind = "DEADLOCK_BLOCKED" if case == "drained" else "BYPASS_COUNTEREXAMPLE"
            assert any(run["kind"] == kind and run["status"] == "PARITY_MATCH" for run in observation["replays"])
            expected_reason = "APITimeoutError" if fault == "timeout" else "InternalServerError"
            assert observation["repair"] == {"status": "LLM_SERVICE_UNAVAILABLE", "reason": expected_reason}
            assert seen == [{"path": "/v1/chat/completions", "verifier_at_request": expected,
                             "runtime_at_request": "PARITY_MATCH", "repair_at_request": "PENDING"}]

            level, _ = extract_scene(project, SCENE, approved_script_sha256=trusted)
            (contract, _), = load_contracts(project, project / ".levelproof/contracts")
            old = {key: os.environ.get(key) for key in options}
            os.environ.update(options)
            try:
                with TestClient(app) as client:
                    response = client.post("/api/repair", json={
                        "intent": contract.intent, "level": level.model_dump(mode="json"),
                        "predicates": [predicate.model_dump(mode="json") for predicate in contract.predicates],
                        "locked_fields": ["rules.initial_energy"],
                    })
                response.raise_for_status()
                api = response.json()
                assert api["repair_status"] == "LLM_SERVICE_UNAVAILABLE"
                assert api["report"]["overall_status"] == expected
                assert api["before"] == api["after"] and api["diff"] == []
                assert len(seen) == 2
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key)
                    else:
                        os.environ[key] = value
        finally:
            server.shutdown()
            worker.join()
    return {"fault_injected": fault, "case": case, "ci_exit_code": result.returncode,
            "ci_elapsed_seconds": round(ci_seconds, 3), "http_requests": seen,
            "observation": observation, "repair_api": {"http_status": response.status_code,
            "repair_status": api["repair_status"], "repro_bundle": api["report"]}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    repo = SOURCE.parents[1]
    results = []
    with TemporaryDirectory(prefix="levelproof-model-down-") as work:
        for fault in ("http_503", "timeout"):
            for case, expected in (("drained", "FAIL_DEADLOCK"), ("shortcut", "FAIL_INTENT")):
                result = exercise(repo, args.godot_bin.resolve(), Path(work) / f"{fault}-{case}", fault, case, expected)
                results.append(result)
                print(f"{fault} / {case}: {expected} / PARITY_MATCH", flush=True)
    write_json(args.out, {"scope": "local HTTP fault injection with real Godot exports and runtime traces",
                          "cases": results})


if __name__ == "__main__":
    main()

