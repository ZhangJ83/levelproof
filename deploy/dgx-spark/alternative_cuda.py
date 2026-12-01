"""Explicit non-DGX CUDA workload for the Spark benchmark CLI."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import subprocess
from urllib.parse import urljoin


def execute(args, ops):
    # The caller already resolved the endpoint and checked an explicit CUDA profile.
    field = subprocess.check_output(["nvidia-smi", "--query-gpu=name,driver_version,memory.total",
                                     "--format=csv,noheader,nounits"], text=True, timeout=8).strip()
    if not field:
        raise ValueError("alternative CUDA profile requires a real NVIDIA GPU")
    raw = args.repair_requests.read_bytes()
    cases, ids, custody = ops["load_requests"](raw, args.request_sha256)
    route = "/api/repair/confirmed"
    endpoint = args.endpoint or f"http://127.0.0.1:7860{route}"
    for url in (endpoint, args.health_url, args.metrics_url):
        ops["model_origin"](url)
    engine = args.alternative_engine
    model_name = "qwen3:8b" if engine == "ollama-4bit-local-proxy" else ops["EXPECTED_MODEL"]
    result = {"scope":"ALTERNATIVE_CUDA_HOST_ONLY", "hardware_profile":"alternative_cuda_host",
              "dgx_spark_verified":False, "engine":engine, "nvidia_smi":field,
              "endpoint":endpoint, "case_count":len(cases), "model":model_name,
              "time_utc":datetime.now(timezone.utc).isoformat(), "request_sha256":ops["sha256"](raw).hexdigest(),
              "status":"IN_PROGRESS","phases":[]}
    def save():
        args.out.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    save()
    container_id = None
    if engine == "sglang":
        first = ops["startup"](args.compose_file, args.health_url, args.cold_timeout, args.start_model)
        result["startup"] = first
        if first["state"] == "WAIT_TIMED_OUT":
            save()
            raise ValueError("SGLang did not become healthy")
        container_id = first["container"]["container_id"]
        result["app_binding"] = ops["verify_app_binding"](args.compose_file, container_id, endpoint)
    else:
        with ops["urlopen"](urljoin(args.health_url,"/api/ps"), timeout=5) as reply:
            process_models = json.load(reply)["models"]
        loaded = next((model for model in process_models if model["name"] == model_name), None)
        result["startup"]={"state":"ALREADY_LOADED" if loaded else "NOT_OBSERVED_COLD_START",
                           "cold_elapsed_ms":None, "ollama_model":loaded, "container_image":None,
                           "service_type":"native Ollama process"}
        with ops["urlopen"](urljoin(args.health_url,"/api/version"),timeout=5) as reply:
            result["ollama_version"] = json.load(reply)["version"]
    models = ops["model_catalog"](args.health_url)
    if model_name not in models["models"]:
        raise ValueError(f"Expected model is not in the configured local model catalog: {model_name}")
    result["model_catalog"] = models
    result["idle"] = ops["sample"](args.metrics_url, container_id)
    for concurrency in (1,4,8):
        phase=ops["load_phase"](endpoint,cases,concurrency,max(8,len(cases)),args.request_timeout,args.metrics_url,
                               task_ids=ids,model_container_id=container_id)
        result["phases"].append(phase)
        print(f"concurrency {concurrency}: {phase['request_count']} requests",flush=True)
        save()
    result["long_run"]=ops["load_phase"](endpoint,cases,4,args.alternative_long_count,args.request_timeout,
                                         args.metrics_url,task_ids=ids,model_container_id=container_id)
    print(f"long run: {args.alternative_long_count} requests",flush=True)
    if args.fault_endpoint:
        ops["model_origin"](args.fault_endpoint)
        fault=next((case for case in cases if case.get("level",{}).get("rules",{}).get("initial_energy")==1), cases[-1])
        row=ops["request"](args.fault_endpoint,fault,args.request_timeout)
        result["fault_503"]={"repair":row,"deterministic_verifier_preserved":row.get("repair_status")=="LLM_SERVICE_UNAVAILABLE"
                              and row.get("verifier_status") in ops["VERIFIER_STATUSES"]}
    phases=[*result["phases"],result["long_run"]]
    result["checks"]={"actual_model_in_each_phase":all(p["response_models"]=={model_name:p["model_completions"]}
                            and p["model_completions"]>0 for p in phases),
                      "no_failed_load_responses":all(not(p["transport_failures"] or p["invalid_repair_responses"]
                                                or p["model_unavailable_responses"]) for p in phases)}
    if args.fault_endpoint:
        result["checks"]["503_deterministic_fallback"]=result["fault_503"]["deterministic_verifier_preserved"]
    good=all(result["checks"].values())
    result["status"]="ALTERNATIVE_CUDA_EVIDENCE_COLLECTED" if good else "INCOMPLETE_ALTERNATIVE_EVIDENCE"
    save()
    return 0 if good else 3
