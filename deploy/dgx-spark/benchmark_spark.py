"""Record LevelProof load, container startup, and long-run evidence on DGX Spark."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
import re
from statistics import median
import subprocess
from threading import Event, Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


EXPECTED_MODEL = "Qwen/Qwen3-8B"
GPU_MEMORY_FIELDS = ("gpu_model_process_used_bytes", "gpu_reported_used_bytes")
METRICS = {"num_running_reqs", "num_queue_reqs", "num_used_tokens", "kv_used_tokens",
           "kv_available_tokens", "kv_evictable_tokens"}
OOM = re.compile(r"out of memory|outofmemoryerror|oom[-_ ]kill|cuda_error_out_of_memory", re.IGNORECASE)
VERIFIER_STATUSES = {"PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET",
                     "FAIL_PATCH_INVALID", "UNKNOWN"}
EXPECTED_REPAIR = {"SUGGESTION_VERIFIED", "NOT_NEEDED", "NO_VERIFIED_REPAIR", "LLM_SERVICE_UNAVAILABLE"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Benchmark requests and metrics are local. Do not follow redirects or inherit a proxy.
urlopen = build_opener(ProxyHandler({}), NoRedirect()).open


def hardware() -> dict:
    chip = Path("/proc/device-tree/model")
    name = chip.read_bytes().strip(b"\0").decode("utf-8", errors="replace") if chip.is_file() else ""
    return {"machine": platform.machine(), "system": platform.system(), "device_tree_model": name}


def memory() -> dict:
    fields = {}
    linux_memory = Path("/proc/meminfo")
    for line in linux_memory.read_text(encoding="utf-8").splitlines() if linux_memory.is_file() else ():
        name, value = line.split(":", 1)
        if name in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
            fields[name] = int(value.split()[0]) * 1024
    sample = {"unified_used_estimate_bytes": fields["MemTotal"] - fields["MemAvailable"] if fields else None,
              "unified_total_bytes": fields.get("MemTotal"),
              "swap_used_bytes": fields["SwapTotal"] - fields["SwapFree"] if fields else None}
    try:
        values = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=2, check=True).stdout.splitlines()
        sample["gpu_reported_used_bytes"] = sum(int(value) for value in values) * 1024**2 if values else None
    except (OSError, ValueError, subprocess.SubprocessError):
        sample["gpu_reported_used_bytes"] = None
    return sample


def model_process_memory(container_id: str) -> int | None:
    """Measure the memory attributed to the model container's host PIDs."""
    try:
        listing = subprocess.run(["docker", "top", container_id, "-eo", "pid"], capture_output=True,
                                 text=True, timeout=2, check=True).stdout.splitlines()
        pids = {int(line.strip()) for line in listing[1:] if line.strip()}
        apps = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory",
                               "--format=csv,noheader,nounits"], capture_output=True, text=True,
                              timeout=2, check=True).stdout.splitlines()
        values = []
        for line in apps:
            pid, separator, used = line.partition(",")
            if separator and pid.strip().isdigit() and int(pid) in pids:
                values.append(int(used.strip()))
        return sum(values) * 1024**2 if values and all(value >= 0 for value in values) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def request(url: str, body: dict | None, timeout: float) -> dict:
    start = monotonic()
    payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    try:
        with urlopen(Request(url, data=payload, headers={"Content-Type": "application/json"}), timeout=timeout) as response:
            response_body = response.read()
            status = response.status
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        return {"latency_ms": (monotonic() - start) * 1000, "http_status": getattr(error, "code", None),
                "transport_error": type(error).__name__}
    try:
        result = json.loads(response_body)
    except (UnicodeError, ValueError):
        result = None
    result = result if isinstance(result, dict) else {}
    report = result.get("report")
    activity = result.get("model_activity")
    activity = activity if isinstance(activity, dict) else {}
    attempted, completed = activity.get("attempted"), activity.get("completed")
    completions = completed if type(attempted) is int and type(completed) is int and 0 <= completed <= attempted else None
    models = activity.get("models")
    if (completions is None or not isinstance(models, dict)
            or any(not model.strip() or type(count) is not int or count <= 0 for model, count in models.items())
            or sum(models.values()) > completions):
        models = {}
    repair_status = result.get("repair_status")
    verifier_status = report.get("overall_status") if isinstance(report, dict) else None
    return {"latency_ms": (monotonic() - start) * 1000, "http_status": status,
            "repair_status": repair_status if isinstance(repair_status, str) else None,
            "model_completions": completions, "response_models": models,
            "verifier_status": verifier_status if isinstance(verifier_status, str) else None}


