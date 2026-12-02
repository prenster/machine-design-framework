"""Unit tests for framework mechanics not fully exercised by the examples.

Each test checks one behaviour in both directions where possible: the good case passes AND a planted
fault fails. Run: `make test` (CI runs it on every push).
"""
from __future__ import annotations

import copy
import math
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from mdf import checks, motion, st  # noqa: E402
from mdf.checks import FAIL, PASS  # noqa: E402
from mdf.project import load  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "conveyor"
EXAMPLE = ROOT / "examples" / "pick-glue-place"


def fixture():
    return load(FIX)


def reload_axes(p):
    for aid, spec in p.cycle["axes"].items():
        p.axes[aid] = motion.Axis(aid, spec)


# ---------------------------------------------------------------- motion
def test_offset_profile_returns_to_zero():
    f = lambda t: motion.offset_profile(t, (150, 205), (270, 335), 12.0)  # noqa: E731
    assert f(100) == 0.0
    assert f(240) == pytest.approx(12.0)
    assert f(350) == pytest.approx(0.0)
    assert 0.0 < f(170) < 12.0


def test_incremental_axis_wraps_with_pitch():
    p = fixture()
    res = {r.summary.split(":")[0]: r.status for r in checks.check_cycle_law(p)}
    assert res["axis conveyor"] == PASS
    p.cycle["axes"]["conveyor"].pop("incremental_pitch")
    reload_axes(p)
    res = {r.summary.split(":")[0]: r.status for r in checks.check_cycle_law(p)}
    assert res["axis conveyor"] == FAIL          # without the pitch, 400 -> 0 is a position jump


# ---------------------------------------------------------------- hand-offs
def test_flying_handoff_matched():
    p = fixture()
    r = [r for r in checks.check_handoffs(p)]
    assert r and all(x.status == PASS for x in r), [x.details for x in r]


def test_flying_handoff_mismatch_detected():
    p = fixture()
    p.cycle["valves"]["grip"]["off"] = 220           # release while carrier decelerates, conveyor accelerates
    r = checks.check_handoffs(p)
    assert any(x.status == FAIL for x in r)
    assert any("velocity mismatch" in d or "position mismatch" in d for x in r for d in x.details)


def test_matched_flying_handoff_tolerates_release_delay():
    """In a matched-velocity hand-off both frames move together, so a late release lands in the same place."""
    p = fixture()
    p.cycle["valves"]["grip"]["off_delay"] = 30      # 30 ms = 5.4 deg late at max speed, still inside the shared window
    assert all(x.status == PASS for x in checks.check_handoffs(p))


def test_static_place_is_delay_sensitive():
    """Releasing onto a stationary target while the carrier still moves is not delay tolerant."""
    p = fixture()
    p.layout["handoffs"] = [{"id": "HO-STATIC", "from": "carrier", "to": "port:place", "at": "grip.off",
                             "tol_mm": 0.3, "vel_tol_mm_s": 5}]
    assert any(x.status == FAIL for x in checks.check_handoffs(p))


# ---------------------------------------------------------------- frames in the sweep
def test_conveyor_bodies_swept():
    p = fixture()
    assert all(r.status == PASS for r in checks.check_sweep(p)), [r.details for r in checks.check_sweep(p)]
    p.layout["moving"][0]["polygon"] = [[200, -10], [205, -10], [205, 5], [200, 5]]   # tall cleat
    res = checks.check_sweep(p)
    assert any(r.status == FAIL for r in res)
    assert any("cleat#1" in d for r in res for d in r.details)    # caught on the NEXT cleat (upstream copy)


def test_placed_product_rides_conveyor():
    p = fixture()
    w = checks.World(p, 2000)
    x1, _ = w.placed_pose(150)
    x2, _ = w.placed_pose(200)
    assert x2 > x1 + 40                              # it moves with the belt after release


# ---------------------------------------------------------------- example: per-book offset in static checks
def test_offset_case_moves_place_port_only():
    p = load(EXAMPLE, "large_offset_max")
    w = checks.World(p, 2400)
    assert w.carrier(0)[0] == pytest.approx(0.0, abs=1e-9)        # pick unaffected (offset returned)
    assert w.carrier(230)[0] == pytest.approx(615.0, abs=1e-6)    # place shifted by the 15 mm case
    assert w.port("place")[0] == pytest.approx(615.0)


