from pathlib import Path

import pytest

from core.patcher import apply_patch
from eval.benchmark_v2.author_review import create_corpus
from eval.benchmark_v2.protocol import load_manifest, topology_hash
from eval.holdout_preflight import check_corpus


def test_blind_preflight_rejects_base_and_evaluated_mutation_overlap_before_labels():
    corpus = create_corpus(7204)
    dev, _ = load_manifest(Path("eval/benchmark_v2/dev.json"))
    check_corpus(corpus, dev)
    base_geometries = {topology_hash(level) for level in corpus.levels.values()}
    base = next(iter(corpus.levels.values()))
    changed = next(level for task in corpus.tasks
                   if topology_hash(level := apply_patch(corpus.levels[task.map_id], task.mutation)[0])
                   not in base_geometries)
    for level, message in ((base, "base map overlaps"), (changed, "mutation overlaps")):
        counterfeit = dev.model_copy(update={"levels": {**dev.levels, "overlap-control": level}})
        with pytest.raises(ValueError, match=message):
            check_corpus(corpus, counterfeit)
