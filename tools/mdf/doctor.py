"""`mdf doctor`: is this install able to do the work? Plain-language answers, no fixes applied."""
from __future__ import annotations

import importlib
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ["numpy", "yaml", "jsonschema", "shapely", "scipy", "lark", "trimesh", "fcl", "manifold3d",
            "build123d", "matplotlib", "pytest"]


def doctor() -> int:
    bad = 0
    print(f"framework folder: {ROOT}")
    missing = []
    for m in PACKAGES:
        try:
            importlib.import_module(m)
        except Exception:  # noqa: BLE001
            missing.append(m)
    if missing:
        bad += 1
        print(f"[NO ] Python packages missing: {', '.join(missing)}  ->  python mdf.py install")
    else:
        print("[ok ] Python packages")
    print("[ok ] ffmpeg (for videos)" if shutil.which("ffmpeg") else
          "[-- ] ffmpeg not found: videos (mdf animate) will not work. Windows: winget install ffmpeg")
    try:
        hp = subprocess.run(["git", "config", "core.hooksPath"], cwd=ROOT, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL).stdout.strip()
    except OSError:
        hp = ""
    if hp == ".githooks":
        print("[ok ] commit hook installed (no commit without a current verify)")
    else:
        bad += 1
        print("[NO ] commit hook not installed  ->  python mdf.py hooks")
    agent = ROOT / ".claude" / "agents" / "gate-reviewer.md"
    here = Path(os.getcwd()).resolve()
    if not agent.exists():
        bad += 1
        print("[NO ] .claude/agents/gate-reviewer.md is missing")
    elif here != ROOT:
        print(f"[-- ] Claude Code loads project agents from the folder it was started in. You are in {here};\n"
              f"      start Claude Code in {ROOT} so the gate-reviewer agent exists. Otherwise CLAUDE.md rule 19's\n"
              f"      fallback applies (a general agent given gate-reviewer.md as its instructions).")
    else:
        print("[ok ] gate-reviewer agent file present; Claude Code started here will offer it as an agent type")
    print("OK" if not bad else f"{bad} problem(s) above")
    return 1 if bad else 0
