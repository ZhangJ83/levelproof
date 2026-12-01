"""Twenty real local Git builds and an accelerated protected-gate control."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

from adapters.godot.extractor import extract_scene
from adapters.godot.review import review_patch
from core.patcher import level_sha256
from core.schema import PatchProposal
from deploy import gate_readiness as readiness
from deploy.ci_check import load_contracts, observe, write_json

ROOT=Path(__file__).resolve().parents[1]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--godot-bin",type=Path,required=True)
    args=p.parse_args()
    with TemporaryDirectory(prefix="lp-real-ci-") as temporary:
        work=Path(temporary)
        repo=work/"repo"
        trusted=work/"protected"
        trusted.mkdir()
        shutil.copytree(ROOT/"examples/signal_dispatch",repo,ignore=shutil.ignore_patterns(".godot",".git","__pycache__"))
        def git(*command):
            return subprocess.run(["git","-C",str(repo),*command],text=True,capture_output=True,check=True).stdout.strip()
        git("init","-b","observation")
        git("config","user.name","LevelProof automated local control")
        git("config","user.email","levelproof-local-control@example.invalid")
        git("config","commit.gpgsign","false")
        git("config","core.autocrlf","false")
        for file in repo.rglob("*"):
            if file.is_file() and file.suffix in (".json",".tscn",".yaml",".gd",".godot"):
                file.write_bytes(file.read_bytes().replace(b"\r\n",b"\n"))
        git("add",".")
        git("commit","-m","Import control baseline")
        file=repo/"levels/dispatch-rules.json"
        original=json.loads(file.read_text(encoding="utf-8"))
        contract_dir=Path(".levelproof/contracts")
        [(contract,relative)]=load_contracts(repo,repo/contract_dir)
        rule=readiness.rule_id(contract.id,contract.predicates[0])
        script=(repo/".levelproof/runtime.sha256").read_text().split()[0]
        records=[]
        refs=[]
        def run(base,head,name,policy=None):
            dest=work/name
            ns=argparse.Namespace(out=dest,repo=repo,project=Path("."),contract_dir=contract_dir,
                godot_bin=args.godot_bin,base=base,head=head,changed_file=[],all=False,
                allow_repair=False,capture=False,approved_script_sha256=script,
                gate_policy=policy,gate_policy_sha256=sha256(policy.read_bytes()).hexdigest() if policy else None)
            rc=observe(ns)
            return rc,json.loads((dest/"summary.json").read_text(encoding="utf-8")),dest
        def commit(i,energy):
            rules=json.loads(json.dumps(original))
            rules["random_seed"]+=i
            rules["rules"]["initial_energy"]=energy
            file.write_text(json.dumps(rules,indent=2)+"\n",encoding="utf-8",newline="\n")
            git("add","--","levels/dispatch-rules.json")
            git("commit","-m",f"Local controlled level revision {i:02d}")
            return git("rev-parse","HEAD")
        failure_indices={5,10,15,20}
        for i in range(1,21):
            base=git("rev-parse","HEAD")
            head=commit(i,2 if i in failure_indices else original["rules"]["initial_energy"])
            rc,summary,dest=run(base,head,f"observe-{i:02d}")
            if rc or not summary["contracts"] or summary.get("input_error"):
                raise ValueError(f"Observation {i} failed: {summary}")
            pack=trusted / f"observe-{i:02d}.zip"
            with ZipFile(pack,"w",compression=ZIP_DEFLATED) as archive:
                for path in sorted(dest.rglob("*")):
                    if path.is_file():
                        archive.write(path,path.relative_to(dest).as_posix())
            refs.append({"archive":pack.name,"sha256":sha256(pack.read_bytes()).hexdigest(),"commit":head,
                         "observed_at":datetime.now(timezone.utc).isoformat(),"run_id":i,"artifact_id":i})
            records.append({"i":i,"base":base,"head":head,"expected_fail":i in failure_indices,
                            "status":summary["contracts"][0]["status"],"verifier":summary["contracts"][0]["verifier"]})
            print(f"observation {i}: {records[-1]['verifier']}",flush=True)
        index=trusted/"index.json"
        write_json(index,{"scope":"accelerated local only","artifacts":refs})
        rows=readiness.observations(index)
        expected={record["head"]:record["expected_fail"] for record in records}
        rule_rows=[row for row in rows if row.rule_id==rule]
        if len(rule_rows)!=20:
            raise ValueError("Missing a controlled observation")
        truth_agreement=sum((row.result=="FAIL")==expected[row.commit] and row.result!="UNRESOLVED" for row in rule_rows)
        last=records[-1]
        level,identity=extract_scene(repo,contract.scene,approved_script_sha256=script)
        patch=PatchProposal.model_validate({"base_level_sha256":level_sha256(level),"rationale":"Preserve the new initial energy and add the missing route supply",
                "operations":[{"op":"add_entity","entity":{"id":"repair_supply_a","type":"energy_pack","x":3,"y":3,"amount":4}}]})
        review=review_patch(repo,contract.scene,args.godot_bin,contract.predicates,patch,identity["scene_sha256"],identity["rules_sha256"],
                            approved_script_sha256=script)
        git("switch","-c","patch-review/restore-route")
        diff=work/"verified.patch"
        diff.write_bytes(review["unified_diff"].encode("utf-8"))
        git("apply","--check",str(diff))
        git("apply",str(diff))
        git("add","--","levels")
        git("commit","-m","Apply verified route-supply patch")
        review_head=git("rev-parse","HEAD")
        git("switch","observation")
        evidence="Isolated evidence for a deterministic test control; no human approval"
        team=readiness.TeamEvidence.model_validate({
            "confirmations":[{"rule_id":rule,"reviewer":name,"evidence":evidence} for name in ("CONTROL-A","CONTROL-B")],
            "dispositions":[{"rule_id":rule,"commit":row.commit,"classification":
                             "TRUE_VIOLATION" if expected[row.commit] else "FALSE_POSITIVE",
                             "reviewer":"CONTROL-EXPECTED-OUTCOME","evidence":evidence}
                            for row in rule_rows if row.result=="FAIL"],
            "patch_reviews":[{"rule_id":rule,"observation_branch":"observation","patch_review_branch":"patch-review/restore-route",
                              "evidence":review_head}],
        })
        data=trusted/"control-team.json"
        write_json(data,team.model_dump(mode="json"))
        policy=trusted/"policy.json"
        write_json(policy,{"observation_index":index.name,"observation_index_sha256":sha256(index.read_bytes()).hexdigest(),
            "team_evidence":data.name,"team_evidence_sha256":sha256(data.read_bytes()).hexdigest(),
            "promotions":[{"rule_id":rule,"contract_sha256":sha256((repo/relative).read_bytes()).hexdigest(),
                           "owner":"LOCAL-CONTROL-ONLY","decision_ref":"isolated-time-control"}]})
        production=readiness.assess(rows,team)
        production_rc,production_gate,_=run(last["base"],last["head"],"protected-time-refusal",policy)
        original_span=readiness.MIN_SPAN
        try:
            readiness.MIN_SPAN=timedelta(0)
            local=readiness.assess(rows,team)
            blocked_rc,blocked,_=run(last["base"],last["head"],"accelerated-blocked",policy)
            git("switch","patch-review/restore-route")
            patch_rc,patch_gate,_=run(last["head"],review_head,"accelerated-repaired",policy)
        finally:
            readiness.MIN_SPAN=original_span
        result={"scope":"ACCELERATED_LOCAL_COMMIT_REPLAY","actual_external_team":False,
                "simulated_control_confirmations":True,"observed_real_commits":len(records),"rows":records,
                "release_rule":rule,"controlled_expectation_agreement":truth_agreement,
                "actual_natural_14_day_window":False,"production_readiness":production,
                "normal_time_gate":{"exit_code":production_rc,"report":production_gate},
                "acceleration":{"time_minimum_override_hours":0,"readiness":local,
                    "blocked":{"exit_code":blocked_rc,"report":blocked},"patch":{"exit_code":patch_rc,"report":patch_gate}},
                "independent_patch_branch":{"name":"patch-review/restore-route","commit":review_head,"evidence":review}}
        result["status"]="MEASURED_LOCAL" if truth_agreement==20 and production_rc==3 and blocked_rc==2 and patch_rc==0 else "INCOMPLETE_EVIDENCE"
        verification=args.out.with_suffix(".zip")
        with ZipFile(verification,"w",compression=ZIP_DEFLATED) as archive:
            for path in sorted(trusted.rglob("*")):
                archive.write(path,path.relative_to(trusted).as_posix())
            bundle=work/"control-history.bundle"
            git("bundle","create",str(bundle),"--all")
            archive.write(bundle,bundle.name)
        result["archive_sha256"]=sha256(verification.read_bytes()).hexdigest()
        write_json(args.out,result)


if __name__=="__main__":
    main()
