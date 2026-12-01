"""Build the standalone Signal Dispatch onboarding bundle from trusted local sources."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("cli.py", "scenarios.py", "requirements.txt", "LICENSE", "deploy/ci_check.py",
           "deploy/ci_gate.py", "deploy/gate_readiness.py", "addons/levelproof_runner/runner.gd",
           "examples/signal_dispatch/verify.py", "deploy/ci/README.md",
           "deploy/ci/github-observe.yml", "deploy/ci/gitlab-observe.yml")


def make(output: Path) -> None:
    game = ROOT / "examples/signal_dispatch"
    approved = (game / ".levelproof/runtime.sha256").read_text(encoding="utf-8").strip()
    if sha256((game / "game.gd").read_bytes()).hexdigest() != approved:
        raise ValueError("Signal Dispatch runtime differs from the approved digest")
    verifier = set(SOURCES)
    for pattern in ("adapters/godot/*.py", "agent/*.py", "core/*.py", "maps/*.json"):
        verifier.update(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern))
    files = {f"verifier/{name}": (ROOT / name).read_bytes() for name in verifier}
    for name in ("game.gd", "project.godot", "export_presets.cfg", "levels/dispatch.tscn",
                 "levels/dispatch-rules.json", ".levelproof/contracts/dispatch-yard.yaml",
                 ".levelproof/runtime.sha256"):
        files[f"game/{name}"] = (game / name).read_bytes()
    files["game/.gitignore"] = (ROOT / ".gitignore").read_bytes()
    files["README.md"] = (game / "ONBOARDING.md").read_bytes()
    files["manifest.json"] = (json.dumps({
        "scope": "Signal Dispatch local onboarding release",
        "approved_game_script_sha256": approved,
        "files": {name: sha256(raw).hexdigest() for name, raw in sorted(files.items())}
    }, indent=2) + "\n").encode()
    with ZipFile(output, "x") as archive:
        for name, raw in sorted(files.items()):
            archive.writestr(ZipInfo(name), raw, ZIP_DEFLATED)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    make(parser.parse_args().out)