# ---------------------------------------------------------------- ST transpiler
ST_SRC = """
VAR_GLOBAL
    gIn : BOOL;
    gOut : INT;
END_VAR
FUNCTION Twice : INT
VAR_INPUT x : INT; END_VAR
Twice := x * 2;
END_FUNCTION
PROGRAM MAIN
VAR
    t : TON;
    n : INT := 0;
END_VAR
t(IN := gIn, PT := T#10MS);
CASE n OF
0: IF t.Q THEN n := 1; END_IF;
1, 2: n := Twice(n) + 1;
ELSE
    n := 99;
END_CASE;
gOut := n;
END_PROGRAM
"""


def test_st_timer_case_function():
    G, prog, clock, _ = st.load_program({"t.st": ST_SRC})
    G.gin = True
    outs = []
    for k in range(15):
        clock.now_ms = float(k)
        prog()
        outs.append(G.gout)
    assert outs[0] == 0 and outs[-1] == 99
    assert 1 in outs or 3 in outs


def test_st_rejects_unknown_identifier():
    with pytest.raises(st.STError):
        st.load_program({"t.st": ST_SRC.replace("gOut := n;", "gOut := nope;")})


def test_st_rejects_loops():
    with pytest.raises(st.STError):
        st.load_program({"t.st": ST_SRC.replace("gOut := n;", "FOR n := 1 TO 3 DO gOut := n; END_FOR;")})


