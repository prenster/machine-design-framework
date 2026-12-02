"""Integrity: the claim contract and the check lock.

Claim contract (from "Done Is Not Correct", arXiv 2611.10063): a completion claim must sit *after* a
measurement of the final state. `mdf verify` writes build/verify.json with a hash of every input file;
`mdf claimcheck` (pre-commit hook, CI) refuses when that verify is stale or failed.

Check lock (from FunCAD-Harness: "checks lost during repair"): every value that defines what a check
demands - clearances and contact windows, port tolerances, glue spec, requirement text and verification
links, SIL expectations, constraints, requirement-sourced params, stack targets, safety PLr - is hashed
per section into checks.lock. If any changes, verify FAILS (CHECK-LOCK) until the chief engineer reviews
and runs `make lock`. An agent can still change a check; it cannot do so silently.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import yaml

from .checks import FAIL, PASS, WARN, CheckResult

INPUT_GLOBS = ["*.yaml", "cad/**/*.py", "plc/**/*.st"]


# Free-text fields no check reads: editing them must not make a verify stale or trip the check lock.
TEXT_KEYS = {"note", "notes", "why", "rationale", "reason", "description", "title", "meaning", "comment", "said",
             "changes"}


def strip_text(node):
    if isinstance(node, dict):
        return {k: strip_text(v) for k, v in node.items() if k not in TEXT_KEYS}
    if isinstance(node, list):
        return [strip_text(v) for v in node]
    return node


def _content(f: Path) -> bytes:
    """What the checks read from a file: parsed YAML minus comments and free text; Python minus comments."""
    if f.suffix == ".yaml":
        try:
            return json.dumps(strip_text(yaml.safe_load(f.read_text())), sort_keys=True, default=str).encode()
        except yaml.YAMLError:
            pass
    elif f.suffix == ".py":
        import ast
        try:
            return ast.dump(ast.parse(f.read_text())).encode()
        except SyntaxError:
            pass
    return f.read_bytes().replace(b"\r\n", b"\n")


MACHINE_CONTEXT = ("machine.yaml", "requirements.yaml", "decisions.yaml")   # what a station reads from its machine


def inputs_hash(root: Path) -> str:
    """Fingerprint of what the checks read: the project's files, plus (for a station inside a machine) the
    machine-level files it depends on (modes, referenced requirements, decisions)."""
    root = Path(root)
    h = hashlib.sha256()
    files = sorted({f for g in INPUT_GLOBS for f in root.glob(g) if "build" not in f.parts})
    for f in files:
        if f.name == "checks.lock":
            continue
        h.update(f.relative_to(root).as_posix().encode())
        h.update(_content(f))
    if not (root / "machine.yaml").exists():
        from .project import find_machine
        m = find_machine(root)
        if m is not None:
            for name in MACHINE_CONTEXT:
                if (m / name).exists():
                    h.update(f"machine/{name}".encode())
                    h.update(_content(m / name))
    return h.hexdigest()


def tool_hash() -> str:
    """Fingerprint of the framework code and schemas: a result computed by other code is not reused."""
    h = hashlib.sha256()
    base = Path(__file__).resolve().parents[2]
    for f in sorted([*(base / "tools" / "mdf").glob("*.py"), *(base / "schemas").glob("*.json")]):
        h.update(f.name.encode())
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def result_rows(results) -> list[dict]:
    return [{"check": r.check_id, "status": r.status, "speed": r.speed, "summary": r.summary,
             "mode": r.data.get("mode"), "variant": r.data.get("variant"),
             "unproven": r.data.get("unproven", [])} for r in results]


def write_verify_record(root: Path, out: Path, verdict: str, results, runs=None, extra: dict | None = None) -> Path:
    statuses = sorted({r.status for r in results})
    rec = {"inputs_sha256": inputs_hash(root), "tool_sha256": tool_hash(), "verdict": verdict,
           "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "runs": runs or [],
           "checks": {s: sum(1 for r in results if r.status == s) for s in statuses},
           "results": result_rows(results)}
    if extra:
        rec.update(extra)
    path = out / "verify.json"
    path.write_text(json.dumps(rec, indent=1))
    return path


def last_record(root: Path) -> dict | None:
    p = Path(root) / "build" / "verify.json"
    return json.loads(p.read_text()) if p.exists() else None


def projects_for_files(files) -> list[Path]:
    """Every station (folder with cycle.yaml) and machine (folder with machine.yaml) containing one of the files.
    A changed station also makes its machine's verdict stale, so both are checked."""
    out = []
    for f in files:
        p = Path(f).resolve()
        if p.name in ("verify.json",) or "build" in p.parts:
            continue
        for d in [p.parent, *p.parent.parents]:
            if (d / "cycle.yaml").exists() and (d / "params.yaml").exists() and d not in out:
                out.append(d)
            if (d / "machine.yaml").exists() and d not in out:
                out.append(d)
            if (d / ".git").exists():
                break
    cwd = Path.cwd().resolve()
    return [d.relative_to(cwd) if d.is_relative_to(cwd) else d for d in out]