def model_catalog(health_url: str) -> dict:
    url = urljoin(health_url, "/v1/models")
    try:
        with urlopen(url, timeout=5) as response:
            data = json.load(response)
    except (OSError, UnicodeError, ValueError) as error:
        return {"models": [], "error": type(error).__name__}
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return {"models": [], "error": "InvalidModelCatalog"}
    return {"models": sorted({row["id"] for row in rows
                              if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip()})}


def scheduler_metrics(url: str) -> dict:
    """Collect SGLang scheduler gauges without retaining labels or request data."""
    try:
        with urlopen(url, timeout=2) as response:
            text = response.read().decode("utf-8")
    except (OSError, UnicodeError):
        return {}
    gauges = {}
    for line in text.splitlines():
        if not line.startswith("sglang:") or len(parts := line.rsplit(maxsplit=1)) != 2:
            continue
        key = parts[0].split("{", 1)[0].removeprefix("sglang:")
        if key not in METRICS:
            continue
        try:
            value = float(parts[1])
        except ValueError:
            continue
        if math.isfinite(value) and value >= 0:
            gauges[key] = max(gauges.get(key, value), value)
    return gauges


def sample(metrics_url: str, model_container_id: str | None = None) -> dict:
    reading = memory()
    tick = monotonic()
    return {"tick": tick, **reading, "scheduler": scheduler_metrics(metrics_url),
            "gpu_model_process_used_bytes": model_process_memory(model_container_id) if model_container_id else None}


def monitor(samples: list[dict], stop: Event, metrics_url: str, model_container_id: str | None) -> None:
    while not stop.is_set():
        samples.append(sample(metrics_url, model_container_id))
        stop.wait(0.5)


def load_phase(url: str, cases: list[dict], concurrency: int, count: int, timeout: int, metrics_url: str,
               *, task_ids: list[str] | None = None, model_container_id: str | None = None) -> dict:
    samples = [sample(metrics_url, model_container_id)]
    stop = Event()
    sampler = Thread(target=monitor, args=(samples, stop, metrics_url, model_container_id), daemon=True)
    started = monotonic()
    sampler.start()
    try:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            rows = list(executor.map(lambda index: request(url, cases[index % len(cases)], timeout), range(count)))
    finally:
        ended = monotonic()
        stop.set()
        sampler.join()
        samples.append(sample(metrics_url, model_container_id))
    elapsed = (ended - started) * 1000
    if task_ids is not None:
        for index, row in enumerate(rows):
            row["task_id"] = task_ids[index % len(task_ids)]
    times = sorted(row["latency_ms"] for row in rows)
    load_samples = [row for row in samples if started <= row["tick"] <= ended]
    peaks = {field: max((row[field] for row in load_samples if row[field] is not None), default=None)
             for field in ("unified_used_estimate_bytes", *GPU_MEMORY_FIELDS, "swap_used_bytes")}
    active_kv_samples = sum(
        row["scheduler"].get("num_running_reqs", 0) > 0 and row["scheduler"].get("kv_used_tokens", 0) > 0
        for row in load_samples
    )
    response_models = Counter()
    for row in rows:
        response_models.update(row.get("response_models", {}))
    return {"concurrency": concurrency, "request_count": len(rows),
            "response_models": dict(response_models), "active_kv_samples": active_kv_samples,
            "transport_failures": sum(row["http_status"] != 200 for row in rows),
            "invalid_repair_responses": sum(row["http_status"] == 200 and
                                            (row.get("repair_status") not in EXPECTED_REPAIR
                                             or row.get("verifier_status") not in VERIFIER_STATUSES)
                                            for row in rows),
            "verified_repairs": sum(row.get("repair_status") == "SUGGESTION_VERIFIED" for row in rows),
            "model_unavailable_responses": sum(row.get("repair_status") == "LLM_SERVICE_UNAVAILABLE" for row in rows),
            "model_completions": sum(row.get("model_completions") or 0 for row in rows),
            "responses_without_model_evidence": sum(
                (row.get("repair_status") in {"SUGGESTION_VERIFIED", "NO_VERIFIED_REPAIR"}
                 and not row.get("model_completions"))
                or (row.get("repair_status") == "NOT_NEEDED" and row.get("model_completions") != 0)
                for row in rows
            ),
            "phase_ms": elapsed, "p50_ms": median(times), "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
            "sampled_peaks_bytes": peaks, "memory_samples": samples, "requests": rows}


