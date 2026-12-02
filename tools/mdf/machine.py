"""Machine level: one verify for the whole machine.

`mdf verify machines/<m>` runs
  1. every station (each over all its operating modes x formats); a station unchanged since its last verify,
     with the same framework code, is reused instead of re-run (`--no-reuse` forces a re-run);
  2. the machine-level checks, for every mode x format:
     M-STATIONS  every station exists, handles every machine format, and runs at the machine's speeds
     M-HANDOFF   hand-over points between stations coincide in machine coordinates
     M-<rule>    machine-level formulas across stations (machine.yaml `checks:`)
     T-<rel>     timing across cycles, stations and clocks (timing.yaml)
     REQ-ALLOC   every machine requirement is carried out by a station, a machine check, a test or a review
     CHECK-LOCK  machine-level check definitions unchanged, or changed by a recorded decision
and gives one verdict, recorded in machines/<m>/build/verify.json for the commit hook.
"""
from __future__ import annotations

import argparse
import re
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from .checks import FAIL, NOTVER, PASS, WARN, CheckResult, unproven_inputs
from .project import SCHEMA_DIR, ProjectError, _filter_modes, load, tracking
from .report import RANK

MACHINE_FILES = {"machine": "machine.yaml", "requirements": "requirements.yaml", "decisions": "decisions.yaml",
                 "timing": "timing.yaml", "tests": "tests.yaml"}


@dataclass
class MachineProject:
    root: Path
    raw: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    is_machine: bool = True
    machine: dict | None = None
    mode: str | None = None

    @property
    def doc(self) -> dict:
        return self.data["machine"]

    def station_root(self, sid: str) -> Path:
        st = next(s for s in self.doc["stations"] if s["id"] == sid)
        return self.root / st["path"]


def load_machine(root: Path) -> MachineProject:
    mp = MachineProject(root=Path(root))
    for key, fname in MACHINE_FILES.items():
        p = mp.root / fname
        if not p.exists():
            if key == "machine":
                raise ProjectError(f"no machine.yaml in {root}")
            continue
        doc = yaml.safe_load(p.read_text()) or {}
        mp.raw[key] = doc
        schema = {"machine": "machine", "requirements": "requirements", "decisions": "decisions",
                  "timing": "timing", "tests": "tests"}[key]
        try:
            jsonschema.validate(_filter_modes(doc, None), json.loads((SCHEMA_DIR / f"{schema}.schema.json").read_text()))
        except jsonschema.ValidationError as e:
            loc = "/".join(str(x) for x in e.absolute_path) or "(root)"
            raise ProjectError(f"{fname}: schema error at {loc}: {e.message}") from e
        mp.data[key] = doc
    return mp


import json  # noqa: E402  (used above in load_machine)


def machine_inputs_hash(root: Path) -> str:
    """Machine files (content, not comments) plus every station's own input fingerprint."""
    from .integrity import _content, inputs_hash
    mp = load_machine(root)
    h = hashlib.sha256()
    for fname in MACHINE_FILES.values():
        p = mp.root / fname
        if p.exists():
            h.update(fname.encode())
            h.update(_content(p))
    for st in mp.doc["stations"]:
        h.update(st["id"].encode())
        sroot = mp.root / st["path"]
        h.update(inputs_hash(sroot).encode() if (sroot / "params.yaml").exists() else b"missing")
    return h.hexdigest()


# ------------------------------------------------------------------ machine checks
def _mark_unproven(results, projs, reads):
    for r in results:
        rr = r.data.pop("_own_reads", None)
        guesses = list(r.data.pop("extra_unproven", []) or [])
        for sid, p in projs.items():
            for g in unproven_inputs(p, rr if rr is not None else reads):
                g = f"{sid}: {g}"
                if g not in guesses:
                    guesses.append(g)
        r.data["unproven"] = guesses
        if guesses and r.status == PASS:
            r.status = NOTVER
            r.details[:0] = ["No problem found, but not proven: this result rests on numbers nobody has confirmed:"] + \
                            [f"  - {g}" for g in guesses]
    return results


