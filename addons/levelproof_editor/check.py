"""Read-only bridge between the Godot editor dock and the local verifier."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from adapters.godot.extractor import ScopeInsufficient, extract_scene, resource_path
from agent.repair_loop import candidate_repairs, route_diagnostics
from core.schema import Predicate
from core.verifier import verify_level


def inspect(project: Path, scene: str, contract: str) -> dict:
    level, identity = extract_scene(project, scene)
    raw = json.loads(resource_path(project, contract).read_bytes())
    if not isinstance(raw, list) or not raw:
        raise ValueError("Expected a non-empty predicate array in the contract.")
    predicates = [Predicate.model_validate(item) for item in raw]
    report = verify_level(level, predicates, base_level=level, max_nodes=35000)
    walks = []
    for row in report.predicate_results:
        if row.escape_coords:
            walks.append({"kind": "counterexample", "cells": row.escape_coords})
        if row.witness_coords:
            cells = list(row.witness_coords)
            event = row.terminal_failure_event
            if event and event.to_coord and all(index >= 0 for index in event.to_coord):
                cells.append(event.to_coord)
            walks.append({"kind": "witness" if row.passed else "counterexample", "cells": cells})
    chosen = []
    if not report.overall_passed:
        hints = route_diagnostics(level, predicates, 35000)
        chosen = candidate_repairs(level, predicates, hints, 35000)
    return {"status": report.overall_status, "identity": identity,
            "scene": scene, "width": level.width, "height": level.height, "walks": walks,
            "failures": [r.diagnostic for r in report.predicate_results if not r.passed],
            "diff": chosen[0][2] if chosen else []}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        project, scene, contract = sys.argv[1:]
        result = inspect(Path(project), scene, contract)
    except ScopeInsufficient as exc:
        result = exc.as_report()
    except (OSError, ValueError) as exc:
        result = {"status": "INPUT_ERROR", "diagnostic": str(exc)}
    print(json.dumps(result, ensure_ascii=False))