def compose(*arguments: str, file: Path) -> list[str]:
    return ["docker", "compose", "--file", str(file), *arguments]


def container(file: Path) -> dict | None:
    identifier = subprocess.run(compose("ps", "--all", "--quiet", "model", file=file), capture_output=True,
                                text=True, check=True, timeout=15).stdout.strip()
    if not identifier:
        return None
    fields = subprocess.run(["docker", "inspect", "--format",
                             '{{.Id}} {{.Image}} {{.State.StartedAt}} {{.State.Running}} {{.State.OOMKilled}} '
                             '{{.RestartCount}} {{json (index .NetworkSettings.Ports "30000/tcp")}}',
                             identifier], capture_output=True, text=True, check=True, timeout=15).stdout.split(maxsplit=6)
    return {"container_id": fields[0], "image_id": fields[1], "started_at": fields[2],
            "running": fields[3] == "true", "oom_killed": fields[4] == "true", "restart_count": int(fields[5]),
            "published_model_ports": json.loads(fields[6]) or []}


def model_origin(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username is not None or parsed.port is None):
        raise ValueError("Model telemetry must use a published HTTP loopback address and port")
    return parsed.hostname, parsed.port


def verify_model_binding(snapshot: dict | None, origin: tuple[str, int]) -> None:
    if not snapshot or not snapshot["running"]:
        raise ValueError("The specified model container is not running")
    host, port = origin
    if not any(binding["HostIp"] == host and binding["HostPort"] == str(port)
               for binding in snapshot["published_model_ports"]):
        raise ValueError("Telemetry address is not a published port of the specified model container")


def verify_app_binding(file: Path, model_container_id: str, endpoint: str) -> dict:
    """Bind sealed HTTP traffic to the running Compose app and its actual model address."""
    host, port = model_origin(endpoint)
    app_id = subprocess.run(compose("ps", "--quiet", "app", file=file), capture_output=True,
                            text=True, check=True, timeout=15).stdout.strip()
    if not app_id:
        raise ValueError("The Compose app is not running")
    inspected = subprocess.run(["docker", "inspect", app_id, model_container_id], capture_output=True,
                               text=True, check=True, timeout=15)
    app, model = json.loads(inspected.stdout)
    bindings = app["NetworkSettings"]["Ports"].get("7860/tcp") or []
    if not app["State"]["Running"] or not any(
        row["HostIp"] == host and row["HostPort"] == str(port) for row in bindings
    ):
        raise ValueError("Repair endpoint is not published by the specified Compose app")
    settings = dict(value.split("=", 1) for value in app["Config"]["Env"]
                    if value.startswith(("LLM_BASE_URL=", "LLM_MODEL=")))
    if settings.get("LLM_BASE_URL") != "http://model:30000/v1" or settings.get("LLM_MODEL") != EXPECTED_MODEL:
        raise ValueError("The Compose app does not use the selected SGLang model service")
    app_networks = app["NetworkSettings"]["Networks"]
    model_networks = model["NetworkSettings"]["Networks"]
    shared_addresses = {
        network[key] for name, network in model_networks.items()
        if name in app_networks and network["NetworkID"] == app_networks[name]["NetworkID"]
        for key in ("IPAddress", "GlobalIPv6Address") if network.get(key)
    }
    lookup = subprocess.run(["docker", "exec", app_id, "python3", "-c",
                             "import json,socket; print(json.dumps(sorted({r[4][0] for r in socket.getaddrinfo('model',30000)})))"],
                            capture_output=True, text=True, check=True, timeout=10)
    resolved = set(json.loads(lookup.stdout))
    if not resolved or not resolved <= shared_addresses:
        raise ValueError("The app resolves model to an address outside the measured model container")
    return {"app_container_id": app["Id"], "app_image_id": app["Image"],
            "app_started_at": app["State"]["StartedAt"], "app_restart_count": app["RestartCount"],
            "repair_endpoint": endpoint, "model_container_id": model["Id"],
            "model_resolved_addresses": sorted(resolved)}


