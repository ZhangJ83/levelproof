"""Prepare blind recording sheets and import artifact-backed commercial sessions."""
from __future__ import annotations

import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path

from eval.benchmark_v2.compare import Adjudication, Comparison


def registered(path: Path, pin: str) -> dict:
    data = path.read_bytes()
    if sha256(data).hexdigest() != pin:
        raise ValueError("Manifest differs from its registered SHA-256")
    return json.loads(data)


def schedule(manifest: dict, rival: str) -> dict:
    rows = {(row["scenario_id"], row["revision"]): row for row in manifest["rows"]}
    if len(rows) != len(manifest["rows"]):
        raise ValueError("Duplicate registered scenario and revision")
    if rival == "modl":
        keys = list(manifest["modl_revisions"].items())
        if len(keys) not in {10, 30}:
            raise ValueError("Expected the registered 10- or 30-case modl cohort")
    else:
        keys = list(rows)
        case_ids = {case for case, _ in keys}
        if len(case_ids) != 10 or set(keys) != {(case, i) for case in case_ids for i in range(4)}:
            raise ValueError("GameDriver needs ten cases across four registered revisions")
    return {key: rows[key] for key in sorted(keys, key=lambda key: (key[1], key[0]))}


RECORD_FIELDS = (
    "execution_build", "evidence", "build_change_evidence", "verified_patch_evidence",
    "started_at", "ended_at", "first_detection_at", "reported_violation", "reproducible", "outcome",
    "author_and_maintain_minutes", "reproduce_and_locate_minutes", "detection_to_review_patch_minutes",
)


def recording_sheet(manifest: dict, pin: str, rival: str, tool: str) -> dict:
    return {
        "manifest_sha256": pin, "rival": rival, "tool": tool,
        "operator_id": None, "tool_version": None, "compute_profile": None,
        "records": [
            {"scenario_id": case, "revision": revision, "build_sha256": row["build_sha256"],
             "budget_minutes": row.get("budget_minutes", 10), **dict.fromkeys(RECORD_FIELDS)}
            for (case, revision), row in schedule(manifest, rival).items()
        ],
    }


def artifact(root: Path, relative: str) -> dict:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("Use a relative path to a retained artifact")
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Missing, empty, or out-of-directory artifact: {relative}")
    with path.open("rb") as stream:
        return {"path": path.relative_to(root).as_posix(), "sha256": file_digest(stream, "sha256").hexdigest()}


def assemble(manifest: dict, pin: str, rival: str, sheets: list[dict],
             adjudication: Adjudication, root: Path) -> Comparison:
    planned = schedule(manifest, rival)
    if len(sheets) != 2 or {sheet["tool"] for sheet in sheets} != {"levelproof", rival}:
        raise ValueError("Provide one recording sheet per tool")
    operators = set()
    sessions = []
    for sheet in sheets:
        if (sheet["manifest_sha256"], sheet["rival"]) != (pin, rival):
            raise ValueError("Recording sheet refers to another registration")
        operator = sheet["operator_id"]
        if not isinstance(operator, str) or not operator.strip() or operator.strip().casefold() in operators:
            raise ValueError("Pair sides need distinct identified operators")
        operators.add(operator.strip().casefold())
        seen = set()
        for record in sheet["records"]:
            key = record["scenario_id"], record["revision"]
            if key not in planned or key in seen:
                raise ValueError(f"Unexpected or duplicate recording: {key}")
            seen.add(key)
            official = planned[key]
            if (record["build_sha256"], record["budget_minutes"]) != (
                official["build_sha256"], official.get("budget_minutes", 10)
            ):
                raise ValueError(f"Recording identity changed: {key}")
            session = {field: record.get(field) for field in RECORD_FIELDS if field != "execution_build"}
            for field in ("evidence", "build_change_evidence", "verified_patch_evidence"):
                if field == "evidence" or session[field] is not None:
                    session[field] = artifact(root, session[field])
            sessions.append({
                **session, "tool": sheet["tool"], "operator_id": operator, "tool_version": sheet["tool_version"],
                "compute_profile": sheet["compute_profile"], "scenario_id": key[0], "revision": key[1],
                "build_sha256": official["build_sha256"], "budget_minutes": record["budget_minutes"],
                "execution_build_sha256": artifact(root, record["execution_build"])["sha256"],
                "case_kind": official["case_kind"],
                "expected_violation": adjudication.accepted_cases[f"{key[0]}/{key[1]}"] != "PASS",
            })
        if seen != planned.keys():
            raise ValueError(f"Missing recordings for {sheet['tool']}: {sorted(planned.keys() - seen)}")
    comparison = Comparison(rival=rival, sessions=sessions, qa_budget_minutes=manifest.get("qa_budget_minutes", 10))
    comparison.check_registered_builds(manifest)
    comparison.check_evidence(manifest, pin, adjudication, root)
    return comparison


def write(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--registered-sha256", required=True)
    parser.add_argument("--rival", choices=("gamedriver", "modl"), required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--out", type=Path, required=True)
    collect = commands.add_parser("collect")
    collect.add_argument("--sheet", type=Path, action="append", required=True)
    collect.add_argument("--adjudication", type=Path, required=True)
    collect.add_argument("--evidence-root", type=Path, required=True)
    collect.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = registered(args.manifest, args.registered_sha256)
        if args.command == "prepare":
            args.out.mkdir()
            for tool in ("levelproof", args.rival):
                write(args.out / f"{tool}.json", recording_sheet(manifest, args.registered_sha256, args.rival, tool))
        else:
            sheets = [json.loads(path.read_bytes()) for path in args.sheet]
            referee = Adjudication.model_validate_json(args.adjudication.read_bytes())
            comparison = assemble(manifest, args.registered_sha256, args.rival, sheets, referee, args.evidence_root.resolve())
            write(args.out, comparison.model_dump(mode="json"))
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