def _stations_for(mp: MachineProject, fmt, mode) -> tuple[dict, list[str]]:
    projs, errs = {}, []
    for st in mp.doc["stations"]:
        sroot = mp.root / st["path"]
        if not (sroot / "params.yaml").exists():
            errs.append(f"station {st['id']}: folder {st['path']} has no station project")
            continue
        try:
            projs[st["id"]] = load(sroot, fmt, mode)
        except ProjectError as e:
            errs.append(f"station {st['id']}: {e}")
    return projs, errs


def check_stations(mp, projs, errs, fmt, mode) -> list[CheckResult]:
    issues = list(errs)
    speeds = {sid: tuple(c for _, c in p.speeds) for sid, p in projs.items()}
    if len(set(speeds.values())) > 1:
        issues.append("stations disagree on speeds (min/nom/max cph) in this mode: "
                      + "; ".join(f"{s}: {'/'.join(f'{c:g}' for c in v)}" for s, v in speeds.items())
                      + ". Set the speeds once, in machine.yaml modes")
    return [CheckResult("M-STATIONS", FAIL if issues else PASS,
                        f"{len(projs)} of {len(mp.doc['stations'])} stations load in this mode and format", issues)]


def port_position(proj, name: str) -> tuple[float, float]:
    """A port in station coordinates, including a format-dependent shift (same rule as World.port)."""
    p = proj.layout["ports"][name]
    shift = 0.0
    if p.get("shift_with"):
        sup = proj.cycle["axes"][p["shift_with"]].get("superimposed") or {}
        shift = proj.param(sup["case_param"]) if sup.get("case_param") else 0.0
    return float(p["x"]) + shift, float(p["z"])


def check_machine_handoffs(mp, projs, fmt, mode) -> list[CheckResult]:
    out = []
    origin = {s["id"]: s.get("origin_mm", [0, 0]) for s in mp.doc["stations"]}
    for ho in _filter_modes(mp.doc.get("handoffs") or [], mode):
        a, b = ho["from"], ho["to"]
        if a["station"] not in projs or b["station"] not in projs:
            out.append(CheckResult(ho["id"], FAIL, "station missing", [f"{a['station']} or {b['station']} did not load"]))
            continue
        pa, pb = projs[a["station"]], projs[b["station"]]
        with tracking() as reads:
            try:
                xa, za = port_position(pa, a["port"])
                xb, zb = port_position(pb, b["port"])
            except KeyError as e:
                out.append(CheckResult(ho["id"], FAIL, f"unknown port {e}", [str(e)]))
                continue
        oa, ob = origin[a["station"]], origin[b["station"]]
        ax, az = xa + oa[0], za + oa[-1]
        bx, bz = xb + ob[0], zb + ob[-1]
        dx, dz = bx - ax, bz - az
        ok = abs(dx) <= ho["tol_mm"] and abs(dz) <= ho["tol_mm"]
        res = [CheckResult(ho["id"], PASS if ok else FAIL,
                           f"{a['station']}.{a['port']} -> {b['station']}.{b['port']}: off by {dx:+.2f} mm along, "
                           f"{dz:+.2f} mm up (allowed {ho['tol_mm']} mm)",
                           [] if ok else [f"{a['station']} puts the product down at x={ax:.2f}, z={az:.2f} (machine "
                                          f"coordinates); {b['station']} expects it at x={bx:.2f}, z={bz:.2f}. Move a "
                                          f"station origin or a port, or fix the format-dependent port shift"])]
        out += _mark_unproven(res, {a['station']: pa, b['station']: pb}, reads)
    return out