def startup(file: Path, health_url: str, timeout: int, start_model: bool) -> dict:
    origin = model_origin(health_url)
    previous = container(file)
    if previous and previous["running"]:
        verify_model_binding(previous, origin)
    if request(health_url, None, 3)["http_status"] == 200:
        verify_model_binding(previous, origin)
        return {"state": "ALREADY_HEALTHY", "elapsed_ms": None, "container_to_ready_ms": None, "container": previous}
    started = monotonic()
    launched = start_model and (not previous or not previous["running"])
    launch_utc = datetime.now(timezone.utc)
    launched_snapshot = None
    if launched:
        subprocess.run(compose("up", "--detach", "--no-deps", "model", file=file),
                       capture_output=True, check=True, timeout=timeout)
        launched_snapshot = container(file)
        verify_model_binding(launched_snapshot, origin)
    deadline = started + timeout
    while (remaining := deadline - monotonic()) > 0:
        if request(health_url, None, min(3, remaining))["http_status"] == 200:
            ready_utc = datetime.now(timezone.utc)
            elapsed_ms = (monotonic() - started) * 1000
            observed = container(file)
            verify_model_binding(observed, origin)
            container_to_ready_ms = None
            if launched_snapshot:
                if any(launched_snapshot[key] != observed[key] for key in ("container_id", "started_at", "restart_count")):
                    raise ValueError("Model container restarted before it reported ready")
                container_started = datetime.fromisoformat(observed["started_at"])
                if not launch_utc <= container_started <= ready_utc:
                    raise ValueError("Container start timestamp is outside the measured launch window")
                container_to_ready_ms = (ready_utc - container_started).total_seconds() * 1000
            return {"state": "STARTED_TO_HEALTHY" if launched else "READY_AFTER_OBSERVATION",
                    "elapsed_ms": elapsed_ms, "container_to_ready_ms": container_to_ready_ms,
                    "ready_time_utc": ready_utc.isoformat(), "container": observed}
        sleep(min(1, max(0, deadline - monotonic())))
    return {"state": "WAIT_TIMED_OUT", "elapsed_ms": None, "container_to_ready_ms": None, "container": container(file)}


def idle_window(metrics_url: str, timeout: float = 30, *, model_container_id: str | None = None) -> list[dict]:
    started = monotonic()
    samples = []
    while monotonic() - started < timeout and len(samples) < 3:
        row = sample(metrics_url, model_container_id)
        gauges = row["scheduler"]
        if gauges.get("num_running_reqs") == 0 and gauges.get("num_queue_reqs") == 0 and "kv_used_tokens" in gauges:
            samples.append(row)
        else:
            samples.clear()
        sleep(0.5)
    return samples


def long_run_findings(before: list[dict], after: list[dict], logs: dict, start: dict, end: dict | None) -> dict:
    unchanged = bool(end and end["running"] and all(start[key] == end[key]
                     for key in ("container_id", "started_at", "restart_count")))
    if (end and end["oom_killed"]) or logs.get("oom_lines"):
        oom_status = "OOM_OBSERVED"
    elif not end or logs.get("oom_lines") is None:
        oom_status = "INSUFFICIENT_EVIDENCE"
    else:
        oom_status = "NO_OOM_OBSERVED" if unchanged else "INSUFFICIENT_EVIDENCE"
    if not unchanged or len(before) != 3 or len(after) != 3:
        kv_status = "INSUFFICIENT_EVIDENCE"
        retained = None
    else:
        retained = max(row["scheduler"]["kv_used_tokens"] for row in after)
        old = max(row["scheduler"]["kv_used_tokens"] for row in before)
        kv_status = "NO_ACTIVE_KV_AT_IDLE" if old == retained == 0 else "ACTIVE_KV_REMAINS_AT_IDLE"
    return {"container_unchanged": unchanged, "oom_status": oom_status, "idle_active_kv_status": kv_status,
            "post_idle_active_kv_tokens": retained}


def collect_logs(file: Path, started_at: str) -> dict:
    try:
        process = subprocess.run(compose("logs", "--no-color", "--since", started_at, "model", file=file),
                                 capture_output=True, timeout=45, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"oom_lines": None, "logs_sha256": None}
    raw = process.stdout + process.stderr
    if process.returncode or not raw.strip():
        return {"oom_lines": None, "logs_sha256": None}
    return {"oom_lines": sum(bool(OOM.search(line)) for line in raw.decode(errors="replace").splitlines()),
            "logs_sha256": sha256(raw).hexdigest(), "log_bytes": len(raw)}


