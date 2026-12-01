"""Check a private, unlabeled holdout before distributing it to human reviewers."""
from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path

from core.patcher import apply_patch
from eval.benchmark_v2.annotation import ReviewCorpus, parse_document, read_json, write_new
from eval.benchmark_v2.protocol import load_manifest, task_level, topology_hash
from eval.benchmark_v2.reviewer_packet import export_packet


def check_corpus(corpus: ReviewCorpus, dev) -> None:
    if dev.split != "dev":
        raise ValueError("The reference partition must be development data")
    overlap = dev.levels.keys() & corpus.levels.keys()
    if overlap:
        raise ValueError(f"Overlapping development map identifiers: {sorted(overlap)}")
    dev_geometry = {topology_hash(level) for level in dev.levels.values()}
    dev_geometry.update(topology_hash(task_level(dev, task)) for task in dev.tasks)
    for name, level in corpus.levels.items():
        if topology_hash(level) in dev_geometry:
            raise ValueError(f"Candidate base map overlaps the development partition: {name}")
    for task in corpus.tasks:
        changed, _ = apply_patch(corpus.levels[task.map_id], task.mutation)
        if topology_hash(changed) in dev_geometry:
            raise ValueError(f"Candidate mutation overlaps the development partition: {task.task_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--dev-manifest", type=Path, required=True)
    parser.add_argument("--dev-manifest-sha256", required=True)
    parser.add_argument("--reviewer-out", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        dev, dev_digest = load_manifest(args.dev_manifest, args.dev_manifest_sha256)
        raw = args.corpus.read_bytes()
        digest = sha256(raw).hexdigest()
        corpus = parse_document(raw, ReviewCorpus)
        check_corpus(corpus, dev)
        export_packet(args.corpus, args.reviewer_out)
        files = {path.name: sha256(path.read_bytes()).hexdigest()
                 for path in sorted(args.reviewer_out.iterdir())}
        export = (args.reviewer_out / "inputs.json").read_bytes()
        if read_json(export)["corpus_sha256"] != digest:
            raise ValueError("Corpus bytes changed during reviewer export")
        write_new(args.receipt, {"scope": "unlabeled intake, no scoring or adjudication",
                                 "corpus_sha256": digest, "dev_manifest_sha256": dev_digest,
                                 "disjoint_base_maps": len(corpus.levels),
                                 "disjoint_mutated_tasks": len(corpus.tasks),
                                 "reviewer_packet_sha256": files})
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