def claimcheck(root: Path) -> tuple[bool, str]:
    rec_path = root / "build" / "verify.json"
    if not rec_path.exists():
        return False, f"{root}: never verified - run `make verify P={root}`"
    rec = json.loads(rec_path.read_text())
    if (root / "machine.yaml").exists():
        from .machine import machine_inputs_hash
        current = machine_inputs_hash(root)
    else:
        current = inputs_hash(root)
    if rec["inputs_sha256"] != current:
        return False, f"{root}: inputs changed since the last verify ({rec['time_utc']}) - re-run verify before claiming"
    expect_fail = (root / ".mdf-expect-fail").exists()
    if rec["verdict"] == FAIL and not expect_fail:
        return False, f"{root}: last verify FAILED - fix the design before committing"
    return True, f"{root}: verify {rec['verdict']} on current inputs ({rec['time_utc']})"


# ----------------------------------------------------------------- check lock
LOCK_FORMAT = 2   # 2: free text (why/note/reason...) is not part of a check definition


def _raw_sections(proj, fmt: int = LOCK_FORMAT) -> dict:
    if getattr(proj, "is_machine", False):
        sec = json.loads(json.dumps(_machine_sections(proj), default=str))
        return strip_text(sec)
    return _station_sections(proj, fmt)


def _station_sections(proj, fmt: int = LOCK_FORMAT) -> dict:
    """Check definitions as written (expressions unevaluated, no variant overrides): one lock for all variants."""
    d = {k: v for k, v in proj.raw.items()} if proj.raw else proj.data
    lay = d["layout"]
    sec = {
        "layout.clearance": lay.get("clearance"),
        "layout.ports": lay.get("ports"),
        "layout.handoffs": lay.get("handoffs"),
        "layout.glue.spec": {k: v for k, v in (lay.get("glue") or {}).items() if k in ("bead", "gap")},
        "requirements": [{k: r[k] for k in ("id", "text", "implements", "modes", "verification") if k in r}
                         for r in d["requirements"]["requirements"]],
        "params.requirement": {k: v["value"] for k, v in d["params"]["params"].items() if v.get("source") == "requirement"},
        "sil.expectations": [{"id": s["id"], "speeds": s.get("speeds"), "cycles": s["cycles"],
                              "inject": s.get("inject"), "expect": s["expect"]}
                             for s in d.get("sil", {}).get("scenarios", [])],
        "constraints": d.get("constraints", {}).get("constraints"),
        "stacks.targets": [{"id": s["id"], "target": s["target"]} for s in d.get("stacks", {}).get("stacks", [])],
        "safety.plr": [{"id": h["id"], "S": h.get("S"), "F": h.get("F"), "P": h.get("P")}
                       for h in d.get("safety", {}).get("hazards", [])],
        "cam.limits": {aid: (a.get("cam") or {}).get("limits") for aid, a in d["cycle"]["axes"].items() if a.get("cam")},
        "cad.expectations": [{"id": b["id"], "expect": b.get("expect")} for b in d.get("assembly3d", {}).get("bodies", [])
                             if b.get("expect")],
        "acceptances": d.get("acceptances", {}).get("accepted"),
        "interfaces.timing": [{k: s.get(k) for k in ("id", "available_at_deg", "needed_by_deg", "latency_ms")}
                              for s in d.get("interfaces", {}).get("signals", [])],
        "variants": d["params"].get("variants"),
    }
    sec["modes"] = (d["params"].get("modes") if isinstance(d.get("params"), dict) else None)
    sec["timing"] = d.get("timing")
    sec = json.loads(json.dumps(sec, default=str))
    return strip_text(sec) if fmt >= 2 else sec


