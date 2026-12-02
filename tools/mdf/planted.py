"""verify-broken must not merely FAIL: every planted fault in FAULTS.md must be caught by a check it names."""
from __future__ import annotations

import json
import re
from pathlib import Path

ID = re.compile(r"[A-Z][A-Z0-9]+(?:-[A-Z0-9*]+)+|\b[A-Z]{3,}\b")


def check_planted(project: Path) -> list[str]:
    """Faults whose named checks did not FAIL or WARN in the project's last verify record."""
    rec = json.loads((project / "build" / "verify.json").read_text())
    worst: dict[str, int] = {}
    for r in rec.get("results", []):
        worst[r["check"]] = max(worst.get(r["check"], 0), {"FAIL": 2, "WARN": 1}.get(r["status"], 0))
    missed = []
    for f, caught in re.findall(r"^\| (F\d+) \|[^|]*\|[^|]*\| (.*?) \|", (project / "FAULTS.md").read_text(), re.M):
        names = [n.rstrip("*") for n in ID.findall(caught)]
        if not any(k.startswith(n) and v >= 1 for n in names for k, v in worst.items()):
            missed.append(f"{f} (should be caught by {caught})")
    return missed
