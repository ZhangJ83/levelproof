from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from adapters.godot.extractor import ScopeInsufficient, extract_scene

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "examples/signal_dispatch"
SCENE = "res://levels/dispatch.tscn"


def runtime_pin() -> str:
    return (PROJECT / ".levelproof/runtime.sha256").read_text(encoding="utf-8").strip()


def test_independent_runtime_is_explicit_and_hash_bound(tmp_path):
    digest = sha256((PROJECT / "game.gd").read_text(encoding="utf-8-sig").encode("utf-8")).hexdigest()
    assert digest == runtime_pin()
    with pytest.raises(ScopeInsufficient, match="outside the verified adapter profile"):
        extract_scene(PROJECT, SCENE)

    level, identity = extract_scene(PROJECT, SCENE, approved_script_sha256=digest)
    assert level.level_id == "dispatch-yard" and identity["runtime_profile_sha256"] == digest

    fixture = tmp_path / "project"
    shutil.copytree(PROJECT, fixture, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    with (fixture / "game.gd").open("a", encoding="utf-8") as stream:
        stream.write("\n# Edited runtime")
    with pytest.raises(ScopeInsufficient, match="outside the verified adapter profile"):
        extract_scene(fixture, SCENE, approved_script_sha256=digest)


def test_second_game_queues_moves_until_dispatch_in_godot(tmp_path):
    binary = os.getenv("LEVELPROOF_GODOT_BIN")
    if not binary:
        pytest.skip("Godot executable not configured")
    env = os.environ | {"APPDATA": str(tmp_path)} if os.name == "nt" else None
    command = [binary, "--headless", "--path", str(PROJECT), "--log-file", str(tmp_path / "godot.log"),
               "--script", str(ROOT / "tests/signal_dispatch_input.gd")]
    execution = subprocess.run(command, capture_output=True, text=True, timeout=20, env=env, check=True)
    result = next(json.loads(line) for line in execution.stdout.splitlines() if line.startswith("{"))
    assert result["queued_moves"] == 6
    assert result["before"]["pos"] == [1, 3] and result["before"]["energy"] == 9
    assert result["after"]["goal_reached"] and result["after"]["opened_doors"] == ["delivery-gate"]

