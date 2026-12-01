"""Mechanism proxies on local reference builds. No commercial products are invoked."""
from __future__ import annotations

import argparse
from collections import Counter
from difflib import SequenceMatcher
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from statistics import mean
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZipFile

from adapters.godot.extractor import extract_scene
from adapters.godot.replay import _check_evidence
from adapters.godot.review import review_patch
from agent.repair_loop import candidate_repairs, route_diagnostics
from core.patcher import level_sha256
from core.schema import Level, Predicate
from core.verifier import verify_level

RUNNER = Path(__file__).resolve().parents[1] / "proxy_godot_runner.gd"


def load_json(bundle, member):
    return json.loads(bundle.read(member))


def check_trace(trace, level, predicates):
    route = [tuple(pos) for pos in trace["positions"]]
    for predicate in predicates:
        if predicate.type == "all_win_pass_zone":
            if not (set(route) & set(level.zones[predicate.zone])):
                return True
        if predicate.type == "ordered_pass" and predicate.quantifier == "all_winning":
            cursor = 0
            for pos in route:
                if cursor < len(predicate.sequence) and pos in level.zones[predicate.sequence[cursor]]:
                    cursor += 1
            if cursor < len(predicate.sequence):
                return True
    return False


def run_case(godot, limit, entry, builds, references):
    case = entry["scenario_id"]
    member = f"{case}/0"
    raw = builds.read(f"{member}/scenario.pck")
    if sha256(raw).hexdigest() != entry["build_sha256"]:
        raise ValueError(f"Registered PCK differs: {case}")
    reference = load_json(references, f"{case}.json")
    predicates = [Predicate.model_validate(item["predicate"]) for item in reference["report"]["predicate_results"]]
    with TemporaryDirectory(prefix="lp-proxy-") as temp:
        work = Path(temp)
        with ZipFile(BytesIO(builds.read(f"{member}/source.zip"))) as source:
            source.extractall(work / "source")
        project = next((work / "source").rglob("project.godot")).parent
        scene = "res://repair.tscn"
        level, _ = extract_scene(project, scene)
        if level_sha256(level) != entry["level_sha256"]:
            raise ValueError(f"Registered source level differs: {case}")
        pack = work / "fixture.pck"
        pack.write_bytes(raw)
        out = work / "observations.json"
        env = os.environ | {"APPDATA": temp} if os.name == "nt" else None
        cmd = [str(godot), "--headless", "--main-pack", str(pack), "--log-file", str(work / "godot.log"),
               "--script", str(RUNNER), "--", scene, str(out), str(limit), str(int(case[-8:], 16))]
        start = perf_counter()
        subprocess.run(cmd, check=True, capture_output=True, timeout=600, env=env)
        explorer_wall_ms = (perf_counter() - start) * 1000
        exploration = json.loads(out.read_text(encoding="utf-8"))
        first = next((trace for trace in exploration.pop("winning_traces") if check_trace(trace, level, predicates)), None)
        start = perf_counter()
        result = verify_level(level, predicates, max_nodes=limit)
        verifier_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        replays = _check_evidence(project, scene, godot, pack, level, result)
        replay_ms = (perf_counter() - start) * 1000
    focus = any(p.type in {"all_win_pass_zone", "ordered_pass"} for p in predicates)
    return {"scenario": case, "kind": entry["case_kind"], "focus": focus,
            "pck_sha256": entry["build_sha256"], "reference": entry["reference_verdict"],
            "explorer": {**exploration, "wall_ms": explorer_wall_ms, "first_confirmed_violation": first},
            "levelproof": {"verdict": result.overall_status, "decision_ms": verifier_ms, "replay_ms": replay_ms,
                           "expanded_nodes": result.search_budget["expanded_nodes"], "replays": replays}}


def metric(rows, detected, latency, discovery):
    positives = [row for row in rows if row["focus"] and row["reference"] == "FAIL_INTENT"]
    negatives = [row for row in rows if row["reference"] == "PASS"]
    hits = [row for row in positives if detected(row)]
    times = [latency(row) for row in hits]
    steps = [discovery(row) for row in hits]
    return {"focus_hits": len(hits), "focus_positives": len(positives),
            "by_focus_kind": {kind: {"positive": sum(row["kind"] == kind for row in positives),
                                     "hit": sum(row["kind"] == kind for row in hits)}
                              for kind in sorted({row["kind"] for row in positives})},
            "false_positives": sum(detected(row) for row in negatives), "benign": len(negatives),
            "mean_localization_ms": mean(times) if times else None,
            "mean_discovery_units": mean(steps) if steps else None}


def changed(before, after):
    return sum(max(j-i, v-u) for tag,i,j,u,v in SequenceMatcher(None,before,after,autojunk=False).get_opcodes() if tag!="equal")


