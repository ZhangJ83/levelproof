"""Derive private Spark repair inputs from a registered and audited holdout."""
from __future__ import annotations

import argparse
from pathlib import Path

from core.schema import ConfirmedRepairPayload
from eval.benchmark_v2.annotation import audit_holdout, sha, write_new
from eval.benchmark_v2.protocol import load_manifest, task_level


def export_requests(manifest_path: Path, expected_sha256: str, dev_path: Path,
                    custody: Path, destination: Path) -> str:
    manifest, digest = load_manifest(manifest_path, expected_sha256)
    if manifest.split != "holdout":
        raise ValueError("The Spark holdout export requires a sealed holdout manifest")
    audit = audit_holdout(manifest, manifest_path, digest, dev_path, custody)
    tasks = []
    for task in manifest.tasks:
        payload = ConfirmedRepairPayload(level=task_level(manifest, task), predicates=task.predicates,
                                         max_nodes=task.max_nodes, intent=task.intent)
        tasks.append({"task_id": task.task_id, "request": payload.model_dump(mode="json")})
    write_new(destination, {"scope": "sealed_holdout", "custody_audit": audit, "tasks": tasks})
    return sha(destination.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--dev-manifest", type=Path, required=True)
    parser.add_argument("--custody", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = export_requests(args.manifest, args.expected_sha256, args.dev_manifest, args.custody, args.out)
    print(f"Spark request SHA-256 {result}")


if __name__ == "__main__":
    main()

