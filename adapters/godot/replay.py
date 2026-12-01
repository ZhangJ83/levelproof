from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import shutil
from tempfile import TemporaryDirectory

from adapters.godot.extractor import LEGACY_RUNTIME_PROFILES, extract_scene, file_hash
from adapters.godot.parity_checker import TRIGGER_TRACE_PROTOCOL, expected_trace, first_divergence
from core.schema import Level, Predicate, ReproBundle
from core.verifier import verify_level

RUNNER = Path(__file__).resolve().parents[2] / "addons/levelproof_runner/runner.gd"


def replay_scene(project: Path, scene: str, godot: Path, actions: list[str], *, pack: Path | None = None,
                 approved_script_sha256: str | None = None, screenshots: Path | None = None) -> list[dict]:
    level, _ = extract_scene(project, scene, approved_script_sha256=approved_script_sha256)
    with TemporaryDirectory(prefix="levelproof-godot-") as directory:
        work = Path(directory)
        request = work / "request.json"
        trace = work / "trace.jsonl"
        request.write_text(json.dumps({"scene": scene, "level_id": level.level_id, "actions": actions}), encoding="utf-8")
        # Keep editor/user-data writes local even under Windows restricted runners.
        env = os.environ | {"APPDATA": directory} if os.name == "nt" else None
        source = ["--main-pack", str(pack.resolve())] if pack else ["--path", str(project.resolve())]
        display = ["--headless"] if screenshots is None else ["--resolution", "960x640"]
        command = [str(godot.resolve()), *display, *source, "--log-file",
                   str(work / "godot.log"), "--script", str(RUNNER), "--",
                   f"--lp-repro={request}", f"--lp-trace-out={trace}"]
        if screenshots is not None:
            command.append(f"--lp-screenshots={screenshots.resolve()}")
        completed = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=25, env=env, check=False)
        if completed.returncode or not trace.exists():
            raise RuntimeError(f"Godot replay failed: {completed.stderr.strip() or completed.stdout.strip()}")
        return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]


def _export_pack(project: Path, godot: Path, work: Path) -> Path:
    pack = work / "validation.pck"
    env = os.environ | {"APPDATA": str(work)} if os.name == "nt" else None
    command = [str(godot.resolve()), "--headless", "--path", str(project), "--log-file", str(work / "export.log"),
               "--export-pack", "Windows Desktop", str(pack)]
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60, env=env, check=False)
    if result.returncode or not pack.is_file():
        raise RuntimeError("Godot export-pack failed: " + (result.stderr.strip() or result.stdout[-1600:]))
    return pack


def check_scene(project: Path, scene: str, godot: Path, predicates: list[Predicate], *,
                approved_script_sha256: str | None = None, capture_dir: Path | None = None) -> dict:
    with TemporaryDirectory(prefix="levelproof-build-") as directory:
        work = Path(directory)
        exported_project = work / "project"
        shutil.copytree(project, exported_project, ignore=shutil.ignore_patterns(".godot", ".git"))
        level, identity = extract_scene(exported_project, scene, approved_script_sha256=approved_script_sha256)
        pack = _export_pack(exported_project, godot, work)
        version = subprocess.run([str(godot.resolve()), "--version"], capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=10).stdout.strip()
        identity["build_pack_sha256"] = file_hash(pack)
        identity["runner_sha256"] = file_hash(RUNNER)
        build_id = f"godot-pck:{version}:{identity['build_pack_sha256']}"
        report = verify_level(level, predicates, build_id=build_id)
        checks = _check_evidence(exported_project, scene, godot, pack, level, report,
                                 approved_script_sha256=approved_script_sha256)
        capture = None
        if capture_dir is not None:
            capture = _capture_replay(exported_project, scene, godot, pack, checks, work / "frames", capture_dir,
                                      approved_script_sha256=approved_script_sha256)
    status = "NO_REPLAY_EVIDENCE" if not checks else (
        "PARITY_MISMATCH" if any(item["mismatch"] for item in checks) else "PARITY_MATCH"
    )
    result = {"status": status, "scope": "Godot Desktop exported PCK on the official Godot runtime",
              "identity": identity, "repro_bundle": report.model_dump(mode="json"), "replays": checks}
    if capture is not None:
        result["capture"] = capture
    return result