def maintenance(directory):
    manifest = json.loads((directory / "manifest-v2.json").read_text(encoding="utf-8"))
    rows, previous = [], {}
    with (ZipFile(directory / "gamedriver-engine-port-control-v2.zip") as normalized,
          ZipFile(directory / "participants.zip") as participants,
          ZipFile(directory / "facilitator-v2.zip") as facilitator):
        for row in manifest["rows"]:
            case, revision = row["scenario_id"], row["revision"]
            local = load_json(normalized, f"cases/{case}-{revision}.json")
            if local["godot_pck_sha256"] != row["build_sha256"]:
                raise ValueError(f"Revision identity differs: {case}/{revision}")
            level = Level.model_validate(local["level"])
            intent = load_json(participants, f"{case}/{revision}/case.json")["intent"]
            expected = load_json(facilitator, f"{case}-{revision}.json")["report"]
            checks = [f"AssertEntityAt(HierarchyPath({item.id!r}), {item.x}, {item.y});"
                      for item in sorted(level.entities,key=lambda item:item.id)]
            checks += [f"AssertRouteProperty({key!r}, {value!r});" for key,value in sorted(level.rules.model_dump().items())]
            checks += [f"AssertZoneAt({zone!r}, {cell[0]}, {cell[1]});" for zone,cells in sorted(level.zones.items())
                       for cell in sorted(cells)]
            checks += [f"AssertRouteCell({tile.x}, {tile.y}, {tile.type!r}, {tile.move_cost!r}, {tile.allow_dir!r});"
                       for tile in sorted(level.tiles,key=lambda tile:(tile.y,tile.x))]
            contract = [intent, *(json.dumps(item["predicate"], sort_keys=True, ensure_ascii=False)
                                   for item in expected["predicate_results"])]
            old = previous.get(case)
            rows.append({"scenario":case,"revision":revision,"pck_sha256":row["build_sha256"],
                         "literal_snapshot_rewritten_lines":changed(old[0],checks) if old else 0,
                         "contract_rewritten_lines":changed(old[1],contract) if old else 0,
                         "expected_verdict":row["reference_verdict"]})
            previous[case] = checks, contract
    return {"scope":"generated literal snapshot assertions, no human effort measurement",
            "exclusions":"An authored script can query stable IDs or use data-driven assertions.",
            "scenarios":len(previous),"builds":len(rows),"transitions":sum(row["revision"]>0 for row in rows),
            "literal_rewritten_lines":sum(row["literal_snapshot_rewritten_lines"] for row in rows),
            "contract_rewritten_lines":sum(row["contract_rewritten_lines"] for row in rows),
            "literal_affected_cases":sum(row["literal_snapshot_rewritten_lines"]>0 for row in rows),
            "contract_affected_cases":sum(row["contract_rewritten_lines"]>0 for row in rows),"rows":rows}


def maintenance_review(directory, godot):
    case, revision = "amber-catwalk", 1
    with (ZipFile(directory / "participants.zip") as participants,
          ZipFile(directory / "facilitator-v2.zip") as facilitator,
          TemporaryDirectory(prefix="lp-maintenance-review-") as temp):
        member=f"{case}/{revision}"
        metadata=load_json(participants,f"{member}/case.json")
        original_pack=participants.read(f"{member}/scenario.pck")
        if sha256(original_pack).hexdigest()!=metadata["build_sha256"]:
            raise ValueError("Maintenance control PCK failed integrity check")
        bundle=load_json(facilitator,f"{case}-{revision}.json")["report"]
        predicates=[Predicate.model_validate(item["predicate"]) for item in bundle["predicate_results"]]
        with ZipFile(BytesIO(participants.read(f"{member}/source.zip"))) as source:
            source.extractall(temp)
        project=next(Path(temp).rglob("project.godot")).parent
        scene="res://levels/amber.tscn"
        level,identity=extract_scene(project,scene)
        candidates=candidate_repairs(level,predicates,route_diagnostics(level,predicates,35000),35000)
        if not candidates:
            return {"case":case,"revision":revision,"status":"NO_DETERMINISTIC_REVIEW_CANDIDATE"}
        patch = candidates[0][3].patch_applied
        review=review_patch(project,scene,godot,predicates,patch,identity["scene_sha256"],identity["rules_sha256"])
        return {"case":case,"revision":revision,"registered_original_pck_sha256":metadata["build_sha256"],**review}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--godot-bin",type=Path,required=True)
    p.add_argument("--budget",type=int,default=4096)
    p.add_argument("--commercial",type=Path,default=Path("docs/enterprise_evidence/commercial"))
    p.add_argument("--out",type=Path,required=True)
    args = p.parse_args()
    directory = args.commercial
    manifest = json.loads((directory / "manifest-v3.json").read_text(encoding="utf-8"))
    godot_version = subprocess.check_output([str(args.godot_bin), "--version"], text=True).strip()
    if godot_version != manifest["godot_version"]:
        raise ValueError(f"Unexpected engine version for the registered PCKs: {godot_version}")
    report = {"scope":"PROXY_BASELINE_ONLY", "godot_version":godot_version,
              "budget":{"explorer_move_attempts":args.budget,"levelproof_expanded_nodes":args.budget,
                        "note":"Same numerical cap; runtime move attempts and abstract expansions are different units."},
              "rows":[],"maintenance":maintenance(directory),"status":"IN_PROGRESS"}
    def save():
        args.out.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    save()
    with ZipFile(directory / "participants-v3.zip") as builds, ZipFile(directory / "facilitator-v3.zip") as references:
        for entry in manifest["rows"]:
            report["rows"].append(run_case(args.godot_bin,args.budget,entry,builds,references))
            save()
    rows = report["rows"]
    report["verdict_counts"] = dict(Counter(row["reference"] for row in rows))
    report["explorer"] = metric(rows, lambda row: bool(row["explorer"]["first_confirmed_violation"]),
                               lambda row: row["explorer"]["first_confirmed_violation"]["elapsed_ms"],
                               lambda row: row["explorer"]["first_confirmed_violation"]["attempted_moves"])
    report["levelproof"] = metric(rows, lambda row: row["levelproof"]["verdict"] in {"FAIL_INTENT","FAIL_DEADLOCK"},
                                 lambda row: row["levelproof"]["decision_ms"],
                                 lambda row: row["levelproof"]["expanded_nodes"])
    report["maintenance"]["review_example"] = maintenance_review(directory,args.godot_bin)
    report["status"] = "MEASURED_LOCAL"
    save()


if __name__ == "__main__":
    main()
