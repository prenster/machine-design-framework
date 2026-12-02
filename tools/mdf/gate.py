"""`mdf gate G2 <station or machine>`: what is still owed before a gate, in plain language.

It never says a gate is passed. Gates belong to the chief engineer; this is his checklist.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import yaml

from .project import SCHEMA_DIR, load

GATES = ["G0", "G1", "G2", "G3", "G4", "G5"]


def _yaml(p: Path, schema: str | None = None) -> dict:
    if not p.exists():
        return {}
    doc = yaml.safe_load(p.read_text()) or {}
    if schema:
        jsonschema.validate(doc, json.loads((SCHEMA_DIR / f"{schema}.schema.json").read_text()))
    return doc


def _by(gate: str, g: str | None) -> bool:
    return g is not None and GATES.index(g) <= GATES.index(gate)


def readiness(root: Path, gate: str) -> list[str]:
    from .integrity import claimcheck, last_record, lock_state
    root = Path(root)
    is_machine = (root / "machine.yaml").exists()
    stations = []
    if is_machine:
        mdoc = _yaml(root / "machine.yaml")
        stations = [(s["id"], root / s["path"]) for s in mdoc.get("stations", [])]
        name = mdoc.get("machine", {}).get("name", root.name)
    else:
        stations = [(root.name, root)]
        name = root.name
    owed: list[str] = []
    out = [f"GATE {gate}: what is still owed for {name}",
           "(This list does not pass the gate. The chief engineer decides, after the gate reviewer's report.)", ""]

    # 1. verify
    out.append("1. Checks")
    rec = last_record(root)
    ok, msg = claimcheck(root)
    if rec is None:
        out.append("   - never verified: run `python mdf.py verify " + str(root) + "`")
        owed.append("verify")
    else:
        stale = "inputs changed since" in msg
        out.append(f"   - last verify {rec['time_utc']}: {rec['verdict']}" + ("  (OUT OF DATE: re-run verify)" if stale else ""))
        owed += ["verify is out of date"] if stale else []
        rows = list(rec.get("results", [])) + [r for r in rec.get("station_results", [])]
        fails = sorted({f"{r.get('station', '')}{':' if r.get('station') else ''}{r['check']}" for r in rows
                        if r["status"] == "FAIL"})
        if fails:
            out.append(f"   - FAILING: {', '.join(fails)}")
            owed.append(f"{len(fails)} failing checks")
        nv = [r for r in rows if r["status"] == "NOT VERIFIED"]
        if nv:
            settle = {}
            for r in nv:
                for g in r.get("unproven", []):
                    m = re.search(r"bench test (PT-[0-9]+)", g)
                    pre = re.match(r"^([a-z_0-9]+): ", g)          # machine-level guesses name their station
                    st = r.get("station") or (pre.group(1) if pre else None)
                    body = g[pre.end():] if pre else g
                    key = (f"{st}:" if st else "") + (m.group(1) if m else body.split(":")[0])
                    settle.setdefault(key, set()).add(r["check"])
            out.append(f"   - {len(nv)} results found no problem but rest on unconfirmed numbers (NOT VERIFIED). "
                       "Settled by:")
            out += [f"       {k}: {len(v)} checks" for k, v in sorted(settle.items(), key=lambda kv: -len(kv[1]))[:10]]
            if GATES.index(gate) >= GATES.index("G2"):
                owed.append(f"{len(nv)} NOT VERIFIED results (G2 onward: the simulation must be trusted)")

    # 2. bench tests
    out += ["", "2. Bench tests"]
    any_t = False
    for sid, sroot in stations + ([("machine", root)] if is_machine else []):
        for t in _yaml(sroot / "tests.yaml").get("tests", []) or []:
            if t.get("status") == "done":
                continue
            g = t.get("needed_by_gate")
            cost = f"${t['est_cost_usd']:g}" if t.get("est_cost_usd") is not None else "cost ?"
            buy = f", needs buying: {t['purchase']}" if t.get("needs_purchase") else ""
            line = f"   - {sid}:{t['id']} {t['title']} ({cost}{buy})"
            if _by(gate, g):
                out.append(line + f"  <- needed by {g}")
                owed.append(f"{sid}:{t['id']}")
                any_t = True
            elif g is None:
                out.append(line + "  (not tied to a gate: say which gate needs it)")
                any_t = True
    if not any_t:
        out.append("   - none owed")

    # 3. questions
    out += ["", "3. Open questions"]
    qs = []
    for sid, d in [("machine" if is_machine else root.name, root)] + (stations if is_machine else []):
        for q in _yaml(d / "questions.yaml", "questions").get("questions", []) or []:
            if q.get("status") == "open":
                qs.append((sid, q))
    for sid, q in qs:
        blocking = _by(gate, q.get("blocks"))
        out.append(f"   - {q['id']} {q['text']}" + (f"  <- blocks {q['blocks']}" if blocking else
                                                      f"  (blocks {q.get('blocks', 'no gate named')})"))
        if blocking or q.get("blocks") is None:
            owed.append(q["id"])
    if not qs:
        out.append("   - none open")

    # 4. review findings
    out += ["", "4. Review findings still open"]
    fs = [f for f in _yaml(root / "reviews.yaml", "reviews").get("findings", []) or []
          if f.get("status") == "open" and _by(gate, f.get("gate"))]
    for f in fs:
        out.append(f"   - {f['id']} [{f['severity']}] {f['text']}" + (f" ({f['where']})" if f.get("where") else ""))
        owed.append(f["id"])
    if not fs:
        out.append("   - none open" + ("" if (root / "reviews.yaml").exists() else
                                       " (no reviews.yaml yet: has the gate reviewer run for this gate?)"))
        if not (root / "reviews.yaml").exists() and GATES.index(gate) >= 1:
            owed.append("gate review not recorded")

    # 5. check definitions
    out += ["", "5. Check definitions (the lock)"]
    for sid, sroot in ([("machine", root)] if is_machine else []) + stations:
        lockf = sroot / "checks.lock"
        if not lockf.exists():
            out.append(f"   - {sid}: no lock yet: the chief engineer reviews CHECKS.md and approves")
            owed.append(f"{sid}: no lock")
            continue
        approver = (yaml.safe_load(lockf.read_text()) or {}).get("approved_by")
        try:
            proj = load(sroot) if sid != "machine" else __import__("mdf.machine", fromlist=["load_machine"]).load_machine(sroot)
            states = lock_state(proj)
        except Exception as e:  # noqa: BLE001
            out.append(f"   - {sid}: cannot read: {e}")
            continue
        changed = [t for t, _, st, _ in states if st in ("CHANGED", "new")]
        unlocked = [f"{t} ({d})" for t, _, st, d in states if st == "unlocked"]
        if not approver:
            out.append(f"   - {sid}: never approved by a person (unreviewed baseline)")
            owed.append(f"{sid}: lock not approved")
        if changed:
            out.append(f"   - {sid}: changed with no decision: {', '.join(changed)}")
            owed.append(f"{sid}: {len(changed)} unapproved check changes")
        for u in unlocked:
            out.append(f"   - {sid}: unlocked by decision: {u}  (review at this gate)")
        if approver and not changed:
            out.append(f"   - {sid}: approved by {approver}" + (f", {len(unlocked)} later decisions" if unlocked else ""))

    # 6. lookups, downloads, quotes
    out += ["", "6. Things to look up, download or quote first"]
    from .actions import build as build_actions
    n = 0
    for sid, sroot in stations:
        try:
            acts = [a for a in build_actions(load(sroot), []) if a.blocks_by(gate) and a.kind != "TEST"]
        except Exception:  # noqa: BLE001
            continue
        for a in acts[:12]:
            out.append(f"   - {sid}: [{a.kind}] {a.item}: {a.why}")
            n += 1
        owed += [f"{sid}:{a.kind}:{a.item}" for a in acts]
    if not n:
        out.append("   - none")

    out += ["", f"OWED BEFORE {gate}: {len(owed)} item(s)." if owed else
            f"Nothing on this list is owed before {gate}. Whether {gate} passes is the chief engineer's decision."]
    return out