def _capture_replay(project: Path, scene: str, godot: Path, pack: Path, checks: list[dict],
                    temporary: Path, destination: Path, *, approved_script_sha256: str | None = None) -> dict:
    priority = {"DEADLOCK_BLOCKED": 0, "BYPASS_COUNTEREXAMPLE": 0, "WIN_WITNESS": 1}
    verified = [row for row in checks if row["status"] == "PARITY_MATCH"]
    if not verified:
        return {"status": "NO_VERIFIED_TRACE"}
    selected = min(verified, key=lambda row: priority.get(row["kind"], 2))
    expected = selected["runtime_trace"]
    actions = [step["action"] for step in expected[1:]]
    try:
        rendered = replay_scene(project, scene, godot, actions, pack=pack,
                                approved_script_sha256=approved_script_sha256, screenshots=temporary)
        mismatch = first_divergence(expected, rendered)
        if mismatch:
            return {"status": "CAPTURE_TRACE_MISMATCH", "first_mismatch": mismatch}
        files = []
        for name, step in (("initial.png", 0), ("final.png", selected["steps"])):
            file = temporary / name
            with file.open("rb") as stream:
                if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                    return {"status": "CAPTURE_INVALID_IMAGE"}
            files.append({"name": name, "step": step, "sha256": file_hash(file)})
        shutil.copytree(temporary, destination)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return {"status": "CAPTURE_UNAVAILABLE", "diagnostic": type(error).__name__}
    return {"status": "CAPTURE_MATCH", "kind": selected["kind"], "predicate": selected["predicate"],
            "steps": selected["steps"], "files": files, "build_pack_sha256": file_hash(pack)}



def _check_evidence(project: Path, scene: str, godot: Path, pack: Path, level: Level, report: ReproBundle, *,
                    approved_script_sha256: str | None = None) -> list[dict]:
    _, identity = extract_scene(project, scene, approved_script_sha256=approved_script_sha256)
    include_triggers = identity["runtime_profile_sha256"] not in LEGACY_RUNTIME_PROFILES
    protocol = TRIGGER_TRACE_PROTOCOL if include_triggers else "state-only"
    checks = []
    for verdict in report.predicate_results:
        traces = []
        if verdict.evidence_kind == "WIN_WITNESS" or verdict.witness_actions:
            traces.append((verdict.evidence_kind if verdict.evidence_kind == "WIN_WITNESS" else "PRIMARY_TRACE",
                           verdict.witness_actions))
        if verdict.terminal_failure_event:
            traces.append(("DEADLOCK_BLOCKED", [*verdict.witness_actions, verdict.terminal_failure_event.attempted_action]))
        if verdict.evidence_kind == "BYPASS_COUNTEREXAMPLE":
            traces.append(("BYPASS_COUNTEREXAMPLE", verdict.escape_actions))
        if verdict.secondary_coords:
            traces.append(("SECONDARY_WITNESS", verdict.secondary_actions))
        for kind, actions in traces:
            expected = expected_trace(level, actions, include_triggers=include_triggers)
            actual = replay_scene(project, scene, godot, actions, pack=pack, approved_script_sha256=approved_script_sha256)
            mismatch = first_divergence(expected, actual)
            checks.append({"predicate": verdict.predicate.type, "kind": kind, "steps": len(actions),
                           "status": "PARITY_MISMATCH" if mismatch else "PARITY_MATCH", "mismatch": mismatch,
                           "runtime_trace": actual, "trace_protocol": protocol})
    return checks