def _hash(v) -> str:
    return hashlib.sha256(json.dumps(v, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _sections(proj) -> dict:
    return {k: _hash(v) for k, v in _raw_sections(proj).items()}


TITLES = {
    "layout.clearance": "Clearances and allowed contacts (mm, machine-angle windows)",
    "layout.ports": "Where the product must be picked and placed, and how precisely",
    "layout.handoffs": "Product hand-offs between frames: position and velocity matching",
    "layout.glue.spec": "Glue bead position and nozzle gap",
    "requirements": "Requirements and how each is verified",
    "params.requirement": "Numbers set by requirement (speeds, margins, limits)",
    "sil.expectations": "What each PLC simulation scenario must show",
    "constraints": "Cross-spec rules",
    "stacks.targets": "Tolerance stack targets",
    "safety.plr": "Hazard risk-graph inputs (S/F/P)",
    "cam.limits": "Cam design limits",
    "cad.expectations": "Geometry the CAD must measure to",
    "acceptances": "Results the chief engineer has accepted",
    "interfaces.timing": "Host-machine signal timing budget",
    "variants": "Product size variants every check runs for",
    "modes": "Operating modes (speeds and settings per mode)",
    "timing": "Timing across cycles, stations and clocks (events and required gaps)",
    "machine.requirements": "Machine requirements and how each is verified",
    "machine.formats": "Product formats every station must handle",
    "machine.handoffs": "Hand-overs between stations: where, and how precisely",
    "machine.checks": "Machine-level rules (cross-station formulas)",
}


def _machine_sections(mp) -> dict:
    d = mp.raw
    m = d.get("machine") or {}
    return {
        "machine.requirements": [{k: r[k] for k in ("id", "text", "modes", "verification") if k in r}
                                 for r in (d.get("requirements") or {}).get("requirements", [])],
        "machine.formats": m.get("formats"),
        "modes": m.get("modes"),
        "machine.handoffs": m.get("handoffs"),
        "machine.checks": m.get("checks"),
        "timing": d.get("timing"),
    }


def _diff(a, b, path="", out=None):
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            _diff(a.get(k), b.get(k), f"{path}.{k}" if path else str(k), out)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            _diff(x, y, f"{path}[{i}]", out)
    elif a != b:
        out.append(f"{path}: {json.dumps(a, default=str)[:120]} -> {json.dumps(b, default=str)[:120]}")
    return out


def readable(proj) -> str:
    raw = _raw_sections(proj)
    lines = [f"# Check definitions: {proj.root.name}", "",
             "Everything the automated checks demand of the design. Read it as a list of promises:",
             "if something here is wrong or too loose, say so. Approving = the chief engineer runs `make lock`.",
             "After approval, any change to these values makes verify FAIL until approved again.", ""]
    for k, v in raw.items():
        if v in (None, [], {}):
            continue
        lines += [f"## {TITLES.get(k, k)}", "", "```yaml", yaml.safe_dump(v, sort_keys=False, width=110, default_flow_style=None).rstrip(), "```", ""]
    return "\n".join(lines)


def write_lock(proj, approved_by: str | None = None, keep_approval: tuple | None = None) -> Path:
    """approved_by=None writes an UNREVIEWED baseline (what Claude may write): it still detects later changes,
    but CHECK-LOCK reports that no human has approved the definitions. Only a person passes approved_by."""
    path = proj.root / "checks.lock"
    raw = _raw_sections(proj)
    body = {"_note": "Everything that defines what the checks demand. Approval = the chief engineer runs "
                     "`make lock P=... BY=\"name\"` after reading CHECKS.md. A lock without approved_by "
                     "is an unreviewed baseline.",
            "format": LOCK_FORMAT,
            "approved_by": approved_by,
            "approved_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) if approved_by else None,
            "sections": {k: _hash(v) for k, v in raw.items()},
            "values": raw}
    if keep_approval:
        body["approved_by"], body["approved_utc"] = keep_approval
    path.write_text(yaml.safe_dump(body, sort_keys=True, width=110))
    (proj.root / "CHECKS.md").write_text(readable(proj))
    return path


def check_lock(proj) -> list[CheckResult]:
    path = proj.root / "checks.lock"
    if not path.exists():
        return [CheckResult("CHECK-LOCK", WARN, "no checks.lock: check definitions are not protected",
                            ["run `make lock P=<project>` once the checks are approved"])]
    lock = yaml.safe_load(path.read_text())
    locked = lock.get("sections", {})
    old_vals = lock.get("values", {})
    fmt = lock.get("format", 1)
    raw = _raw_sections(proj, fmt)
    now = {k: _hash(v) for k, v in raw.items()}
    empty = {_hash(None), _hash([]), _hash({})}
    changed = [k for k in sorted(set(locked) | set(now))
               if locked.get(k) != now.get(k) and not (k not in locked and now.get(k) in empty)]
    covered = {}
    for d in _decisions(proj):
        for sec, h in (d.get("unlocks") or {}).items():
            if sec in changed and now.get(sec) == h:
                covered[sec] = d          # latest decision wins (file order = time order)
    open_ = [c for c in changed if c not in covered]
    cov_lines = [f"unlocked by {d['id']} ({d['by']}, {d['date']}): {TITLES.get(s, s)}. {d['meaning']}"
                 for s, d in sorted(covered.items())]
    if open_:
        det = []
        for c in open_:
            det.append(f"changed: {TITLES.get(c, c)} [{c}]")
            if c in old_vals:
                det += ["    " + x for x in _diff(old_vals.get(c), raw.get(c))[:12]]
            earlier = [d for d in _decisions(proj) if c in (d.get("unlocks") or {})]
            if earlier:
                d = earlier[-1]
                det.append(f"    {d['id']} ({d['by']}, {d['date']}) approved an earlier version of this section "
                           f"(\"{d['said']}\"); it has changed again since, so that decision no longer covers it")
        return [CheckResult("CHECK-LOCK", FAIL,
                            f"{len(open_)} check-defining sections changed with no decision from the chief engineer",
                            det + cov_lines +
                            ["if this was a design fix, put the check back. If the chief engineer has decided the "
                             "check should change, record that decision: `mdf decide <project> --by NAME --said "
                             "\"their words\" --meaning \"...\" --unlocks SECTION` (see CLAUDE.md rule 15)"])]
    if covered:
        return [CheckResult("CHECK-LOCK", PASS if lock.get("approved_by") else WARN,
                            f"{len(covered)} check-defining sections changed, each by a recorded decision",
                            cov_lines + ([] if lock.get("approved_by") else
                                         ["the rest still matches an UNREVIEWED baseline lock"]))]
    if not lock.get("approved_by"):
        return [CheckResult("CHECK-LOCK", WARN, f"{len(now)} sections match an UNREVIEWED baseline lock",
                            ["no person has approved these check definitions yet: read CHECKS.md, then "
                             "`make lock P=<project> BY=\"<name>\"`"])]
    return [CheckResult("CHECK-LOCK", PASS, f"{len(now)} check-defining sections match the lock approved by "
                                            f"{lock['approved_by']} ({lock.get('approved_utc')})")]


# ----------------------------------------------------------------- decisions
def _decisions(proj) -> list[dict]:
    """Decisions in force for a project: its own, plus its machine's (one numbering per machine)."""
    own = (proj.data.get("decisions") or {}).get("decisions") or []
    mach = (getattr(proj, "machine", None) or {}).get("decisions") or []
    return list(mach) + list(own)


def decisions_path(proj) -> Path:
    """Where `mdf decide` writes: the machine's decisions.yaml when the project sits in a machine."""
    m = getattr(proj, "machine", None)
    if m:
        return Path(m["root"]) / "decisions.yaml"
    return proj.root / "decisions.yaml"


def lock_state(proj) -> list[tuple[str, str, str]]:
    """Per check-defining section: (title, state, detail). state: locked | unlocked | CHANGED | new."""
    path = proj.root / "checks.lock"
    lock = yaml.safe_load(path.read_text()) if path.exists() else {}
    locked, old_vals = lock.get("sections", {}), lock.get("values", {})
    raw = _raw_sections(proj, lock.get("format", 1) if lock else LOCK_FORMAT)
    out = []
    for sec, v in raw.items():
        h = _hash(v)
        dec = [d for d in _decisions(proj) if (d.get("unlocks") or {}).get(sec) == h]
        if sec not in locked:
            state, det = ("new", "not in the lock yet") if v not in (None, [], {}) else ("locked", "empty")
        elif locked[sec] == h:
            state, det = "locked", f"as approved by {lock.get('approved_by') or 'nobody yet (baseline)'}"
        elif dec:
            d = dec[-1]
            state, det = "unlocked", f"by {d['id']} ({d['by']}, {d['date']}): {d['meaning']}"
        else:
            state = "CHANGED"
            det = "changed with no decision: " + "; ".join(_diff(old_vals.get(sec), v)[:4])
        out.append((TITLES.get(sec, sec), sec, state, det))
    return out


def record_decision(proj, by: str, said: str, meaning: str, unlocks: list[str], params: list[str],
                    requirements: list[str], recorded_by: str = "claude") -> tuple[dict, list[str]]:
    """Append a decision to decisions.yaml (append-only text edit, comments preserved). Returns (entry, report)."""
    path = decisions_path(proj)
    path_lock = proj.root / "checks.lock"
    lock = yaml.safe_load(path_lock.read_text()) if path_lock.exists() else {}
    old_vals = lock.get("values", {})
    raw = _raw_sections(proj)
    bad = [u for u in unlocks if u not in raw]
    if bad:
        raise ValueError(f"unknown section(s) {bad}; sections are: {', '.join(raw)}")
    if not said.strip():
        raise ValueError("--said must quote what the person said")
    existing = _decisions(proj)
    n = max([int(d["id"].split("-")[1]) for d in existing] + [0]) + 1
    entry = {"id": f"D-{n:03d}", "date": time.strftime("%Y-%m-%d"), "by": by, "said": said, "meaning": meaning}
    changes = []
    if unlocks:
        entry["unlocks"] = {u: _hash(raw[u]) for u in unlocks}
        for u in unlocks:
            changes += [f"{u}: {c}" for c in _diff(old_vals.get(u), raw[u])]
        entry["changes"] = changes or ["(no difference from the lock: records approval of the current content)"]
    if params:
        entry["params"] = params
    if requirements:
        entry["requirements"] = requirements
    entry["recorded_by"] = recorded_by
    text = path.read_text() if path.exists() else (
        "# Chief engineer decisions, recorded from the conversation. Append only: never edit or delete an entry;\n"
        "# a changed mind is a new decision with superseded_by on the old one. A decision that 'unlocks' a check\n"
        "# section covers exactly the content it was recorded against; any later change needs a new decision.\n"
        "decisions:\n")
    if "decisions:" not in text:
        text += "decisions:\n"
    block = yaml.safe_dump([entry], sort_keys=False, width=110, allow_unicode=True)
    block = "".join("  " + ln if ln.strip() else ln for ln in block.splitlines(True))
    path.write_text(text.rstrip("\n").replace("decisions: []", "decisions:") + "\n" + block)
    report = [f"Recorded {entry['id']} ({entry['date']}). {by} said: \"{said}\"",
              f"What this means: {meaning}"]
    if unlocks:
        report.append("This unlocks:")
        for u in unlocks:
            report.append(f"  - {TITLES.get(u, u)} [{u}]")
        report += [f"      {c}" for c in changes]
        report.append("Allowed from now on: exactly the content above. Any further change to these sections is "
                      "blocked again until there is a new decision.")
    else:
        report.append("This unlocks no check. It is a record (and can supply a parameter value or settle a question).")
    return entry, report


def upgrade_lock(proj) -> str:
    """Convert a format-1 lock to the current format without changing what was approved. Refuses if any
    check definition differs from the old lock: that needs a decision or an approval, not an upgrade."""
    path = proj.root / "checks.lock"
    lock = yaml.safe_load(path.read_text())
    if lock.get("format", 1) >= LOCK_FORMAT:
        return "lock is already current"
    old = _raw_sections(proj, lock.get("format", 1))
    diff = [k for k, v in old.items() if lock["sections"].get(k) not in (None, _hash(v))]
    if diff:
        return "NOT UPGRADED: these sections changed since the lock: " + ", ".join(diff)
    write_lock(proj, None, (lock.get("approved_by"), lock.get("approved_utc")))
    return f"lock upgraded to format {LOCK_FORMAT}; approval kept ({lock.get('approved_by') or 'unreviewed baseline'})"
