from codecs import BOM_UTF8
from pathlib import Path
import shutil

import pytest

from adapters.godot.extractor import ScopeInsufficient, extract_scene
from core.patcher import level_sha256
from godot_tag_ids import apply_scene


PILOT = Path(__file__).resolve().parents[1] / "pilot" / "godot"
AMBER = "res://levels/amber.tscn"


def make_project(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(PILOT, project, ignore=shutil.ignore_patterns(".godot"))
    return project, project / "levels" / "amber.tscn"


def test_only_missing_ids_are_added_and_renaming_preserves_the_id(tmp_path):
    project, scene = make_project(tmp_path)
    original_hash = level_sha256(extract_scene(project, AMBER)[0])
    text = scene.read_text(encoding="utf-8").replace('metadata/lp_id = "T_0_0"\n', "", 1)
    source = BOM_UTF8 + text.replace("\n", "\r\n").encode("utf-8")
    scene.write_bytes(source)
    with pytest.raises(ScopeInsufficient) as error:
        extract_scene(project, AMBER)
    preview = apply_scene(project, AMBER)
    assert scene.read_bytes() == source
    entry, = preview["added"]
    assert entry["lp_id"] == error.value.locations[0]["suggested_lp_id"]
    assert entry["node_path"] == "T_0_0" and preview["status"] == "READY_TO_APPLY"

    with pytest.raises(ValueError, match="CONFLICT_STALE_SCENE"):
        apply_scene(project, AMBER, apply=True, expected_sha256="0" * 64)
    old_hash = preview["before_sha256"]
    result = apply_scene(project, AMBER, apply=True, expected_sha256=old_hash)
    encoded = scene.read_bytes()
    added = f'metadata/lp_id = "{entry["lp_id"]}"\r\n'.encode("utf-8")
    assert result["status"] == "APPLIED" and encoded.replace(added, b"", 1) == source
    assert level_sha256(extract_scene(project, AMBER)[0]) == original_hash
    scene.write_bytes(encoded.replace(b'name="T_0_0"', b'name="WallRenamed"', 1))
    assert apply_scene(project, AMBER)["status"] == "NO_CHANGES"
    assert added in scene.read_bytes()


def test_existing_duplicate_id_is_rejected_without_writing(tmp_path):
    project, scene = make_project(tmp_path)
    source = scene.read_bytes().replace(b'lp_id = "T_1_0"', b'lp_id = "T_0_0"', 1)
    scene.write_bytes(source)
    with pytest.raises(ScopeInsufficient, match="unique stable lp_id"):
        apply_scene(project, AMBER)
    assert scene.read_bytes() == source