def check_machine_rules(mp, projs, fmt, mode) -> list[CheckResult]:
    import ast

    from .bom import _eval, namespace
    rules = _filter_modes(mp.doc.get("checks") or [], mode)
    if not rules or not projs:
        return []
    first = next(iter(projs.values()))
    sp = {k: c for k, c in first.speeds}
    from .bom import axis_derived
    st_ns, axis_reads, base_reads = {}, {}, {}
    for sid, p in projs.items():
        with tracking() as ra:
            ax = axis_derived(p)
        with tracking() as rb:
            st_ns[sid] = namespace(p, ax)
        axis_reads[sid], base_reads[sid] = ra, rb
    ns = {"station": st_ns, "mode": {"name": mode, **sp}, "cycle_ms_min": 3600_000.0 / sp["speed_max_cph"],
          "cycle_ms_max": 3600_000.0 / sp["speed_min_cph"]}
    out = []
    for c in rules:
        with tracking() as reads:
            for sid in projs:                    # derived quantities a formula uses carry their inputs with them
                if f"station.{sid}.axis" in c["expr"]:
                    reads |= axis_reads[sid]
                if f"station.{sid}.budget" in c["expr"]:
                    reads |= base_reads[sid]
            try:
                ok = bool(_eval(ast.parse(c["expr"], mode="eval"), ns))
                res = CheckResult(c["id"], PASS if ok else FAIL, c.get("text", c["expr"]),
                                  [] if ok else [c.get("fail_message", f"rule does not hold: {c['expr']}")])
            except (KeyError, ValueError, SyntaxError, ZeroDivisionError) as e:
                res = CheckResult(c["id"], FAIL, f"cannot evaluate {c['expr']!r}: {e}",
                                  ["names: station.<id>.param.<name>, station.<id>.axis.<axis>.<value>, "
                                   "station.<id>.part.<ID>.<spec>, mode.speed_max_cph, cycle_ms_min"])
        out += _mark_unproven([res], projs, reads)
    return out


def check_machine_timing(mp, projs, fmt, mode) -> list[CheckResult]:
    from .timing import run_timing
    doc = _filter_modes(mp.data.get("timing") or {}, mode)
    if not doc.get("relations") or not projs:
        return []
    phase = {s["id"]: float(s.get("phase_deg", 0.0)) for s in mp.doc["stations"]}
    first = next(iter(projs.values()))
    with tracking() as reads:
        res = run_timing(doc, {sid: (p, phase[sid]) for sid, p in projs.items()}, first.speeds)
    return _mark_unproven(res, projs, reads)


def check_allocation(mp) -> list[CheckResult]:
    reqs = (mp.data.get("requirements") or {}).get("requirements", [])
    if not reqs:
        return [CheckResult("REQ-ALLOC", WARN, "no machine requirements (requirements.yaml next to machine.yaml)", [])]
    implemented: dict[str, list[str]] = {}
    for st in mp.doc["stations"]:
        p = mp.root / st["path"] / "requirements.yaml"
        if p.exists():
            for r in (yaml.safe_load(p.read_text()) or {}).get("requirements", []):
                if r.get("implements"):
                    implemented.setdefault(r["implements"], []).append(f"{st['id']}:{r['id']}")
    ids = {c["id"] for c in mp.doc.get("checks") or []} | {h["id"] for h in mp.doc.get("handoffs") or []} | \
          {r["id"] for r in (mp.data.get("timing") or {}).get("relations", [])}
    tests = {t["id"] for t in (mp.data.get("tests") or {}).get("tests", [])}
    issues, lines = [], []
    for r in reqs:
        v = r.get("verification") or {}
        refs = v.get("ref") or []
        refs = [refs] if isinstance(refs, str) else refs
        by = implemented.get(r["id"], [])
        if v.get("method") == "stations":
            if not by:
                issues.append(f"{r['id']} is to be carried out by stations, but no station requirement says "
                              f"`implements: {r['id']}`")
        elif v.get("method") == "check":
            missing = [x for x in refs if x not in ids]
            if not refs or missing:
                issues.append(f"{r['id']} is verified by machine check {missing or '(none named)'}, which does not exist")
        elif v.get("method") == "test":
            missing = [x for x in refs if x not in tests]
            if missing:
                issues.append(f"{r['id']} names test {missing}, not in the machine tests.yaml")
        lines.append(f"{r['id']}: {v.get('method')} {', '.join(refs)}{' <- ' + ', '.join(by) if by else ''}")
    for mid in implemented:
        if mid not in {r["id"] for r in reqs}:
            issues.append(f"{', '.join(implemented[mid])} implement {mid}, which is not a machine requirement")
    return [CheckResult("REQ-ALLOC", FAIL if issues else PASS,
                        f"{len(reqs)} machine requirements; {len(issues)} not carried out by anything", issues + lines)]


# ------------------------------------------------------------------ verify
def _station_runs(sroot: Path) -> list[str]:
    from .project import modes, variants
    ms, vs = modes(sroot) or [None], variants(sroot) or [None]
    return ["/".join(x for x in (m, v) if x) for m in ms for v in vs]


