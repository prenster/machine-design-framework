"""mdf CLI.

    python -m mdf verify <project_dir> [--out <dir>]

Exit code 0 = no FAIL (PENDING physical tests allowed), 1 = FAIL, 2 = project error.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .checks import FAIL, run_all
from .project import ProjectError, load
from .report import RANK, assumption_audit, markdown, overall, side_view_svg, traceability


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mdf")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="run every check on a station, or on a machine (machine-level checks + every station)")
    v.add_argument("project")
    v.add_argument("--out", default=None, help="output dir (default <project>/build)")
    v.add_argument("--variant", default=None, help="run one product variant (default: all variants defined)")
    v.add_argument("--mode", default=None, help="run one operating mode (default: all modes defined)")
    v.add_argument("--no-reuse", action="store_true",
                   help="machine verify: re-run every station even if unchanged since its last verify")
    v.add_argument("--gate", default=None, choices=["G1", "G2", "G3", "G4", "G5"],
                   help="enforce fidelity/actions required for this gate")
    g = sub.add_parser("plc", help="regenerate PLC GVLs from cycle.yaml / io_list.yaml")
    g.add_argument("project")
    lk = sub.add_parser("lock", help="approve current check definitions (chief engineer only)")
    lk.add_argument("project")
    lk.add_argument("--by", default=None, help="approver's name (a person). Omit to write an unreviewed baseline.")
    lk.add_argument("--upgrade", action="store_true", help="convert an older lock file; keeps the approval, changes nothing approved")
    ck = sub.add_parser("checks", help="print the current check definitions in readable form (for review)")
    ck.add_argument("project")
    an = sub.add_parser("animate", help="render the machine cycle to MP4 (3D + timing strip)")
    an.add_argument("project")
    an.add_argument("--variant", default=None)
    an.add_argument("--cycles", type=int, default=1)
    an.add_argument("--frames-per-cycle", type=int, default=180)
    an.add_argument("--out", default=None)
    nw = sub.add_parser("new", help="scaffold a station project from the reference example")
    nw.add_argument("dest")
    cc = sub.add_parser("claimcheck", help="fail unless the last verify is current and not FAIL")
    cc.add_argument("projects", nargs="*")
    cc.add_argument("--staged", action="store_true",
                    help="check every station and machine touched by the files staged for commit (used by the hook)")
    dc = sub.add_parser("decide", help="record a chief-engineer decision from the conversation (may unlock checks)")
    dc.add_argument("project")
    dc.add_argument("--by", required=True, help="the person who decided")
    dc.add_argument("--said", required=True, help="their words, quoted")
    dc.add_argument("--meaning", required=True, help="plain language: what is now allowed or settled")
    dc.add_argument("--unlocks", nargs="*", default=[], help="check-definition sections this decision changes")
    dc.add_argument("--params", nargs="*", default=[], help="parameters whose value this decision supplies")
    dc.add_argument("--requirements", nargs="*", default=[])
    ds = sub.add_parser("decisions", help="what is locked, what was unlocked by which decision, what changed without one")
    ds.add_argument("project")
    sub.add_parser("doctor", help="check this install: Python packages, ffmpeg, git hook, gate-reviewer agent")
    gt = sub.add_parser("gate", help="what is still owed before a gate (never says the gate is passed)")
    gt.add_argument("gate", choices=["G0", "G1", "G2", "G3", "G4", "G5"])
    gt.add_argument("project", help="a station or a machine folder")
    args = ap.parse_args(argv)

    if args.cmd == "gate":
        from .gate import readiness
        print("\n".join(readiness(Path(args.project), args.gate)))
        return 0
    if args.cmd == "doctor":
        from .doctor import doctor
        return doctor()
    if args.cmd == "decide":
        from .integrity import record_decision
        try:
            _, rep = record_decision(_load_any(args.project), args.by, args.said, args.meaning, args.unlocks,
                                     args.params, args.requirements)
        except ValueError as e:
            print(f"NOT RECORDED: {e}")
            return 2
        print("\n".join(rep))
        return 0
    if args.cmd == "decisions":
        from .integrity import _decisions, lock_state
        proj = _load_any(args.project)
        print(f"Check definitions for {proj.root.name}:")
        for title, sec, state, det in lock_state(proj):
            print(f"  [{state:8}] {title}\n             {det}")
        ds_ = _decisions(proj)
        print(f"\nDecisions on record: {len(ds_)}")
        for d in ds_:
            extra = []
            if d.get("unlocks"):
                extra.append("unlocks " + ", ".join(d["unlocks"]))
            if d.get("params"):
                extra.append("supplies " + ", ".join(d["params"]))
            sup = f"  (superseded by {d['superseded_by']})" if d.get("superseded_by") else ""
            print(f"  {d['id']} {d['date']} {d['by']}: \"{d['said']}\"{sup}\n      -> {d['meaning']}"
                  + (f"  [{'; '.join(extra)}]" if extra else ""))
        return 0

    if args.cmd == "animate":
        from .animate import animate
        from .project import variants as list_variants
        v = args.variant or (list_variants(args.project) or [None])[0]
        proj = load(args.project, v)
        out = Path(args.out) if args.out else proj.root / "build" / f"cycle{'-' + v if v else ''}.mp4"
        print(f"wrote {animate(proj, out, args.cycles, args.frames_per_cycle)}")
        return 0
    if args.cmd == "new":
        import shutil
        src = Path(__file__).resolve().parents[2] / "examples" / "pick-glue-place"
        dest = Path(args.dest)
        if dest.exists():
            print(f"{dest} exists; refusing to overwrite")
            return 2
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("build", "checks.lock", "__pycache__"))
        (dest / "intake").mkdir(exist_ok=True)
        (dest / "intake" / "QUESTIONS.md").write_text("# Open questions\n\n(filled by the mdf-intake skill)\n")
        (dest / "README.md").write_text(
            "# New station (scaffolded from examples/pick-glue-place)\n\n"
            "Every file still describes the reference example. Replace them in the order in\n"
            "templates/README.md, starting from the intake (skill mdf-intake). Until then, treat\n"
            "everything here as placeholder. No checks.lock yet: run `make lock` after approval.\n")
        print(f"scaffolded {dest}")
        return 0
    if args.cmd == "lock":
        from .integrity import upgrade_lock, write_lock
        if args.upgrade:
            print(upgrade_lock(_load_any(args.project)))
            return 0
        path = write_lock(_load_any(args.project), args.by)
        print(f"wrote {path} and CHECKS.md " + (f"(approved by {args.by})" if args.by else "(UNREVIEWED baseline)"))
        return 0
    if args.cmd == "checks":
        from .integrity import readable
        print(readable(_load_any(args.project)))
        return 0
    if args.cmd == "claimcheck":
        from .integrity import claimcheck, projects_for_files
        bad = 0
        targets = list(args.projects)
        if args.staged:
            import subprocess
            files = subprocess.run(["git", "diff", "--cached", "--name-only"], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL).stdout.split()
            targets += [str(t) for t in projects_for_files(files)]
        for pdir in targets:
            ok, msg = claimcheck(Path(pdir))
            print(("OK   " if ok else "STOP ") + msg)
            bad += not ok
        return 1 if bad else 0

    if args.cmd == "plc":
        from . import plcgen
        for pth in plcgen.write(load(args.project)):
            print(f"wrote {pth}")
        return 0

    if (Path(args.project) / "machine.yaml").exists():
        from .machine import verify_machine
        return verify_machine(Path(args.project), args)
    return verify_station(Path(args.project), args)


def _load_any(path):
    """A machine folder (machine.yaml) or a station."""
    if (Path(path) / "machine.yaml").exists():
        from .machine import load_machine
        return load_machine(Path(path))
    return load(path)


def verify_station(root: Path, args, quiet: bool = False) -> int:
    """Every check, for every operating mode x every product variant. Writes build/verify.json (the claim record)."""
    from .project import modes as list_modes
    from .project import variants as list_variants
    try:
        vlist = [args.variant] if getattr(args, "variant", None) else (list_variants(root) or [None])
        mlist = [args.mode] if getattr(args, "mode", None) else (list_modes(root) or [None])
    except (OSError, ProjectError) as e:
        print(f"PROJECT ERROR: {e}", file=sys.stderr)
        return 2
    base_out = Path(args.out) if getattr(args, "out", None) else root / "build"
    verdicts, all_results, labels = [], [], []
    runs = [(m, v) for m in mlist for v in vlist]
    for mode, variant in runs:
        label = "/".join(x for x in (mode, variant) if x)
        if len(runs) > 1:
            print(f"\n===== {('mode ' + mode + ', ') if mode else ''}{('format ' + variant) if variant else ''} =====")
        out = base_out / label.replace("/", "-") if len(runs) > 1 else base_out
        rc = _verify_one(args, root, mode, variant, out, verdicts, all_results, quiet)
        if rc == 2:
            return 2
        labels.append(label)
    verdict = max(verdicts, key=lambda v: RANK.get(v, 3))
    from .integrity import write_verify_record
    (root / "build").mkdir(exist_ok=True)
    write_verify_record(root, root / "build", verdict, all_results, labels)   # claim record lives with the project
    from .testsplan import write_tests_md
    write_tests_md(root, all_results)
    if len(runs) > 1:
        print("\n" + ", ".join(f"{l}={d}" for l, d in zip(labels, verdicts)))
    print(f"OVERALL VERDICT: {verdict}")
    return 1 if verdict == FAIL else 0


def _verify_one(args, root, mode, variant, out, verdicts, all_results, quiet=False) -> int:
    try:
        proj = load(root, variant, mode)
    except ProjectError as e:
        print(f"PROJECT ERROR: {e}", file=sys.stderr)
        return 2
    results = run_all(proj)
    for r in results:
        r.data["variant"], r.data["mode"] = variant, mode
    gate = getattr(args, "gate", None)
    trace = traceability(proj, results)
    audit = assumption_audit(proj)
    out.mkdir(parents=True, exist_ok=True)
    from .actions import build as build_actions
    actions = build_actions(proj, results)
    verdict = overall(results, trace, audit)
    blocking = [a for a in actions if gate and a.blocks_by(gate)]
    if blocking:
        verdict = "FAIL"
    (out / "report.md").write_text(markdown(proj, results, trace, audit, actions, gate, verdict))
    side_view_svg(proj, out / "side_view.svg")
    if "assembly3d" in proj.data:
        try:
            from .render3d import render
            render(proj, out / "station_3d.png")
        except Exception as e:  # noqa: BLE001 - preview only
            print(f"(3D preview skipped: {e})")
    for r in results:
        print(f"[{r.status:4}] {r.check_id:16} {r.speed or '':4} {r.summary}")
        if r.status == "NOT VERIFIED":
            print("         - rests on: " + "; ".join(g.split(":")[0] for g in r.data.get("unproven", [])))
            continue
        if r.status not in ("PASS", "ACCEPTED"):
            for d in r.details:
                if not d.startswith(("tightest OK", "t=")) and "-> effective" not in d:
                    print(f"         - {d}")
    for t in trace:
        if t["status"] != "PASS":
            print(f"[{t['status']:4}] {t['id']:16} {t['note']}")
    nv = [r for r in results if r.status == "NOT VERIFIED"]
    if nv:
        import re as _re
        settle = {}
        for r in nv:
            for g in r.data.get("unproven", []):
                m = _re.search(r"bench test (PT-[0-9]+)", g)
                key = m.group(1) if m else g.split(":")[0]
                settle.setdefault(key, set()).add(r.check_id)
        print(f"\n{len(nv)} results found no problem but are NOT VERIFIED (they rest on unconfirmed numbers).")
        print("What would settle them, most results first:")
        for k, ids in sorted(settle.items(), key=lambda kv: -len(kv[1]))[:8]:
            print(f"  {k}: {len(ids)} checks ({', '.join(sorted(ids)[:5])}{', ...' if len(ids) > 5 else ''})")
    pending = sum(1 for a in audit if a["status"] == "PENDING")
    print(f"\n{pending} assumed parameters awaiting physical calibration (see report).")
    kinds = {}
    for a in actions:
        kinds[a.kind] = kinds.get(a.kind, 0) + 1
    print("human actions: " + (", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) or "none"))
    for a in [a for a in actions if a.priority == 1][:8]:
        print(f"  [{a.kind}] {a.item}: {a.why} (blocks {a.blocks})")
    if gate:
        print(f"gate {gate}: {len(blocking)} blocking actions")
    label = "/".join(x for x in (mode, variant) if x)
    print(f"VERDICT{' [' + label + ']' if label else ''}: {verdict}   report: {out / 'report.md'}")
    verdicts.append(verdict)
    all_results.extend(results)
    return 0

if __name__ == "__main__":
    sys.exit(main())
