"""Preview or persist missing stable IDs on supported LevelProof scene markers."""
from __future__ import annotations

import argparse
from codecs import BOM_UTF8
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile

from adapters.godot.extractor import MARKER, ScopeInsufficient, extract_scene, resource_path, suggested_marker_id


def add_missing_ids(source: bytes, scene: str) -> tuple[bytes, list[dict]]:
    lines = source.decode("utf-8-sig").splitlines(keepends=True)
    additions = {}
    patches = []
    blocks = [index for index, line in enumerate(lines) if line.lstrip().startswith("[")]
    for start, stop in zip(blocks, [*blocks[1:], len(lines)]):
        marker = MARKER.fullmatch(lines[start].strip())
        if not marker or any(line.lstrip().startswith("metadata/lp_id = ") for line in lines[start + 1:stop]):
            continue
        name = marker[1]
        stable_id = suggested_marker_id(scene, name)
        newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
        additions[start] = f'metadata/lp_id = "{stable_id}"{newline}'
        patches.append({"node_path": name, "line": start + 1, "lp_id": stable_id})
    if not additions:
        return source, patches
    updated = "".join(line + additions.get(index, "") for index, line in enumerate(lines))
    encoding = "utf-8-sig" if source.startswith(BOM_UTF8) else "utf-8"
    return updated.encode(encoding), patches


def apply_scene(project: Path, scene: str, *, apply: bool = False, expected_sha256: str | None = None,
                approved_script_sha256: str | None = None) -> dict:
    path = resource_path(project, scene)
    source = path.read_bytes()
    baseline = sha256(source).hexdigest()
    if apply and expected_sha256 != baseline:
        raise ValueError("CONFLICT_STALE_SCENE: expected SHA-256 must match the current source")
    updated, patches = add_missing_ids(source, scene)
    extract_scene(project, scene, approved_script_sha256=approved_script_sha256, scene_bytes=updated)
    if apply and patches:
        atomic_write(path, updated, baseline)
    return {"status": "APPLIED" if apply and patches else "READY_TO_APPLY" if patches else "NO_CHANGES",
            "scene": scene, "before_sha256": baseline, "after_sha256": sha256(updated).hexdigest(), "added": patches}


def atomic_write(path: Path, content: bytes, expected: str) -> None:
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        shutil.copymode(path, temporary)
        if sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("CONFLICT_STALE_SCENE: source changed after validation")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--scene", required=True, help="Godot res:// path of a local scene")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-scene-sha256")
    parser.add_argument("--approved-script-sha256")
    args = parser.parse_args()
    if args.apply and not args.expected_scene_sha256:
        parser.error("--apply requires --expected-scene-sha256 from the preview")
    try:
        outcome = apply_scene(args.project, args.scene, apply=args.apply, expected_sha256=args.expected_scene_sha256,
                              approved_script_sha256=args.approved_script_sha256)
        code = 0
    except ScopeInsufficient as error:
        outcome, code = error.as_report(), 2
    except (OSError, ValueError) as error:
        outcome, code = {"status": "TAGGING_REFUSED", "diagnostic": str(error)}, 2
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    raise SystemExit(code)


if __name__ == "__main__":
    main()