def load_requests(raw: bytes, expected_sha256: str | None) -> tuple[list[dict], list[str] | None, dict | None]:
    if expected_sha256 and sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("The request corpus differs from the registered SHA-256")
    payload = json.loads(raw)
    task_ids = audit = None
    if isinstance(payload, dict) and payload.get("scope") == "sealed_holdout":
        if not expected_sha256:
            raise ValueError("The sealed request export requires its independently recorded SHA-256")
        tasks = payload.get("tasks")
        audit = payload.get("custody_audit")
        if not isinstance(audit, dict) or any(
            not isinstance(audit.get(key), str) or not re.fullmatch("[0-9a-f]{64}", audit[key])
            for key in ("holdout_sha256", "seal_sha256")
        ):
            raise ValueError("The sealed export needs its holdout and custody seal hashes")
        if not isinstance(tasks, list) or len(tasks) != 80 or not all(
            isinstance(row, dict) and isinstance(row.get("task_id"), str) and row["task_id"].strip()
            and "request" in row for row in tasks
        ):
            raise ValueError("The sealed export must contain eighty identified tasks")
        task_ids = [row["task_id"] for row in tasks]
        if len(set(task_ids)) != len(task_ids):
            raise ValueError("The sealed export contains duplicate task IDs")
        payload = [row["request"] for row in tasks]
    if not isinstance(payload, list) or not payload or not all(isinstance(case, dict) and case for case in payload):
        raise ValueError("Provide nonempty repair requests")
    return payload, task_ids, audit


