"""Data and reporting rules for the development and sealed evaluation partitions."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from pydantic import BaseModel, Field, model_validator

from core.patcher import apply_patch, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate


EVALUATION_ROOT = Path(__file__).resolve().parents[2]
DEV_MANIFEST = "eval/benchmark_v2/dev.json"
EVALUATION_GUIDE = "docs/enterprise_evidence/blind_review/README.md"


HOLDOUT_COUNTS = {
    "bypass_escape": 20,
    "ordering_violation": 15,
    "irreversible_trap": 15,
    "compound_lock_energy": 15,
    "benign_tuning_control": 15,
    "budget_boundary_unknown": 12,
}


def evaluation_software(root: Path | None = None) -> dict:
    """Identify the source and fixtures used by all three formal benchmark stages."""
    root = EVALUATION_ROOT if root is None else root
    files = {root / path for path in (
        "requirements.txt", "addons/levelproof_runner/runner.gd", "pilot/godot/game.gd",
        "pilot/godot/project.godot", "pilot/godot/export_presets.cfg",
        "eval/alternative_procedural.py", "eval/proxy_godot_runner.gd",
    )}
    for pattern in ("core/*.py", "agent/*.py", "eval/benchmark_v2/*.py", "adapters/godot/*.py"):
        sources = list(root.glob(pattern))
        if not sources:
            raise ValueError(f"Evaluation source files are missing: {pattern}")
        files.update(sources)
    # Normalize checkout line endings, preserving all source text.
    hashes = {path.relative_to(root).as_posix(): sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
              for path in sorted(files)}
    encoded = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"sha256": sha256(encoded).hexdigest(), "files": hashes}


def registered_software(split: str, expected_sha256: str | None) -> dict:
    if split == "holdout" and not expected_sha256:
        raise ValueError("Formal holdout requires the independently preregistered software SHA-256")
    software = evaluation_software()
    if expected_sha256 is not None and expected_sha256 != software["sha256"]:
        raise ValueError("Evaluation software differs from the preregistered SHA-256")
    return software


class BenchmarkTask(BaseModel):
    task_id: str
    map_id: str
    tags: set[str]
    intent: str
    expected_verdict: Literal["PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET", "FAIL_PATCH_INVALID", "UNKNOWN"]
    predicates: list[Predicate]
    mutation: PatchProposal = Field(default_factory=lambda: PatchProposal(rationale="no mutation"))
    max_nodes: int = Field(default=150_000, ge=0)

    @model_validator(mode="after")
    def enforce_explicit_contract(self):
        if not self.predicates or any(p.schema_version != "2.0" for p in self.predicates):
            raise ValueError("Benchmark tasks require explicit v2 predicate contracts")
        if not self.tags or self.tags - HOLDOUT_COUNTS.keys():
            raise ValueError("Unknown or missing benchmark taxonomy")
        return self


class AnnotationReceipt(BaseModel):
    first_annotator: str = Field(min_length=1)
    second_annotator: str = Field(min_length=1)
    adjudicator: str = Field(min_length=1)
    first_label_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    second_label_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    adjudicated_label_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_independent_ids(self):
        if len({self.first_annotator, self.second_annotator, self.adjudicator}) != 3:
            raise ValueError("Labelers and the adjudicator must use separate participant IDs")
        return self


class Manifest(BaseModel):
    split: str
    levels: dict[str, Level]
    tasks: list[BenchmarkTask]
    annotation_receipt: AnnotationReceipt | None = None

    @model_validator(mode="after")
    def validate_partition(self):
        size = {"dev": {(8, 32), (12, 36)}, "holdout": {(20, 80)}}
        if self.split not in size or (len(self.levels), len(self.tasks)) not in size[self.split]:
            raise ValueError("Expected 8 maps/32 tasks or 12 maps/36 tasks for dev, or 20 maps/80 tasks for holdout")
        if len({task.task_id for task in self.tasks}) != len(self.tasks):
            raise ValueError("Duplicate task ID")
        usage = Counter(task.map_id for task in self.tasks)
        expected_usage = Counter({4: 8, 1: 4}) if len(self.levels) == 12 else Counter({4: len(self.levels)})
        if set(usage) != self.levels.keys() or Counter(usage.values()) != expected_usage:
            raise ValueError("Task allocation does not match the declared partition")
        if self.split == "holdout":
            coverage = Counter(tag for task in self.tasks for tag in task.tags)
            if coverage != HOLDOUT_COUNTS:
                raise ValueError("Holdout coverage must match the six declared tag quotas")
            if not self.annotation_receipt:
                raise ValueError("Holdout requires a receipt for independent annotation and adjudication")
            labels = {
                task.task_id: {"expected_verdict": task.expected_verdict,
                               "predicates": [pred.model_dump(mode="json") for pred in task.predicates]}
                for task in self.tasks
            }
            digest = sha256(json.dumps(labels, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            if digest != self.annotation_receipt.adjudicated_label_sha256:
                raise ValueError("Holdout tasks differ from the adjudicated labels")
        return self


def load_manifest(path: Path, expected_sha256: str | None = None) -> tuple[Manifest, str]:
    payload = path.read_bytes()
    digest = sha256(payload).hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise ValueError("Benchmark manifest differs from the preregistered digest")
    manifest = Manifest.model_validate_json(payload)
    if manifest.split == "holdout" and not expected_sha256:
        raise ValueError("Holdout requires the independently recorded SHA-256")
    return manifest, digest


def task_level(manifest: Manifest, task: BenchmarkTask) -> Level:
    base = manifest.levels[task.map_id]
    errors = validate_patch_placement(base, task.mutation)
    if errors:
        raise ValueError(f"{task.task_id}: invalid fixture mutation: {errors}")
    return apply_patch(base, task.mutation)[0]


def topology_hash(level: Level) -> str:
    """Identify geometry reused under parameter changes, rotation, or reflection."""
    walls = [(tile.x, tile.y) for tile in level.tiles if tile.type == "wall"]
    points = [level.rules.start, level.rules.goal, *walls]
    variants = []
    for swap in (False, True):
        width, height = (level.height, level.width) if swap else (level.width, level.height)
        oriented = [(y, x) if swap else (x, y) for x, y in points]
        for flip_x in (False, True):
            for flip_y in (False, True):
                start, goal, *blocks = [
                    (width - 1 - x if flip_x else x, height - 1 - y if flip_y else y)
                    for x, y in oriented
                ]
                variants.append((width, height, start, goal, sorted(blocks)))
    normalized = min(variants)
    return sha256(json.dumps(normalized, separators=(",", ":")).encode()).hexdigest()


def assert_partitions_disjoint(dev: Manifest, holdout: Manifest) -> None:
    if dev.split != "dev" or holdout.split != "holdout":
        raise ValueError("Expected a development and a sealed holdout manifest")
    if dev.levels.keys() & holdout.levels.keys():
        raise ValueError("Map identifiers overlap")
    development_geometry = {topology_hash(level) for level in dev.levels.values()}
    holdout_geometry = {topology_hash(level) for level in holdout.levels.values()}
    if len(holdout_geometry) != len(holdout.levels):
        raise ValueError("Repeated holdout map geometry")
    if development_geometry & holdout_geometry:
        raise ValueError("Map content overlaps")
    development_geometry.update(topology_hash(task_level(dev, task)) for task in dev.tasks)
    holdout_geometry.update(topology_hash(task_level(holdout, task)) for task in holdout.tasks)
    if development_geometry & holdout_geometry:
        raise ValueError("An evaluated mutation overlaps the other partition")



def export_evaluation_release(destination: Path, root: Path = EVALUATION_ROOT) -> dict:
    """Package only public evaluation inputs for an independent custodian."""
    software = evaluation_software(root)
    sources = {}
    for name, expected in software["files"].items():
        source = (root / name).read_text(encoding="utf-8").encode("utf-8")
        if sha256(source).hexdigest() != expected:
            raise ValueError(f"Evaluation source changed during packaging: {name}")
        sources[name] = source
    dev = (root / DEV_MANIFEST).read_bytes()
    manifest = Manifest.model_validate_json(dev)
    if manifest.split != "dev":
        raise ValueError("The software release can only include the public development manifest")
    receipt = {"scope": "public evaluation software, no sealed benchmark data",
               "software": software, "dev_manifest_sha256": sha256(dev).hexdigest(), "guide": EVALUATION_GUIDE}
    files = {
        **sources,
        DEV_MANIFEST: dev,
        "LICENSE": (root / "LICENSE").read_bytes(),
        EVALUATION_GUIDE: (root / EVALUATION_GUIDE).read_bytes(),
        "evaluation-release.json": (json.dumps(receipt, ensure_ascii=False, indent=2) + chr(10)).encode("utf-8"),
    }
    with ZipFile(destination, "x") as archive:
        for name, payload in sorted(files.items()):
            archive.writestr(ZipInfo(name), payload, compress_type=ZIP_DEFLATED)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, help="Write the public evaluation software ZIP")
    args = parser.parse_args()
    result = export_evaluation_release(args.package) if args.package else evaluation_software()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
