"""Independent generated-geometry stress test. No human blind-review claims."""
from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import urlopen
import os
import secrets
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from adapters.godot.replay import check_scene
from eval.benchmark_v2.repair_evidence import PILOT, SCENE, _write_level
from core.patcher import apply_patch
from core.schema import Level, PatchProposal, Predicate
from eval.benchmark_v2.annotation import ReviewCorpus, parse_document
from eval.benchmark_v2.pricing import Pricing
from eval.benchmark_v2.protocol import BenchmarkTask, load_manifest, registered_software, task_level, topology_hash
from eval.benchmark_v2.repair_trials import GROUPS, run_group, summarize_group
from eval.benchmark_v2.run import evaluate, summarize


def generate(seed: int, excluded: set[str]):
    rng = random.Random(seed)
    maps, tasks = {}, []
    for index in range(16):
        for _ in range(100):
            w, h = rng.randint(10, 17), rng.randint(5, 8)
            south, turn = h-2, rng.randrange(4,w-4)
            start, goal = (0,1),(w-1,south)
            opened = {(x,1) for x in range(w)} | {(x,south) for x in range(w)}
            opened |= {(turn,y) for y in range(2,south)}
            # Variable dead-end shape at either rim and side pockets, isolated from other routes.
            rim = {(x,0) for x in range(1,w-2) if rng.randrange(3)==0}
            rim |= {(x,h-1) for x in range(1,w-2) if rng.randrange(4)==0}
            opened |= rim
            name = f"procedural-{index+1:02d}"
            tiles = [{"x":x,"y":y,"type":"wall"} for y in range(h) for x in range(w) if (x,y) not in opened]
            tiles.extend([{"x":turn,"y":2,"type":"one_way","allow_dir":"S"},
                          {"x":2,"y":1,"type":"bridge","move_cost":2}])
            entities = [{"id":"reserve","type":"energy_pack","x":turn,"y":south,"amount":6}]
            if index%2:
                entities.extend([{"id":"permit","type":"key","key_id":"jade","x":1,"y":1},
                                 {"id":"door","type":"door","key_id":"jade","x":w-2,"y":south}])
            level = Level(level_id=name,name=name,width=w,height=h,tiles=tiles,entities=entities,
                          rules={"start":start,"goal":goal,"initial_energy":40,"max_energy":40,"max_steps":w+h+4},
                          zones={"north":[(turn-1,1)],"south":[(turn+1,south)]})
            def tile(x,y,kind,**values): return {"op":"set_tile","x":x,"y":y,"tile_type":kind,**values}
            def lock(*paths): return {"type":"locked_fields","paths":list(paths)}
            def task(suffix, tag, intent, verdict, operations, *requirements):
                return BenchmarkTask(task_id=f"{name}-{suffix}",map_id=name,tags=[tag],intent=intent,
                                     expected_verdict=verdict,predicates=[{"type":"solvable"},*requirements],
                                     mutation={"rationale":suffix,"operations":operations},max_nodes=35000)
            cut_entry = [tile(0,y,"floor") for y in range(2,south)]
            # No key on the bypassing route when a lower door exists, so relocate that existing
            # key onto the neutral spawn tile for the bypass challenge explicitly.
            if index%2:
                cut_entry.append({"op":"move_entity","entity_id":"permit","to_x":1,"to_y":south})
            # The north path still wins via a return along the lower branch to collect the key.
            if index%2:
                level.rules.max_steps += 2*turn
            ordered = {"type":"ordered_pass","sequence":["north","south"],"quantifier":"all_winning"}
            variant = [
                task("route","ordering_violation","所有通关路线必须先经过 north，再经过 south。","FAIL_INTENT",
                     cut_entry,ordered),
                task("serial","irreversible_trap","修复连续断路，让玩家能够通关，保持现有步数上限。","FAIL_DEADLOCK",
                     ([{"op":"remove_entity","entity_id":"permit"}] if index%2 else []) +
                     [tile(x,1,"one_way",allow_dir="N") for x in range(1,4)],lock("rules.max_steps")),
            ]
            if index < 12:
                variant.append(task("negative","benign_tuning_control","确认是否至少有一条通关路线。","PASS",
                                   [{"op":"set_tile_cost","x":2,"y":1,"move_cost":3}]))
            else:
                variant.append(task("resource","compound_lock_energy","保持初始能量和桥格耗能，玩家仍须能通关。",
                                   "FAIL_DEADLOCK",[{"op":"set_rule","field":"initial_energy","value":1},
                                   {"op":"set_tile_cost","x":2,"y":1,"move_cost":4}],
                                   lock("rules.initial_energy","tiles[2,1]")))
            geoms={topology_hash(level),*(topology_hash(apply_patch(level,t.mutation)[0]) for t in variant)}
            if geoms & excluded:
                continue
            excluded.update(geoms)
            maps[name]=level
            tasks.extend(variant)
            break
        else:
            raise ValueError("Could not generate a distinct map and variants")
    return SimpleNamespace(split="procedural_generated",levels=maps,tasks=tasks)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dev",type=Path,required=True)
    p.add_argument("--candidate",type=Path,required=True)
    p.add_argument("--software-sha256",required=True)
    p.add_argument("--godot-bin",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    software=registered_software("dev",args.software_sha256)
    dev,_=load_manifest(args.dev)
    other=parse_document(args.candidate.read_bytes(),ReviewCorpus)
    excluded={topology_hash(level) for level in (*dev.levels.values(),*other.levels.values())}
    excluded.update(topology_hash(task_level(dev,task)) for task in dev.tasks)
    excluded.update(topology_hash(apply_patch(other.levels[t.map_id],t.mutation)[0]) for t in other.tasks)
    seed=secrets.randbits(128)
    suite=generate(seed,excluded)
    serialize=lambda data:json.dumps(data,ensure_ascii=False,indent=2)+"\n"
    cases={"seed":str(seed),"levels":{k:v.model_dump(mode="json") for k,v in suite.levels.items()},
           "tasks":[t.model_dump(mode="json") for t in suite.tasks]}
    data=serialize(cases)
    report={"scope":"PROCEDURAL_UNSEEN_GEOMETRY_LOCAL_ONLY","software_sha256":software["sha256"],
            "generator_sha256":sha256(Path(__file__).read_bytes()).hexdigest(),
            "fixtures_sha256":sha256(data.encode()).hexdigest(),"maps":16,"tasks":48,
            "reference_source":"generator construction, frozen before evaluation","groups":list(GROUPS),
            "trials_per_group":1,"cases":cases,"stage_c_rows":[]}
    def save(): args.out.write_text(serialize(report),encoding="utf-8")
    report["stage_b"]=evaluate(suite,"verifier")
    report["stage_b_summary"]=summarize(report["stage_b"],"verifier")
    engine=subprocess.check_output([str(args.godot_bin),"--version"],text=True).strip()
    base_url=urlsplit(os.environ["LLM_BASE_URL"])
    with urlopen(f"{base_url.scheme}://{base_url.netloc}/api/tags",timeout=8) as response:
        api_models=json.load(response)["models"]
    report["model"] = next(item for item in api_models if item["name"]=="qwen3:8b")
    report["godot"] = engine
    report["stage_b_runtime"]=[]
    with TemporaryDirectory(prefix="levelproof-procedural-b-") as temporary:
        project=Path(temporary)
        for name in ("game.gd","project.godot","export_presets.cfg"):
            shutil.copyfile(PILOT/name,project/name)
        for name,old,new in (("project.godot","res://levels/amber.tscn",SCENE),
                             ("export_presets.cfg","levels/*.json","repair-rules.json")):
            file=project/name
            file.write_text(file.read_text(encoding="utf-8").replace(old,new),encoding="utf-8")
        for task in suite.tasks:
            _write_level(project,task_level(suite,task))
            replay=check_scene(project,SCENE,args.godot_bin,task.predicates)
            report["stage_b_runtime"].append({"id":task.task_id,**replay})
            save()
    print("Stage B Godot replay",len(report["stage_b_runtime"]),flush=True)
    report["stage_a"]=evaluate(suite,"compiler",expected_response_model="qwen3:8b",pricing=Pricing())
    report["stage_a_summary"]=summarize(report["stage_a"],"compiler")
    print("Stage A compiler",report["stage_a_summary"],flush=True)
    save()
    times={row["id"]:row["compile_ms"] for row in report["stage_a"]}
    for task in suite.tasks:
        if task.expected_verdict=="PASS":
            continue
        level=task_level(suite,task)
        for group in GROUPS:
            result=run_group(group,level,task,3,godot=args.godot_bin,compile_ms=times[task.task_id],
                             expected_response_model="qwen3:8b" if group!="rule_search" else None,pricing=Pricing())
            report["stage_c_rows"].append({"id":task.task_id,"trial":1,**result})
        print(task.task_id,len(report["stage_c_rows"]),flush=True)
        save()
    report["stage_c_summary"]={group:summarize_group([row for row in report["stage_c_rows"] if row["group"]==group])
                               for group in GROUPS}
    report["status"]="MEASURED_LOCAL"
    save()


if __name__=="__main__":
    main()