def acceptance_checks(result: dict) -> dict[str, bool]:
    phases = [*result["phases"], result["long_run"]]
    evidence = result["long_run_evidence"]
    return {
        "sealed_corpus": result["input_scope"] == "sealed_holdout_export",
        "cold_start": result["cold_start_verified"],
        **({"app_model_binding": result.get("app_model_binding_verified") is True}
           if result["input_scope"] == "sealed_holdout_export" else {}),
        "request_validity": all(not (row["transport_failures"] or row["invalid_repair_responses"]
                                     or row["model_unavailable_responses"]) for row in phases),
        "model_activity": all(row["model_completions"] > 0 and not row["responses_without_model_evidence"]
                              for row in phases),
        "model_identity": EXPECTED_MODEL in result.get("model_catalog", {}).get("models", []) and all(
            row["model_completions"] > 0
            and row.get("response_models") == {EXPECTED_MODEL: row["model_completions"]}
            for row in phases
        ),
        "memory_samples": result["idle"]["unified_used_estimate_bytes"] is not None and all(
            row["sampled_peaks_bytes"]["unified_used_estimate_bytes"] is not None for row in phases
        ),
        "gpu_memory_samples": any(
            all((row.get(field) or 0) > 0 for row in [result["idle"], *(row["sampled_peaks_bytes"] for row in phases)])
            for field in GPU_MEMORY_FIELDS
        ),
        "active_kv_under_load": result["long_run"].get("active_kv_samples", 0) > 0,
        "no_oom_observed": evidence["oom_status"] == "NO_OOM_OBSERVED",
        "idle_active_kv": evidence["idle_active_kv_status"] == "NO_ACTIVE_KV_AT_IDLE",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair-requests", type=Path, required=True)
    parser.add_argument("--endpoint", help="Override the default local repair endpoint")
    parser.add_argument("--request-sha256", help="Independently recorded request export SHA-256")
    parser.add_argument("--health-url", default="http://127.0.0.1:30000/health")
    parser.add_argument("--metrics-url", default="http://127.0.0.1:30000/metrics")
    parser.add_argument("--compose-file", type=Path, default=Path("compose.spark.yaml"))
    parser.add_argument("--start-model", action="store_true", help="Start the stopped model without restarting a running one")
    parser.add_argument("--cold-timeout", type=int, default=1200)
    parser.add_argument("--request-timeout", type=int, default=180)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--hardware-profile", choices=("dgx_spark", "alternative_cuda_host"), default="dgx_spark")
    parser.add_argument("--alternative-engine", choices=("ollama-4bit-local-proxy", "sglang"),
                        default="ollama-4bit-local-proxy")
    parser.add_argument("--alternative-long-count", type=int, choices=range(100,201), default=200, metavar="100..200")
    parser.add_argument("--fault-endpoint", help="Second local LevelProof instance wired to an actual 503 control")
    args = parser.parse_args()
    if args.hardware_profile == "alternative_cuda_host":
        from alternative_cuda import execute
        try:
            raise SystemExit(execute(args,globals()))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            parser.exit(3, f"Alternative CUDA test did not complete: {error}\n")
    machine = hardware()
    if (machine["system"] != "Linux" or machine["machine"] not in {"aarch64", "arm64"}
            or "DGX Spark" not in machine["device_tree_model"]):
        parser.exit(2, "Refusing to label results as DGX Spark: device-tree model does not identify an NVIDIA DGX Spark.\n")
    if min(args.cold_timeout, args.request_timeout) <= 0 or not args.compose_file.is_file():
        parser.error("Use positive timeouts and an existing Compose file")
    machine["nvidia"] = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                                       capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    raw = args.repair_requests.read_bytes()
    try:
        cases, task_ids, custody = load_requests(raw, args.request_sha256)
    except ValueError as error:
        parser.error(str(error))
    route = "/api/repair/confirmed" if custody else "/api/repair"
    endpoint = args.endpoint or "http://127.0.0.1:7860" + route
    if custody and urlsplit(endpoint).path != route:
        parser.error("A sealed holdout requires the confirmed-contract repair endpoint")

    def save():
        args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    started = datetime.now(timezone.utc).isoformat()
    result = {"time_utc": started, "hardware_profile": "dgx_spark", "dgx_spark_verified": True, "machine": machine, "request_corpus_sha256": sha256(raw).hexdigest(),
              "corpus_size": len(cases), "input_scope": "sealed_holdout_export" if custody else "provided_requests",
              "custody_audit": custody, "expected_model": EXPECTED_MODEL,
              "phases": [], "status": "IN_PROGRESS"}
    save()
    try:
        if model_origin(args.health_url) != model_origin(args.metrics_url):
            raise ValueError("Model health and metrics must use the same published origin")
        result["cold_start_observation"] = startup(args.compose_file, args.health_url, args.cold_timeout, args.start_model)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result.update(status="MODEL_START_ERROR", diagnostic=type(error).__name__)
        if isinstance(error, ValueError):
            result["reason"] = str(error)
        save()
        raise SystemExit(3) from error
    if result["cold_start_observation"]["state"] == "WAIT_TIMED_OUT":
        result["status"] = "MODEL_NOT_READY"
        save()
        raise SystemExit(3)
    result["cold_start_verified"] = result["cold_start_observation"]["state"] == "STARTED_TO_HEALTHY"
    result["model_catalog"] = model_catalog(args.health_url)
    if EXPECTED_MODEL not in result["model_catalog"]["models"]:
        result["status"] = "MODEL_IDENTITY_UNVERIFIED"
        save()
        raise SystemExit(3)
    first_container = result["cold_start_observation"]["container"]
    model_container_id = first_container["container_id"]
    if custody:
        try:
            result["app_binding_start"] = verify_app_binding(args.compose_file, model_container_id, endpoint)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result.update(status="APP_MODEL_BINDING_ERROR", reason=str(error))
            save()
            raise SystemExit(3) from error
    result["idle"] = sample(args.metrics_url, model_container_id)
    save()
    for concurrency in (1, 4, 8, 16):
        result["phases"].append(load_phase(endpoint, cases, concurrency, max(16, len(cases)),
                                           args.request_timeout, args.metrics_url, task_ids=task_ids,
                                           model_container_id=model_container_id))
        save()
    result["pre_long_idle"] = idle_window(args.metrics_url, model_container_id=model_container_id)
    result["long_run"] = load_phase(endpoint, cases, 8, 200, args.request_timeout, args.metrics_url,
                                    task_ids=task_ids, model_container_id=model_container_id)
    save()
    result["post_long_idle"] = idle_window(args.metrics_url, model_container_id=model_container_id)
    result["final_container"] = container(args.compose_file)
    if custody:
        try:
            result["app_binding_end"] = verify_app_binding(args.compose_file, model_container_id, endpoint)
            result["app_model_binding_verified"] = result["app_binding_start"] == result["app_binding_end"]
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result["app_model_binding_verified"] = False
            result["app_model_binding_error"] = str(error)
    logs = collect_logs(args.compose_file, started)
    result["model_log_receipt"] = logs
    result["long_run_evidence"] = long_run_findings(result["pre_long_idle"], result["post_long_idle"],
                                                   logs, first_container, result["final_container"])
    result["acceptance_checks"] = acceptance_checks(result)
    verified = all(check for name, check in result["acceptance_checks"].items()
                   if custody or name not in {"sealed_corpus", "cold_start"})
    result["status"] = "LOAD_AND_LONG_RUN_EVIDENCE_COLLECTED" if verified else "INCOMPLETE_OR_FAILED_EVIDENCE"
    save()
    if not verified:
        raise SystemExit(3)


if __name__ == "__main__":
    main()

