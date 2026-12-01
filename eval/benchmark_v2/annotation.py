"""Review inputs without reference answers, then bind a blind benchmark to real submissions."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.patcher import apply_patch, validate_patch_placement
from core.schema import Level, PatchProposal, Predicate
from eval.benchmark_v2.protocol import HOLDOUT_COUNTS, Manifest, assert_partitions_disjoint, load_manifest, topology_hash

Verdict = Literal["PASS", "FAIL_INTENT", "FAIL_DEADLOCK", "FAIL_LOCK", "FAIL_BUDGET", "FAIL_PATCH_INVALID", "UNKNOWN"]
Digest = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1)
    map_id: str
    tags: list[str]
    intent: str = Field(min_length=1)
    mutation: PatchProposal
    max_nodes: int = Field(default=150_000, ge=0)


class ReviewCorpus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    levels: dict[str, Level]
    tasks: list[ReviewTask]

    @model_validator(mode="after")
    def verify_inputs(self):
        if len(self.levels) != 20 or len(self.tasks) != 80:
            raise ValueError("Review corpus needs twenty maps and eighty tasks")
        if len({task.task_id for task in self.tasks}) != 80:
            raise ValueError("Task IDs must be unique")
        if any(level.level_id != map_id for map_id, level in self.levels.items()):
            raise ValueError("Map ID and level ID must agree")
        if len({topology_hash(level) for level in self.levels.values()}) != 20:
            raise ValueError("Review map geometry repeats")
        usage = Counter(task.map_id for task in self.tasks)
        if usage != {map_id: 4 for map_id in self.levels}:
            raise ValueError("Every map requires four tasks")
        for task in self.tasks:
            if len(task.tags) != len(set(task.tags)):
                raise ValueError(f"{task.task_id}: repeated tags")
            if not task.mutation.operations:
                raise ValueError(f"{task.task_id}: mutation has no operations")
            base = self.levels[task.map_id]
            errors = validate_patch_placement(base, task.mutation)
            if errors:
                raise ValueError(f"{task.task_id}: invalid mutation: {errors}")
            if apply_patch(base, task.mutation)[0] == base:
                raise ValueError(f"{task.task_id}: mutation does not change the map")
        if Counter(tag for task in self.tasks for tag in task.tags) != HOLDOUT_COUNTS:
            raise ValueError("Review corpus tags do not match the registered coverage")
        return self


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_verdict: Verdict
    predicates: list[Predicate] = Field(min_length=1)
    reasoning: str = Field(min_length=1)

    def gold(self) -> dict:
        return {"expected_verdict": self.expected_verdict,
                "predicates": [predicate.model_dump(mode="json") for predicate in self.predicates]}


class LabelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participant_id: str = Field(min_length=1)
    corpus_sha256: str = Digest
    labels: dict[str, Label]

    @model_validator(mode="after")
    def validate_identity(self):
        if not self.participant_id.strip() or self.participant_id != self.participant_id.strip():
            raise ValueError("Use a nonempty participant ID with no surrounding whitespace")
        return self


class Adjudication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participant_id: str = Field(min_length=1)
    corpus_sha256: str = Digest
    first_label_sha256: str = Digest
    second_label_sha256: str = Digest
    resolutions: dict[str, Label]


def sha(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def write_new(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as text:
        json.dump(value, text, indent=2, ensure_ascii=False)
        text.write("\n")


def validate_label(task: ReviewTask, label: Label, level: Level) -> None:
    if not label.reasoning.strip():
        raise ValueError(f"{task.task_id}: missing reasoning")
    for predicate in label.predicates:
        if predicate.schema_version != "2.0":
            raise ValueError(f"{task.task_id}: label uses a legacy predicate")
        missing = set(predicate.referenced_zones()) - level.zones.keys()
        if missing:
            raise ValueError(f"{task.task_id}: unknown zones {sorted(missing)}")


def read_json(payload: bytes):
    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key {key!r}")
            result[key] = value
        return result
    return json.loads(payload, object_pairs_hook=no_duplicate_keys)


def parse_document(payload: bytes, model):
    return model.model_validate(read_json(payload))


def collect(corpus_path: Path, first_path: Path, second_path: Path):
    corpus_bytes, first_bytes, second_bytes = [path.read_bytes() for path in (corpus_path, first_path, second_path)]
    corpus = parse_document(corpus_bytes, ReviewCorpus)
    identity = {"corpus_sha256": sha(corpus_bytes), "first_label_sha256": sha(first_bytes), "second_label_sha256": sha(second_bytes)}
    first, second = (parse_document(payload, LabelSubmission) for payload in (first_bytes, second_bytes))
    if first.participant_id.casefold() == second.participant_id.casefold():
        raise ValueError("Reviewer submissions must come from separate participant IDs")
    for submission in (first, second):
        if submission.corpus_sha256 != identity["corpus_sha256"]:
            raise ValueError("Reviewer used a different corpus")
        if submission.labels.keys() != {task.task_id for task in corpus.tasks}:
            raise ValueError("Reviewer label IDs must exactly match the corpus")
        for task in corpus.tasks:
            validate_label(task, submission.labels[task.task_id], corpus.levels[task.map_id])
    return corpus, first, second, identity


def disagreements(first: LabelSubmission, second: LabelSubmission) -> list[str]:
    def canonical(label: Label):
        # The conjunction is independent of predicate list order.
        gold = label.gold()
        gold["predicates"] = sorted(json.dumps(p, sort_keys=True) for p in gold["predicates"])
        return gold
    return sorted(case for case in first.labels if canonical(first.labels[case]) != canonical(second.labels[case]))


def seal(corpus, first, second, identity, decision: Adjudication, dev: Manifest) -> Manifest:
    if any(getattr(decision, field) != value for field, value in identity.items()):
        raise ValueError("Adjudication does not match the current submissions")
    ids = [first.participant_id, second.participant_id, decision.participant_id]
    if len({item.strip().casefold() for item in ids}) != 3 or not decision.participant_id.strip():
        raise ValueError("The adjudicator must be a third participant")
    if decision.resolutions.keys() != set(disagreements(first, second)):
        raise ValueError("Adjudication must resolve every disagreement exactly once")
    tasks, gold = [], {}
    for task in corpus.tasks:
        label = decision.resolutions.get(task.task_id, first.labels[task.task_id])
        validate_label(task, label, corpus.levels[task.map_id])
        benign = "benign_tuning_control" in task.tags
        boundary = "budget_boundary_unknown" in task.tags
        if benign and label.expected_verdict != "PASS":
            raise ValueError(f"{task.task_id}: reviewer found that a negative control is not compliant")
        if boundary and label.expected_verdict != "UNKNOWN":
            raise ValueError(f"{task.task_id}: reviewer found this is not a budget-boundary case")
        if not (benign or boundary) and not label.expected_verdict.startswith("FAIL"):
            raise ValueError(f"{task.task_id}: reviewers did not confirm a violation in the planned violation case")
        gold[task.task_id] = label.gold()
        tasks.append({**task.model_dump(mode="json"), **gold[task.task_id]})
    labels_hash = sha(json.dumps(gold, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())
    receipt = {"first_annotator": ids[0], "second_annotator": ids[1], "adjudicator": ids[2],
               "first_label_sha256": identity["first_label_sha256"], "second_label_sha256": identity["second_label_sha256"],
               "adjudicated_label_sha256": labels_hash}
    manifest = Manifest(split="holdout", levels=corpus.levels, tasks=tasks, annotation_receipt=receipt)
    assert_partitions_disjoint(dev, manifest)
    return manifest


def holdout_document(manifest: Manifest) -> dict:
    data = manifest.model_dump(mode="json")
    for task in data["tasks"]:
        task["tags"].sort()
    return data


def seal_receipt(identity: dict, holdout_hash: str, decision_bytes: bytes, dev_hash: str, disputed: int) -> dict:
    return {**identity, "holdout_sha256": holdout_hash, "adjudication_sha256": sha(decision_bytes),
            "dev_manifest_sha256": dev_hash, "agreements": 80 - disputed, "adjudicated": disputed}


def audit_holdout(manifest: Manifest, manifest_path: Path, registered_hash: str, dev_path: Path,
                  custody: Path) -> dict:
    """Verify that the registered holdout can be rebuilt from the original three submissions."""
    if sha(manifest_path.read_bytes()) != registered_hash:
        raise ValueError("Holdout bytes changed after registration")
    corpus, first, second, identity = collect(custody / "corpus.json", custody / "first.json", custody / "second.json")
    decision_bytes = (custody / "adjudication.json").read_bytes()
    decision = parse_document(decision_bytes, Adjudication)
    dev, dev_hash = load_manifest(dev_path)
    rebuilt = seal(corpus, first, second, identity, decision, dev)
    if holdout_document(rebuilt) != holdout_document(manifest):
        raise ValueError("Registered holdout disagrees with the adjudicated source submissions")
    expected = seal_receipt(identity, registered_hash, decision_bytes, dev_hash, len(disagreements(first, second)))
    archived_seal = (manifest_path.parent / "seal.json").read_bytes()
    if read_json(archived_seal) != expected:
        raise ValueError("Seal receipt disagrees with the registered holdout or source evidence")
    return {**expected, "seal_sha256": sha(archived_seal)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("worklist", "seal"))
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--first", type=Path, required=True)
    parser.add_argument("--second", type=Path, required=True)
    parser.add_argument("--adjudication", type=Path)
    parser.add_argument("--dev-manifest", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    corpus, first, second, identity = collect(args.corpus, args.first, args.second)
    different = disagreements(first, second)
    if args.stage == "worklist":
        write_new(args.out, {**identity, "agreements": len(corpus.tasks) - len(different),
                             "disagreements": {case: {"first": first.labels[case].model_dump(mode="json"),
                                                       "second": second.labels[case].model_dump(mode="json")} for case in different}})
        return
    if not args.adjudication or not args.dev_manifest:
        parser.error("seal requires --adjudication and --dev-manifest")
    decision_bytes = args.adjudication.read_bytes()
    decision = parse_document(decision_bytes, Adjudication)
    dev, dev_hash = load_manifest(args.dev_manifest)
    manifest = seal(corpus, first, second, identity, decision, dev)
    args.out.mkdir(parents=True, exist_ok=False)
    path = args.out / "holdout.json"
    write_new(path, holdout_document(manifest))
    write_new(args.out / "seal.json", seal_receipt(identity, sha(path.read_bytes()), decision_bytes,
                                                   dev_hash, len(different)))


if __name__ == "__main__":
    main()

