import json
from hashlib import sha256
from pathlib import Path

import pytest

from eval.benchmark_v2.compare import Adjudication
from eval.commercial_intake import assemble, artifact, recording_sheet, registered


COMMERCIAL = Path("docs/enterprise_evidence/commercial")


@pytest.mark.parametrize(("name", "rival", "total"), [
    ("manifest-v2.json", "gamedriver", 40), ("manifest-v3.json", "modl", 30),
])
def test_recording_sheet_matches_registration_without_labels(name, rival, total):
    path = COMMERCIAL / name
    pin = sha256(path.read_bytes()).hexdigest()
    sheet = recording_sheet(registered(path, pin), pin, rival, rival)
    assert len(sheet["records"]) == total
    assert "reference_verdict" not in json.dumps(sheet) and "expected_violation" not in json.dumps(sheet)
    assert all(row["outcome"] is None and row["started_at"] is None for row in sheet["records"])
    assert [row["revision"] for row in sheet["records"]] == sorted(row["revision"] for row in sheet["records"])


def test_local_collection_control_rejects_missing_evidence_and_unmatched_runtime(tmp_path):
    manifest = json.loads((COMMERCIAL / "manifest-v3.json").read_bytes())
    for row in manifest["rows"]:
        case = row["scenario_id"]
        (tmp_path / f"{case}.bin").write_bytes(case.encode())
        row["build_sha256"] = artifact(tmp_path, f"{case}.bin")["sha256"]
    pin = sha256(json.dumps(manifest).encode()).hexdigest()
    (tmp_path / "adjudication.txt").write_text("Local test control")
    ref = Adjudication(reviewer_id="fixture-reviewer", manifest_sha256=pin,
                       accepted_cases={row["scenario_id"] + "/0": row["reference_verdict"]
                                       for row in manifest["rows"]},
                       evidence=artifact(tmp_path, "adjudication.txt"))
    sheets = [recording_sheet(manifest, pin, "modl", tool) for tool in ("levelproof", "modl")]
    for sheet in sheets:
        tool = sheet["tool"]
        sheet.update(operator_id=f"fixture-{tool}", tool_version="test", compute_profile="same fixture")
        for entry in sheet["records"]:
            case = entry["scenario_id"]
            transcript = f"{tool}-{case}.txt"
            (tmp_path / transcript).write_text(transcript)
            entry.update(execution_build=f"{case}.bin", evidence=transcript, outcome="completed",
                         reported_violation=False, reproducible=False,
                         started_at="2026-01-01T00:00:00Z", ended_at="2026-01-01T00:01:00Z")
    assert len(assemble(manifest, pin, "modl", sheets, ref, tmp_path).sessions) == 60
    first = sheets[1]["records"][0]
    original = first["evidence"]
    first["evidence"] = "missing.txt"
    with pytest.raises(ValueError, match="Missing"):
        assemble(manifest, pin, "modl", sheets, ref, tmp_path)
    first["evidence"] = original
    first["execution_build"] = sheets[1]["records"][1]["execution_build"]
    first["build_change_evidence"] = original
    with pytest.raises(ValueError, match="Noncomparable execution_build_sha256"):
        assemble(manifest, pin, "modl", sheets, ref, tmp_path)