# ---------------------------------------------------------------- cams and stacks
def test_cam_dwell_curvature_is_prime_radius():
    from mdf.cam import analyse
    p = load(EXAMPLE, "nominal")
    a = analyse(p, "jogger")
    dwell = a["s"] < 1e-9
    assert float(sorted(a["rho"][dwell])[len(a["rho"][dwell]) // 2]) == pytest.approx(a["rp"], rel=1e-3)


def test_stack_rss_matches_hand_calc(tmp_path):
    from mdf.stacks import run_stacks
    p = load(EXAMPLE, "nominal")
    p.data["stacks"] = {"stacks": [{"id": "STK-T", "text": "t", "target": {"tol": 1.0}, "contributors": [
        {"name": "a", "tol": 0.3, "source": "x"}, {"name": "b", "tol": 0.4, "source": "x"}]}]}
    r = run_stacks(p)[0]
    assert "WC +/-0.700" in r.summary and "RSS +/-0.500" in r.summary and r.status == PASS


# ---------------------------------------------------------------- integrity
def test_lock_detects_weakened_check(tmp_path):
    from mdf.integrity import check_lock, write_lock
    dst = tmp_path / "proj"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    write_lock(load(dst, "nominal"), approved_by="test")
    assert check_lock(load(dst, "nominal"))[0].status == PASS
    lay = (dst / "layout.yaml").read_text().replace("default_min_mm: 2.0", "default_min_mm: 0.5")
    (dst / "layout.yaml").write_text(lay)
    r = check_lock(load(dst, "nominal"))[0]
    assert r.status == FAIL and any("default_min_mm: 2.0 -> 0.5" in d for d in r.details)


# ---------------------------------------------------------------- line integration timing
def test_per_book_value_must_be_sampled_before_blend():
    from mdf.line import check_line
    p = load(EXAMPLE, "nominal")
    assert check_line(p)[0].status != FAIL
    p.cycle["sensors"]["host_spine"]["check_at"] = 160          # after the 150 deg blend start: too late
    r = check_line(p)[0]
    assert r.status == FAIL and any("blend starts" in d for d in r.details)


# ---------------------------------------------------------------- 3D overlap (guided and same-frame pairs)
def _example_copy(tmp_path, cad_edit=None):
    dst = tmp_path / "st"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    if cad_edit:
        f = dst / "cad" / "station.py"
        src = f.read_text()
        assert cad_edit[0] in src
        f.write_text(src.replace(cad_edit[0], cad_edit[1]))
    return load(dst, "nominal")


def _3d(p):
    from mdf.sweep3d import run_3d
    return {(r.check_id, r.speed): r for r in run_3d(p)}


def test_guided_pair_penetration_is_caught(tmp_path):
    """Field report: a lift unit overlapped its own guide by 8.75 mm and every check passed."""
    p = _example_copy(tmp_path, ('box(55, 95, 75, 85, 20, 90)', 'box(55, 95, 66.25, 85, 20, 90)'))
    res = _3d(p)
    r = res[("SWEEP-3D", "speed_nom_cph")]
    assert r.status == FAIL
    assert any("GUIDED PAIR OVERLAPS (8.75 mm deep" in d for d in r.details)


def test_same_frame_overlap_is_caught(tmp_path):
    p = _example_copy(tmp_path, ('box(55, 95, 75, 85, 20, 90)', 'box(55, 95, 75, 85, 12, 90)'))
    r = _3d(p)[("SWEEP-3D-STATIC", None)]
    assert r.status == FAIL and "z_slide vs z_bracket" in r.details[0]


def test_good_example_has_no_overlap(tmp_path):
    res = _3d(_example_copy(tmp_path))
    assert all(r.status == PASS for r in res.values())


def test_decision_unlocks_exactly_what_was_decided(tmp_path):
    from mdf.integrity import check_lock, record_decision, write_lock
    dst = tmp_path / "proj"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    write_lock(load(dst, "nominal"), approved_by="test")
    lay = dst / "layout.yaml"
    lay.write_text(lay.read_text().replace("default_min_mm: 2.0", "default_min_mm: 0.5"))
    assert check_lock(load(dst, "nominal"))[0].status == FAIL
    _, rep = record_decision(load(dst), "Jake", "0.5 mm is fine", "default clearance 0.5 mm", ["layout.clearance"], [], [])
    assert any("default_min_mm: 2.0 -> 0.5" in x for x in rep)
    r = check_lock(load(dst, "nominal"))[0]
    assert r.status == PASS and "D-001" in r.details[0]
    lay.write_text(lay.read_text().replace("default_min_mm: 0.5", "default_min_mm: 0.3"))   # beyond the decision
    r = check_lock(load(dst, "nominal"))[0]
    assert r.status == FAIL and any("no longer covers it" in d for d in r.details)


# ---------------------------------------------------------------- NOT VERIFIED (results resting on guesses)
def _with_decision(dst, pid, by="Jake"):
    (dst / "decisions.yaml").write_text(
        f"decisions:\n  - {{id: {pid}, date: '2026-12-01', by: {by}, said: 'x', meaning: 'x', recorded_by: claude}}\n")


def test_guess_makes_result_not_verified_and_confirmation_settles_it(tmp_path):
    from mdf.checks import NOTVER, _tracked, check_valve_timing
    dst = tmp_path / "p"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    rs = _tracked(load(dst, "nominal"), check_valve_timing)
    assert rs and all(r.status == NOTVER for r in rs)
    assert any("vac_on_delay_ms" in d and "PT-03" in d for d in rs[0].details)
    # chief engineer confirms the valve delays from experience -> proven
    _with_decision(dst, "D-001")
    import yaml
    doc = yaml.safe_load((dst / "params.yaml").read_text())
    for n in ("vac_on_delay_ms", "vac_off_delay_ms", "glue_on_delay_ms", "glue_off_delay_ms", "vac_volume_l"):
        doc["params"][n].update(source="user_confirmed", decision="D-001")
        doc["params"][n].pop("calibrated_by", None)
    (dst / "params.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    rs = _tracked(load(dst, "nominal"), check_valve_timing)
    assert all(r.status == PASS for r in rs), [r.details[:3] for r in rs]


def test_user_estimate_stays_not_verified_and_names_who(tmp_path):
    from mdf.checks import NOTVER, _tracked, check_valve_timing
    import yaml
    dst = tmp_path / "p"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    _with_decision(dst, "D-001")
    doc = yaml.safe_load((dst / "params.yaml").read_text())
    doc["params"]["vac_on_delay_ms"].update(source="user_estimate", decision="D-001")
    (dst / "params.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    r = _tracked(load(dst, "nominal"), check_valve_timing)[0]
    assert r.status == NOTVER and any("estimate by Jake (D-001)" in d for d in r.details)


def test_expression_inputs_are_tracked():
    from mdf.project import _Dep, tracking
    x = _Dep(5.0, ["vac_on_delay_ms"])
    with tracking() as reads:
        _ = x * 2 > 3
    assert ("param", "vac_on_delay_ms") in reads


def test_text_edits_do_not_make_verify_stale(tmp_path):
    from mdf.integrity import inputs_hash
    dst = tmp_path / "p"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    h0 = inputs_hash(dst)
    lay = dst / "layout.yaml"
    txt = lay.read_text()
    lay.write_text("# a new comment\n" + txt.replace('why: "side lays"', 'why: "side lays, reworded"'))
    assert inputs_hash(dst) == h0
    lay.write_text(txt.replace("default_min_mm: 2.0", "default_min_mm: 2.5"))
    assert inputs_hash(dst) != h0


def test_old_lock_upgrades_keeping_approval_but_not_over_a_change(tmp_path):
    import yaml
    from mdf.integrity import check_lock, upgrade_lock, write_lock
    dst = tmp_path / "p"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("build"))
    write_lock(load(dst), approved_by="Jake")
    lk = yaml.safe_load((dst / "checks.lock").read_text())
    # simulate a format-1 lock (free text included in fingerprints)
    from mdf.integrity import _hash, _raw_sections
    old = _raw_sections(load(dst), 1)
    lk.update(format=1, sections={k: _hash(v) for k, v in old.items()}, values=old)
    (dst / "checks.lock").write_text(yaml.safe_dump(lk))
    assert check_lock(load(dst, "nominal"))[0].status == PASS
    assert "approval kept (Jake)" in upgrade_lock(load(dst))
    assert check_lock(load(dst, "nominal"))[0].status == PASS


# ---------------------------------------------------------------- machine level (mini-machine example)
MINI = ROOT / "examples" / "mini-machine"


def _mini(tmp_path, edits=None):
    dst = tmp_path / "mini"
    shutil.copytree(MINI, dst, ignore=shutil.ignore_patterns("build"))
    for rel, (old, new) in (edits or {}).items():
        f = dst / rel
        t = f.read_text()
        assert old in t, (rel, old)
        f.write_text(t.replace(old, new))
    return dst


def _run(argv, capsys):
    from mdf.__main__ import main
    rc = main(argv)
    return rc, capsys.readouterr().out


def test_machine_verify_one_verdict_and_reuse(tmp_path, capsys):
    m = _mini(tmp_path)
    rc, out = _run(["verify", str(m)], capsys)
    assert rc == 0 and "OVERALL MACHINE VERDICT: WARN" in out
    assert "[PASS] M-HO-FEED-TRANSFER" in out and "[PASS] REQ-ALLOC" in out
    rc, out = _run(["verify", str(m)], capsys)
    assert out.count("reusing WARN") == 2                     # nothing changed: stations not re-run
    from mdf.integrity import claimcheck
    assert claimcheck(m)[0]
    (m / "machine.yaml").write_text((m / "machine.yaml").read_text().replace("speed_max_cph: 3000", "speed_max_cph: 3200"))
    assert not claimcheck(m)[0]                               # machine verdict stale
    assert not claimcheck(m / "stations" / "feed")[0]         # station reads the mode speeds: stale too
    rc, out = _run(["verify", str(m)], capsys)
    assert "reusing" not in out and "3200 cph" in out


def test_machine_comment_edit_does_not_stale_stations(tmp_path, capsys):
    from mdf.integrity import inputs_hash
    m = _mini(tmp_path)
    h = inputs_hash(m / "stations" / "feed")
    (m / "machine.yaml").write_text("# a comment\n" + (m / "machine.yaml").read_text()
                                    .replace('description: "normal running, slaved to the binder"',
                                             'description: "normal running"'))
    assert inputs_hash(m / "stations" / "feed") == h


def test_modes_set_speeds_and_filter_items(tmp_path):
    m = _mini(tmp_path)
    p = load(m / "stations" / "feed", "small", "setup")
    assert [c for _, c in p.speeds] == [100, 200, 300]
    ids = {r["id"] for r in p.machine["requirements"]}
    assert "M-REQ-SAFE-001" in ids                            # raw machine list; filtering happens per use
    from mdf.project import _filter_modes
    assert "M-REQ-SAFE-001" not in {r["id"] for r in _filter_modes(p.machine["requirements"], "production")}


def test_requirement_copies_and_broken_refs_are_caught(tmp_path):
    from mdf.checks import check_req_refs
    m = _mini(tmp_path)
    (m / "stations" / "feed" / "requirements.yaml").write_text("""station: feed
requirements:
  - id: REQ-PERF-001
    implements: M-REQ-PERF-001
    text: "pasted copy"
    category: performance
    verification: {method: review}
  - id: REQ-PERF-002
    implements: M-REQ-PERF-009
    verification: {method: review}
  - id: REQ-PROC-009
    text: "In production the line runs from 1000 to 3000 sheets per hour, every format."
    category: performance
    verification: {method: review}
""")
    r = check_req_refs(load(m / "stations" / "feed", "small", "production"))[0]
    assert r.status == FAIL
    txt = " ".join(r.details)
    assert "repeats the text of M-REQ-PERF-001" in txt and "M-REQ-PERF-009, which is not" in txt
    assert "REQ-PROC-009 reads like a copy of machine requirement M-REQ-PERF-001" in txt


def test_cross_cycle_timing_conflict_is_caught_at_max_speed_only(tmp_path, capsys):
    m = _mini(tmp_path, {"timing.yaml": ("    min_gap_ms: 50", "    min_gap_ms: 500")})
    rc, out = _run(["verify", str(m)], capsys)
    line = next(ln for ln in out.splitlines() if "T-TRANSFER-CLEAR" in ln and "production/small" in ln)
    assert line.startswith("[FAIL]") and "3000 cph" in line and "-50.0 ms" in line   # 450 ms gap, 500 needed
    setup = next(ln for ln in out.splitlines() if "T-TRANSFER-CLEAR" in ln and "setup/small" in ln)
    assert not setup.startswith("[FAIL]")                     # slow mode has the time


def test_binder_latency_is_reported_as_a_guess(tmp_path, capsys):
    m = _mini(tmp_path)
    rc, out = _run(["verify", str(m)], capsys)
    i = out.index("T-CLAMP-AFTER-RELEASE [production/small]")
    assert "binder latency 5-25 ms" in out[i:i + 400]


def test_station_to_station_handoff_offset_is_caught(tmp_path, capsys):
    m = _mini(tmp_path, {"machine.yaml": ("origin_mm: [300, 0]", "origin_mm: [301, 0]")})
    rc, out = _run(["verify", str(m)], capsys)
    assert rc == 1 and "[FAIL] M-HO-FEED-TRANSFER" in out and "off by +1.00 mm along" in out


def test_gate_lists_what_is_owed_and_never_passes(tmp_path, capsys):
    m = _mini(tmp_path)
    _run(["verify", str(m)], capsys)
    rc, out = _run(["gate", "G2", str(m)], capsys)
    assert "does not pass the gate" in out and "Q-001" in out and "feed:PT-01" in out
    assert "OWED BEFORE G2" in out and "passed" not in out.lower().replace("does not pass", "")


def test_hook_finds_nested_stations_and_their_machine(tmp_path, monkeypatch):
    from mdf.integrity import projects_for_files
    m = _mini(tmp_path)
    monkeypatch.chdir(tmp_path)
    got = {Path(p).as_posix() for p in projects_for_files(["mini/stations/feed/cycle.yaml"])}
    assert got == {"mini/stations/feed", "mini"}


def test_tests_md_is_generated_with_purchase_and_settled_checks(tmp_path, capsys):
    m = _mini(tmp_path)
    _run(["verify", str(m)], capsys)
    t = (m / "TESTS.md").read_text()
    assert "GENERATED" in t and "feed:PT-02" in t and "yes: sheet samples" in t
    st = (m / "stations" / "feed" / "TESTS.md").read_text()
    assert "PT-01" in st and "PROD-PLACE" in st


def test_stale_number_in_a_note_is_flagged(tmp_path):
    import subprocess
    from mdf.textlint import check_text_numbers
    dst = tmp_path / "feed"
    shutil.copytree(MINI / "stations" / "feed", dst, ignore=shutil.ignore_patterns("build"))
    p = dst / "params.yaml"
    p.write_text(p.read_text().replace("stroke_mm:     {value: 300, unit: mm, source: requirement}",
                                       'stroke_mm:     {value: 300, unit: mm, source: requirement, '
                                       'note: "300 mm reaches the hand-over table"}'))
    git = lambda *a: subprocess.run(["git", *a], cwd=dst, capture_output=True, check=True)  # noqa: E731
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    p.write_text(p.read_text().replace("{value: 300, unit: mm", "{value: 320, unit: mm"))
    r = check_text_numbers(load(dst, "small"))[0]
    assert r.status == "WARN" and "changed from 300 to 320" in r.details[0]
