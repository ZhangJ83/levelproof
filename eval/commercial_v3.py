"""Build a distinct, preregistration-ready modl.ai candidate cohort using Godot."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from hashlib import sha256
from math import comb
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZIP_DEFLATED, ZipFile

from adapters.godot.extractor import extract_scene, file_hash
from adapters.godot.replay import _check_evidence, _export_pack
from agent.repair_loop import candidate_repairs, route_diagnostics
from core.patcher import level_sha256
from core.schema import Level, Predicate
from core.verifier import verify_level
from eval.benchmark_v2.commercial_pack import write_json
from eval.benchmark_v2.compare import contract_digest
from eval.benchmark_v2.repair_evidence import PILOT, SCENE, _write_level, audit_patch


FAMILIES = ("crosslane", "key-abstraction", "sequence", "resource", "compound", "step-boundary")
GODOT_RELEASE = "4.6.3.stable.official.7d41c59c4"


def make_case(family: str, index: int) -> tuple[Level, list[Predicate], str, str, str]:
    code = sha256(f"levelproof-v3:{family}:{index}".encode()).hexdigest()[:12]
    case = f"v3-{code}"
    clean = index == 4
    width = 7 + index
    height = 3
    start, goal = (0, 1), (width - 1, 1)
    energy, step_cap = 24, width + 4
    tiles, entities, zones, contracts = [], [], {}, []
    kind, expected = "bypass_escape", "FAIL_INTENT"
    intent = "所有通关路线必须经过北廊（north_checkpoint）。"

    def tile(x, y, kind, **values):
        tiles.append({"x": x, "y": y, "type": kind, **values})

    def entity(name, kind, x, y, **values):
        entities.append({"id": name, "type": kind, "x": x, "y": y, **values})

    if family in {"crosslane", "key-abstraction", "sequence"}:
        middle = width // 2
        for x in range(1, width - 1):
            if family == "sequence" and x == middle:
                tile(x, 1, "one_way", allow_dir="S")
            else:
                tile(x, 1, "wall")
        tile(2, 0, "bridge", move_cost=2 + index % 3)
        zones["north_checkpoint"] = [(middle - 1, 0)]
        if family == "crosslane":
            tile(1 + index % 3, 2, "one_way", allow_dir="E" if not clean else "W")
            if index % 2:
                tile(width - 2, 2, "swamp", move_cost=2)
        elif family == "key-abstraction":
            entity("relay_key", "key", middle - 1, 0 if clean else 2, key_id="relay")
            entity("relay_door", "door", width - 2, 2, key_id="relay")
            if index % 2:
                tile(1, 2, "one_way", allow_dir="E")
        else:
            zones["south_checkpoint"] = [(middle + 1, 2)]
            if clean:
                tile(0, 2, "wall")
                tile(width - 1, 0, "wall")
            kind = "ordering_violation"
            intent = "所有通关路线须先经过北廊（north_checkpoint），再进入南廊（south_checkpoint）。"
            contracts.append(Predicate(type="ordered_pass", sequence=["north_checkpoint", "south_checkpoint"],
                                       quantifier="all_winning"))
        if family != "sequence":
            contracts.append(Predicate(type="all_win_pass_zone", zone="north_checkpoint"))
    elif family in {"resource", "compound"}:
        height = 1
        start, goal = (0, 0), (width - 1, 0)
        kind, expected = "compound_lock_energy", "FAIL_DEADLOCK"
        if family == "resource":
            energy = index + 2
            tile(3, 0, "bridge", move_cost=4 + index)
            entity("advance_supply", "energy_pack", 1, 0, amount=12 if clean else 1)
            intent = "保留初始能量和桥面消耗，至少有一条路可以通关。"
            contracts.append(Predicate(type="locked_fields", paths=["rules.initial_energy", "tiles[3,0]"]))
        else:
            entity("bronze_key", "key", 1, 0, key_id="bronze")
            entity("bronze_door", "door", 2, 0, key_id="bronze")
            entity("jade_door", "door", 4, 0, key_id="jade")
            entity("jade_key", "key", 3 if clean else 5 + index % 2, 0, key_id="jade")
            intent = "保留第一把钥匙的位置，玩家须能依次通过两道门并通关。"
            contracts.append(Predicate(type="locked_fields", paths=["entities[bronze_key].pos"]))
    else:
        height = 2
        start, goal = (0, 0), (width - 1, 0)
        kind, expected = "irreversible_trap", "FAIL_DEADLOCK"
        step_cap = width - 1
        if not clean:
            tile(2 + index, 0, "wall")
        tile(1, 1, "one_way", allow_dir="E")
        intent = "保持当前步数上限，至少存在一条合法通关路线。"
        contracts.append(Predicate(type="locked_fields", paths=["rules.max_steps"]))
    level = Level(level_id=case, name=case, width=width, height=height, tiles=tiles, entities=entities, zones=zones,
                  rules={"start": start, "goal": goal, "initial_energy": energy, "max_energy": 24,
                         "max_steps": step_cap, "base_move_cost": 1})
    return level, [Predicate(type="solvable"), *contracts], intent, kind, "PASS" if clean else expected


def export_case(out: Path, godot: Path, family: str, index: int) -> dict:
    level, contracts, intent, kind, expected = make_case(family, index)
    name = level.level_id
    participant = out / "participants" / name / "0"
    participant.mkdir(parents=True)
    with TemporaryDirectory(prefix="levelproof-v3-") as directory:
        work = Path(directory)
        project = work / "project"
        project.mkdir()
        for filename in ("game.gd", "project.godot", "export_presets.cfg"):
            shutil.copyfile(PILOT / filename, project / filename)
        substitutions = {"project.godot": ("res://levels/amber.tscn", SCENE),
                         "export_presets.cfg": ("levels/*.json", "repair-rules.json")}
        for filename, (old, new) in substitutions.items():
            path = project / filename
            previous = path.read_text(encoding="utf-8")
            assert previous.count(old) == 1
            path.write_text(previous.replace(old, new), encoding="utf-8")
        _write_level(project, level)
        actual, _ = extract_scene(project, SCENE)
        assert level_sha256(actual) == level_sha256(level), name
        pack = _export_pack(project, godot, work)
        digest = file_hash(pack)
        shutil.copyfile(pack, participant / "scenario.pck")
        with ZipFile(participant / "source.zip", "w", ZIP_DEFLATED) as source:
            for path in sorted(project.iterdir()):
                if path.is_file():
                    source.write(path, path.name)
        write_json(participant / "case.json", {"scenario_id": name, "revision": 0, "build_sha256": digest,
                                               "godot_version": GODOT_RELEASE, "intent": intent, "budget_minutes": 10})
        start = perf_counter()
        report = verify_level(actual, contracts, build_id=f"godot-pck:{GODOT_RELEASE}:{digest}")
        verify_ms = (perf_counter() - start) * 1000
        assert report.overall_status == expected, (name, report.overall_status, expected)
        start = perf_counter()
        replays = _check_evidence(project, SCENE, godot, pack, actual, report)
        replay_ms = (perf_counter() - start) * 1000
        assert replays and all(item["status"] == "PARITY_MATCH" for item in replays), (name, replays)
    row = {"scenario_id": name, "revision": 0, "case_kind": kind, "family": family,
           "build_sha256": digest, "level_sha256": level_sha256(level), "contracts_sha256": contract_digest(report),
           "reference_verdict": expected, "verification_ms": verify_ms, "godot_replay_ms": replay_ms,
           "replay_count": len(replays), "steps": sum(item["steps"] for item in replays)}
    repair = None
    if expected != "PASS":
        start = perf_counter()
        candidates = candidate_repairs(level, contracts, route_diagnostics(level, contracts, 150_000), 150_000)
        repair = {"accepted_candidate_count": len(candidates), "search_ms": (perf_counter() - start) * 1000}
        if candidates:
            patch = candidates[0][0]
            repair.update(audit_patch(level, patch, contracts, 150_000, godot))
            repair["patch"] = patch.model_dump(mode="json")
            assert repair["godot_verified"] and repair["final_applied_lock_violation"] is not True, name
    write_json(out / "facilitator" / f"{name}.json",
               {"summary": row, "report": report.model_dump(mode="json"), "replays": replays, "local_repair": repair})
    print(family, index + 1, name, expected, len(replays), "repair", bool(repair and repair.get("godot_verified")), flush=True)
    return row


def power(n: int, gain_rate: float, loss_rate: float) -> dict:
    recall = joint = 0.0
    qa_pairs = 6
    shared_detection_rate = 0.40
    for gains in range(n + 1):
        for losses in range(n - gains + 1):
            discordant = gains + losses
            p = 2 * sum(comb(discordant, i) for i in range(min(gains, losses) + 1)) / 2**discordant
            if gains <= losses or p >= .05:
                continue
            remaining = n - discordant
            common_or_missed = 1 - gain_rate - loss_rate
            weight = (comb(n, gains) * comb(n - gains, losses) * gain_rate**gains * loss_rate**losses)
            recall += weight * common_or_missed**remaining
            joint += weight * sum(comb(remaining, good) * shared_detection_rate**good *
                                  (common_or_missed - shared_detection_rate)**(remaining - good)
                                  for good in range(qa_pairs, remaining + 1))
    return {"positive_pairs": n, "gain_probability": gain_rate, "loss_probability": loss_rate,
            "both_detect_probability": shared_detection_rate, "conditional_model": "independent positive pairs",
            "recall_test_power_at_p_lt_0_05": recall, "power_and_at_least_six_both_detect": joint}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    engine = args.godot_bin.resolve()
    assert subprocess.check_output([str(engine), "--version"], text=True).strip() == GODOT_RELEASE
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "facilitator").mkdir()
    tasks = [(family, index) for family in FAMILIES for index in range(5)]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(lambda pair: export_case(args.out, engine, *pair), tasks))
    rows.sort(key=lambda row: row["scenario_id"])
    participant_zip = Path(shutil.make_archive(str(args.out / "participants-v3"), "zip", args.out / "participants"))
    scoring = {"version": "modl-expanded-v3", "godot_version": GODOT_RELEASE, "scenarios": len(rows),
               "rows": rows, "modl_revisions": {row["scenario_id"]: 0 for row in rows},
               "min_paired_measured_qa": 6, "qa_budget_minutes": 10,
               "participants_sha256": file_hash(participant_zip), "provenance": "local candidate, independent acceptance pending"}
    write_json(args.out / "manifest-v3.json", scoring)
    write_json(args.out / "facilitator" / "manifest.json", scoring)
    write_json(args.out / "facilitator" / "design-power.json", {
        "assumptions": "Illustrative probability model only. Same-family clustering may reduce power. Both detects do not guarantee valid timing.",
        "values": [power(n, g, .05) for n in (8, 24) for g in (.25, .35, .45)]})
    shutil.make_archive(str(args.out / "facilitator-v3"), "zip", args.out / "facilitator")


if __name__ == "__main__":
    main()
