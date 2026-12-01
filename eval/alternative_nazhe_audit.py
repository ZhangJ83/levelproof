"""Read-only audit of a same-author 3D project and separate Godot projection control."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from adapters.godot.extractor import ScopeInsufficient, extract_scene
from adapters.godot.review import review_patch
from core.patcher import level_sha256
from core.schema import Level, PatchProposal, Predicate
from eval.benchmark_v2.repair_evidence import PILOT, SCENE, _write_level


def main():
    game=Path("E:/game_project/nazhe_game/game")
    godot=Path(os.environ["LEVELPROOF_GODOT_BIN"])
    sources={name:(game/name).read_bytes() for name in ("main.tscn","trial.gd","escort_crossing.gd")}
    script=sources["escort_crossing.gd"].decode("utf-8-sig")
    vectors=re.findall(r"Vector3\s*\(([^()]*)\)",script.split("const WAYPOINTS",1)[1].split("]",1)[0])
    points=[[float(x.strip()) for x in vector.split(",")] for vector in vectors]
    pin=[float(x.strip()) for x in re.search(r"const RELEASE_PIN\s*:=\s*Vector3\(([^()]*)\)",script)[1].split(",")]
    real_time=float(re.search(r"const WHEEL_INTERCEPT_WINDOW\s*:=\s*([0-9.]+)",script)[1])
    if len(points)!=4:
        raise ValueError(f"Expected four escort positions, got {points}")
    try:
        extract_scene(game,"res://main.tscn")
    except ScopeInsufficient as error:
        denied=error.as_report()
    else:
        raise RuntimeError("Scope gate accepted an unsupported 3D scene")
    report={"scope":"Same-Author Real 3D Project Audit","Third_Party_Onboarding":False,
            "3d_project":str(game),"scene_preflight":denied,
            "sources":{name:sha256(raw).hexdigest() for name,raw in sources.items()},
            "real_script":{"WAYPOINTS":points,"RELEASE_PIN":pin,"WHEEL_INTERCEPT_WINDOW":real_time,
                           "node_and_script": "RedSandTrial Node3D loads res://trial.gd",
                           "boundary":"Scene gate rejects the unsupported Node3D. The timing limitation is established by read-only script inspection.",
                           "pin_semantics":"Stage 3 release suppresses the hazard; the discrete projection models pin-before-exit as an authored test contract, not original physics."},
            "projections":[]}
    requirements=[Predicate.model_validate(row) for row in (
        {"type":"solvable"},
        {"type":"ordered_pass","sequence":["release_pin","gate_exit"],"quantifier":"all_winning"},
        {"type":"locked_fields","paths":["rules.initial_energy","rules.max_steps"]})]
    fixtures=[
        ("sequence_deadlock",16,[{"x":3,"y":1,"type":"one_way","allow_dir":"N"}],[],[{"op":"set_tile","x":3,"y":1,"tile_type":"floor"}]),
        ("shield_resource_shortfall",1,[],[],[{"op":"add_entity","entity":{"id":"shield_reserve","type":"energy_pack","x":1,"y":1,"amount":12}}]),
    ]
    for case,energy,blocked,entities,operations in fixtures:
        level=Level(level_id=case,name=case,width=8,height=3,
            tiles=[{"x":x,"y":y,"type":"wall"} for y in (0,2) for x in range(8)]+blocked,
            entities=entities,rules={"start":[0,1],"goal":[7,1],"initial_energy":energy,"max_energy":24,"max_steps":12},
            zones={"escort_waypoint_1":[[1,1]],"escort_waypoint_2":[[2,1]],"escort_waypoint_3":[[5,1]],
                   "escort_waypoint_4":[[6,1]],"release_pin":[[3,1]],"gate_exit":[[7,1]]})
        with TemporaryDirectory(prefix="levelproof-nazhe-projection-") as temp:
            project=Path(temp)
            for name in ("game.gd","project.godot","export_presets.cfg"):
                shutil.copyfile(PILOT/name,project/name)
            for name,old,new in (("project.godot","res://levels/amber.tscn",SCENE),
                                 ("export_presets.cfg","levels/*.json","repair-rules.json")):
                file=project/name
                file.write_text(file.read_text(encoding="utf-8").replace(old,new),encoding="utf-8")
            _write_level(project,level)
            base,identity=extract_scene(project,SCENE)
            patch=PatchProposal.model_validate({"base_level_sha256":level_sha256(base),"rationale":"Minimal authored projection repair", "operations":operations})
            result=review_patch(project,SCENE,godot,requirements,patch,identity["scene_sha256"],identity["rules_sha256"])
            report["projections"].append({"case":case,"patch_origin":"deterministic test control",
                                          "patch":patch.model_dump(mode="json",exclude_none=True),**result})
    report["sources_unchanged"]=all((game/name).read_bytes()==raw for name,raw in sources.items())
    destination=Path("docs/enterprise_evidence/nazhe_game/nazhe_game_audit_report.json")
    destination.parent.mkdir(parents=True,exist_ok=True)
    destination.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")


if __name__=="__main__":
    main()