def verify_machine(root: Path, args) -> int:
    from .__main__ import verify_station
    from .integrity import check_lock, inputs_hash, last_record, tool_hash, write_verify_record
    try:
        mp = load_machine(root)
    except ProjectError as e:
        print(f"PROJECT ERROR: {e}")
        return 2
    m = mp.doc["machine"]
    print(f"MACHINE {m['name']} ({m['id']}), market {m['market']}: {len(mp.doc['stations'])} stations")
    station_verdicts, station_rows = {}, []
    th = tool_hash()
    for st in mp.doc["stations"]:
        sroot = mp.root / st["path"]
        print(f"\n######## station {st['id']} ({st['path']})")
        if not (sroot / "params.yaml").exists():
            station_verdicts[st["id"]] = FAIL
            print("  missing station project")
            continue
        rec = last_record(sroot)
        if (rec and not getattr(args, "no_reuse", False) and rec.get("inputs_sha256") == inputs_hash(sroot)
                and rec.get("tool_sha256") == th and rec.get("runs") == _station_runs(sroot)):
            print(f"  unchanged since its verify at {rec['time_utc']}: reusing {rec['verdict']} "
                  f"(--no-reuse to run it again)")
            station_verdicts[st["id"]] = rec["verdict"]
            station_rows += [{**r, "station": st["id"]} for r in rec.get("results", [])]
            continue
        sargs = argparse.Namespace(variant=None, mode=None, out=None, gate=getattr(args, "gate", None))
        rc = verify_station(sroot, sargs)
        if rc == 2:
            return 2
        rec = last_record(sroot)
        station_verdicts[st["id"]] = rec["verdict"]
        station_rows += [{**r, "station": st["id"]} for r in rec.get("results", [])]

    print("\n######## machine-level checks")
    formats = mp.doc.get("formats") or [None]
    from .project import modes as _modes
    first_station = mp.root / mp.doc["stations"][0]["path"]
    mlist = list((mp.doc.get("modes") or {}).keys()) or (_modes(first_station) if first_station.exists() else []) or [None]
    results = []
    for mode in mlist:
        for fmt in formats:
            projs, errs = _stations_for(mp, fmt, mode)
            batch = (check_stations(mp, projs, errs, fmt, mode) + check_machine_handoffs(mp, projs, fmt, mode)
                     + check_machine_rules(mp, projs, fmt, mode) + check_machine_timing(mp, projs, fmt, mode))
            for r in batch:
                r.data["mode"], r.data["variant"] = mode, fmt
            results += batch
    results += check_allocation(mp) + check_lock(mp)
    for r in results:
        label = "/".join(x for x in (r.data.get("mode"), r.data.get("variant")) if x)
        print(f"[{r.status:4}] {r.check_id:20} {('[' + label + '] ') if label else ''}{r.summary}")
        if r.status in (FAIL, WARN):
            for d in r.details[:8]:
                print(f"         - {d}")
        elif r.status == NOTVER:
            print("         - rests on: " + "; ".join(":".join(g.split(":")[:2]) if re.match(r"^[a-z_0-9]+: ", g)
                                                    else g.split(":")[0] for g in r.data.get("unproven", [])))
    mverdict = max([r.status for r in results] or [PASS], key=lambda s: RANK.get(s, 3))
    verdict = max([mverdict, *station_verdicts.values()], key=lambda s: RANK.get(s, 3))
    print("\nSTATIONS: " + ", ".join(f"{k}={v}" for k, v in station_verdicts.items()))
    print(f"MACHINE-LEVEL CHECKS: {mverdict}")
    (mp.root / "build").mkdir(exist_ok=True)
    write_verify_record(mp.root, mp.root / "build", verdict, results,
                        runs=[f"{m}/{f}" for m in mlist for f in formats],
                        extra={"inputs_sha256": machine_inputs_hash(mp.root), "stations": station_verdicts,
                               "station_results": station_rows})
    from .testsplan import write_tests_md
    write_tests_md(mp.root, [{"check": r.check_id, "unproven": r.data.get("unproven", [])} for r in results],
                   title=m["name"],
                   stations={st["id"]: (mp.root / st["path"], [x for x in station_rows if x["station"] == st["id"]])
                             for st in mp.doc["stations"]})
    print(f"OVERALL MACHINE VERDICT: {verdict}")
    return 1 if verdict == FAIL else 0
