"""Verification checks for a station project.

Each check returns CheckResult objects. Checks are deterministic: the same
project data always gives the same verdict. They are the judge of a design;
an agent's reasoning about the design is not.

Check IDs (referenced from requirements.yaml -> verification.ref):
  CYC-LAW         motion laws cover the cycle, continuous position/velocity
  CYC-LIMITS      peak velocity/acceleration within drive limits at max speed
  VALVE-TIMING    effective valve windows (with response delay) at every speed
  SWEEP-CLEARANCE planar collision/clearance sweep over the full cycle
  PROD-PICK       vacuum established at the pick port before the carrier leaves
  PROD-CARRY      product held for the whole transfer; inertial load vs. grip
  PROD-PLACE      release happens at the place port within registration tolerance
  GLUE-BEAD       glue lands on the product, in spec, at the right gap, at all speeds
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from shapely import affinity
from shapely.geometry import Polygon

from .motion import ms_to_deg, omega_deg_s
from .project import Project

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
NOTVER = "NOT VERIFIED"   # the check found no problem, but its verdict rests on a number nobody has confirmed


@dataclass
class CheckResult:
    check_id: str
    status: str
    summary: str
    details: list[str] = field(default_factory=list)
    speed: str | None = None
    data: dict = field(default_factory=dict)


def in_window(theta: float, window) -> bool:
    a, b = window[0] % 360.0, window[1] % 360.0
    t = theta % 360.0
    if window[1] - window[0] >= 360.0:
        return True
    if a <= b:
        return a <= t <= b
    return t >= a or t <= b


def frange(step: float):
    n = int(round(360.0 / step))
    return [i * step for i in range(n)]


class World:
    """Planar (side-view) kinematic world at a given machine speed.

    Frames: 'carrier' (layout.carrier, x/z axes) plus any layout.frames (conveyors, clamps, indexers).
    Axes with a `superimposed` per-cycle offset use the steady case value from params (set per variant),
    so static checks cover the offset range through variants. Incremental (indexing) axes can repeat
    bodies one pitch upstream (the next product arriving).
    """

    def __init__(self, proj: Project, cph: float):
        self.p = proj
        self.cph = cph
        lay = proj.layout
        car = lay["carrier"]
        self.ax_x = proj.axes[car["x_axis"]]
        self.ax_z = proj.axes[car["z_axis"]]
        self.offsets = {}
        self.sup = {}
        for aid, spec in proj.cycle["axes"].items():
            sup = spec.get("superimposed")
            if sup:
                self.offsets[aid] = proj.param(sup["case_param"])
                self.sup[aid] = sup
        self.frames = {"carrier": {"x": car["x_axis"], "z": car["z_axis"], "product_ref": [0.0, 0.0]}}
        self.frames.update(lay.get("frames", {}))
        self.carrier_bodies = [(b["id"], Polygon(b["polygon"])) for b in car["bodies"]]
        self.frame_bodies = [(b["id"], b["frame"], Polygon(b["polygon"]), int(b.get("repeat_upstream", 0)))
                             for b in lay.get("moving", [])]
        self.static = [(b["id"], Polygon(b["polygon"])) for b in lay["static"]]
        prod = lay["product"]
        self.product_id = prod["id"]
        self.product_poly = Polygon(prod["polygon"])
        self.grip_valve = prod["grip_valve"]
        self.placed_until = float(prod["placed_until"])
        self.placed_frame = prod.get("placed_frame")
        self.grip = self.valve_window(self.grip_valve)
        self.thickness = self.product_poly.bounds[3] - self.product_poly.bounds[1]
        self._sheet = None
        self._sheet_done = False

    # -- kinematics
    def apos(self, axis_id: str | None, theta: float) -> float:
        if not axis_id:
            return 0.0
        base = self.p.axes[axis_id].pos(theta)
        sup = self.sup.get(axis_id)
        if not sup:
            return base
        from .motion import offset_profile
        return base + offset_profile(theta, sup["blend"], sup["return_blend"], self.offsets[axis_id])

    def avel(self, axis_id: str | None, theta: float) -> float:
        """mm/s (steady offset adds no velocity)."""
        if not axis_id:
            return 0.0
        return self.p.axes[axis_id].eval(theta)[1] * omega_deg_s(self.cph)

    def frame_pos(self, name: str, theta: float) -> tuple[float, float]:
        f = self.frames[name]
        return self.apos(f.get("x"), theta), self.apos(f.get("z"), theta)

    def frame_vel(self, name: str, theta: float) -> tuple[float, float]:
        f = self.frames[name]
        return self.avel(f.get("x"), theta), self.avel(f.get("z"), theta)

    def pitch(self, name: str) -> float:
        ax = self.frames[name].get("x")
        return float(self.p.cycle["axes"][ax].get("incremental_pitch", 0.0)) if ax else 0.0

    def supported(self, theta: float) -> bool:
        x, z = self.carrier(theta)
        for port in ("pick", "place"):
            px, pz, p = self.port(port)
            if abs(x - px) <= p["tol_x"] and abs(z - pz) <= p["tol_z"]:
                return True
        return False

    def port(self, name: str):
        p = self.p.layout["ports"][name]
        shift = self.offsets.get(p.get("shift_with"), 0.0) if p.get("shift_with") else 0.0
        return p["x"] + shift, p["z"], p

    @property
    def sheet(self):
        if not self._sheet_done:
            # One simulation per (project, speed): several checks use the same deformed sheet. The numbers the
            # simulation read are replayed on reuse so NOT VERIFIED still sees them (see project.tracking).
            from .project import _note, tracking
            from .sheetdyn import simulate
            memo = self.p.__dict__.setdefault("_sheet_memo", {})
            if self.cph not in memo:
                with tracking() as reads:
                    memo[self.cph] = (simulate(self.p, self, self.supported), frozenset(reads))
            self._sheet, reads = memo[self.cph]
            _note(*reads)
            self._sheet_done = True
        return self._sheet

    def product_shape(self, theta: float):
        """Product polygon in carrier frame, deformed by sheet dynamics when available."""
        sh = self.sheet
        w = sh.deflection(theta) if sh is not None else None
        if w is None:
            return self.product_poly
        xs = sh.x_nodes
        z0 = self.product_poly.bounds[1]
        bottom = [(float(x), z0 + float(wi)) for x, wi in zip(xs, w)]
        top = [(float(x), z0 + float(wi) + self.thickness) for x, wi in zip(xs[::-1], w[::-1])]
        return Polygon(bottom + top)

    def valve_window(self, valve_id: str) -> tuple[float, float]:
        v = self.p.cycle["valves"][valve_id]
        on = v["on"] + ms_to_deg(self.p.num(v["on_delay"]), self.cph)
        off = v["off"] + ms_to_deg(self.p.num(v["off_delay"]), self.cph)
        return on % 360.0, off % 360.0

    def event_angle(self, at) -> float:
        if isinstance(at, (int, float)):
            return float(at) % 360.0
        valve, edge = str(at).rsplit(".", 1)
        on, off = self.valve_window(valve)
        return on if edge == "on" else off

    def carrier(self, theta: float) -> tuple[float, float]:
        return self.frame_pos("carrier", theta)

    def gripped(self, theta: float) -> bool:
        return in_window(theta, self.grip)

    def placed(self, theta: float) -> bool:
        return in_window(theta, (self.grip[1], self.placed_until)) and not self.gripped(theta)

    def moving_bodies(self, theta: float):
        x, z = self.carrier(theta)
        out = [(bid, affinity.translate(poly, x, z)) for bid, poly in self.carrier_bodies]
        if self.gripped(theta):
            out.append((self.product_id, affinity.translate(self.product_shape(theta), x, z)))
        out += self.frame_body_list(theta)
        return out

    def frame_body_list(self, theta: float):
        out = []
        for bid, fname, poly, rep in self.frame_bodies:
            fx, fz = self.frame_pos(fname, theta)
            out.append((bid, affinity.translate(poly, fx, fz)))
            p = self.pitch(fname)
            for k in range(1, rep + 1):
                out.append((f"{bid}#{k}", affinity.translate(poly, fx - k * p, fz)))
        return out

    def placed_pose(self, theta: float) -> tuple[float, float]:
        rx, rz = self.carrier(self.grip[1])
        if self.placed_frame:
            f0 = self.frame_pos(self.placed_frame, self.grip[1])
            f1 = self.frame_pos(self.placed_frame, theta)
            if (theta - self.grip[1]) % 360.0 < (self.placed_until - self.grip[1]) % 360.0 and f1[0] < f0[0] - 1e-9:
                f1 = (f1[0] + self.pitch(self.placed_frame), f1[1])   # indexing axis wrapped
            return rx + f1[0] - f0[0], rz + f1[1] - f0[1]
        return rx, rz

    def static_bodies(self, theta: float):
        out = list(self.static)
        if self.placed(theta):
            px, pz = self.placed_pose(theta)
            out.append((f"{self.product_id}_placed", affinity.translate(self.product_poly, px, pz)))
        return out


# ---------------------------------------------------------------- cycle laws
def check_cycle_law(proj: Project) -> list[CheckResult]:
    results = []
    for axis in proj.axes.values():
        issues, warns = [], []
        segs = axis.segments
        if abs(segs[0].start) > 1e-9:
            issues.append(f"first segment starts at {segs[0].start} deg, not 0")
        if abs(segs[-1].end - 360.0) > 1e-9:
            issues.append(f"last segment ends at {segs[-1].end} deg, not 360")
        pairs = list(zip(segs, segs[1:])) + [(segs[-1], segs[0])]
        for a, b in pairs:
            wrap = b is segs[0]
            if not wrap and abs(a.end - b.start) > 1e-9:
                issues.append(f"gap/overlap between {a.end} and {b.start} deg")
                continue
            sa, va, aa = a.eval(a.end)
            sb, vb, ab = b.eval(b.start)
            if wrap:
                sb += float(axis.spec.get("incremental_pitch", 0.0))
            at = f"{a.end:g} deg" + (" (cycle wrap)" if wrap else "")
            if abs(sa - sb) > 1e-6:
                issues.append(f"position jump at {at}: {sa:.4f} -> {sb:.4f}")
            if abs(va - vb) > 1e-6:
                issues.append(f"velocity jump at {at}: {va:.4f} -> {vb:.4f} per deg "
                              f"(infinite acceleration: impossible for a servo, destroys a cam follower)")
            if abs(aa - ab) > 1e-6:
                warns.append(f"acceleration step at {at}: {aa:.5f} -> {ab:.5f} per deg^2 (jerk spike)")
        status = FAIL if issues else (WARN if warns else PASS)
        results.append(CheckResult("CYC-LAW", status,
                                   f"axis {axis.id}: {len(issues)} discontinuities, {len(warns)} jerk warnings",
                                   issues + warns))
    return results


def check_cycle_limits(proj: Project) -> list[CheckResult]:
    results = []
    cph = proj.speeds[-1][1]
    w = omega_deg_s(cph)
    for axis in proj.axes.values():
        vmax_lim = proj.num(axis.spec["vmax"])
        amax_lim = proj.num(axis.spec["amax"])
        vs, accs = [], []
        for t in np.arange(0, 360, 0.1):
            _, v, a = axis.eval(t)
            vs.append(abs(v) * w)
            accs.append(abs(a) * w * w)
        vpk, apk = max(vs), max(accs)
        sup = axis.spec.get("superimposed")
        extra = ""
        if sup:
            from .motion import blend_peaks
            span = abs(sup["range"][1] - sup["range"][0])
            bv, ba = max(blend_peaks(span, sup["blend"]), blend_peaks(span, sup["return_blend"]))
            vpk += bv * w
            apk += ba * w * w
            extra = f" (incl. full-range per-cycle offset blend {sup['blend'][0]:g}-{sup['blend'][1]:g} deg, conservative)"
        ok = vpk <= vmax_lim and apk <= amax_lim
        unit = axis.spec.get("unit", "mm")
        results.append(CheckResult(
            "CYC-LIMITS", PASS if ok else FAIL,
            f"axis {axis.id} @ {cph:g} cph: v_pk {vpk:,.0f}/{vmax_lim:,.0f} {unit}/s, "
            f"a_pk {apk:,.0f}/{amax_lim:,.0f} {unit}/s^2" + extra,
            [], speed="max"))
    return results


# ------------------------------------------------------------- valve timing
def check_valve_timing(proj: Project) -> list[CheckResult]:
    results = []
    for name, cph in proj.speeds:
        world = World(proj, cph)
        lines, bad = [], []
        for vid, v in proj.cycle["valves"].items():
            on, off = world.valve_window(vid)
            width = (off - on) % 360.0
            lines.append(f"{vid}: commanded {v['on']:g}-{v['off']:g} deg -> effective {on:.2f}-{off:.2f} deg")
            if width <= 0.0:
                bad.append(f"{vid}: effective window collapsed (delays exceed command width)")
        results.append(CheckResult("VALVE-TIMING", FAIL if bad else PASS,
                                   f"{len(proj.cycle['valves'])} valves @ {cph:g} cph", bad + lines, speed=name))
    return results


# ------------------------------------------------------------ clearance sweep
def clearance_required(proj: Project, a: str, b: str, theta: float) -> float:
    a, b = a.split("#")[0], b.split("#")[0]
    cl = proj.layout["clearance"]
    for rule in cl.get("rules", []):
        pair = set(rule["between"])
        if pair == {a, b} and in_window(theta, rule["window"]):
            return float(rule["min_mm"])
    return float(cl["default_min_mm"])


def _is_frame_body(world, bid: str) -> bool:
    base = bid.split("#")[0]
    return any(b[0] == base for b in world.frame_bodies)


def check_sweep(proj: Project) -> list[CheckResult]:
    results = []
    step = float(proj.layout["clearance"].get("step_deg", 0.25))
    for name, cph in proj.speeds:
        world = World(proj, cph)
        worst: dict[tuple[str, str], tuple[float, float, float]] = {}  # pair -> (margin, dist, theta)
        violations: dict[tuple[str, str], list[float]] = {}
        for t in frange(step):
            carrier_side = [b for b in world.moving_bodies(t) if not _is_frame_body(world, b[0])]
            others = world.static_bodies(t) + world.frame_body_list(t)
            pairs_t = [(m, o) for m in carrier_side for o in others]
            pairs_t += [(f, st) for f in world.frame_body_list(t) for st in world.static_bodies(t)]
            for (mid, mpoly), (sid, spoly) in pairs_t:
                if True:
                    d = mpoly.distance(spoly)
                    if mpoly.intersects(spoly) and mpoly.intersection(spoly).area > 1e-9:
                        d = -mpoly.intersection(spoly).area ** 0.5  # rough penetration depth
                    req = clearance_required(proj, mid, sid, t)
                    margin = d - req
                    key = (mid, sid)
                    if key not in worst or margin < worst[key][0]:
                        worst[key] = (margin, d, t)
                    if margin < -1e-6:
                        violations.setdefault(key, []).append(t)
        details = []
        for (m, s), angles in sorted(violations.items()):
            _, d, t = worst[(m, s)]
            details.append(f"{m} vs {s}: below required clearance from {angles[0]:.2f} to {angles[-1]:.2f} deg; "
                           f"worst {d:.2f} mm at {t:.2f} deg"
                           + (" (INTERFERENCE)" if d < 0 else ""))
        tight = sorted(((v[0], k, v) for k, v in worst.items() if (k not in violations)), key=lambda x: x[0])[:4]
        for margin, (m, s), (_, d, t) in tight:
            details.append(f"tightest OK: {m} vs {s}: {d:.2f} mm at {t:.2f} deg (margin {margin:.2f} mm)")
        results.append(CheckResult("SWEEP-CLEARANCE", FAIL if violations else PASS,
                                   f"{len(frange(step))} steps @ {cph:g} cph, {len(violations)} pairs in violation",
                                   details, speed=name))
    return results


# --------------------------------------------------------------- product path
def _at_port(proj: Project, x: float, z: float, port: str, world=None) -> tuple[bool, float, float]:
    if world is not None:
        px, pz, p = world.port(port)
    else:
        p = proj.layout["ports"][port]
        px, pz = p["x"], p["z"]
    dx, dz = x - px, z - pz
    return abs(dx) <= p["tol_x"] and abs(dz) <= p["tol_z"], dx, dz


def _vel(world: World, t: float) -> float:
    _, vx, _ = world.ax_x.eval(t)
    _, vz, _ = world.ax_z.eval(t)
    return math.hypot(vx, vz) * omega_deg_s(world.cph)


def check_product(proj: Project) -> list[CheckResult]:
    results = []
    vel_eps = float(proj.layout["ports"].get("max_speed_at_port_mm_s", 5.0))
    slip = proj.param("sheet_slip_accel_mm_s2")
    for name, cph in proj.speeds:
        world = World(proj, cph)
        on, off = world.grip

        # PICK: vacuum effective while still parked at pick port, and stays parked until then
        ok_on, dx, dz = _at_port(proj, *world.carrier(on), "pick", world)
        issues = []
        if not ok_on:
            issues.append(f"vacuum becomes effective at {on:.2f} deg but carrier is {dx:+.2f} mm x / {dz:+.2f} mm z "
                          f"from the pick port: picks air, or the wrong sheet")
        if _vel(world, on) > vel_eps:
            issues.append(f"carrier moving {_vel(world, on):.0f} mm/s when vacuum becomes effective")
        cmd_on = proj.cycle["valves"][world.grip_valve]["on"]
        t = cmd_on
        while in_window(t, (cmd_on, on)) and t < cmd_on + 360:
            if not _at_port(proj, *world.carrier(t), "pick", world)[0]:
                issues.append(f"carrier leaves pick port at {t % 360:.2f} deg, before vacuum is established ({on:.2f} deg)")
                break
            t += 0.05
        results.append(CheckResult("PROD-PICK", FAIL if issues else PASS,
                                   f"grip effective {on:.2f} deg @ {cph:g} cph", issues, speed=name))

        # PLACE: release at place port, carrier at rest
        ok_off, dx, dz = _at_port(proj, *world.carrier(off), "place", world)
        issues = []
        if not ok_off:
            issues.append(f"vacuum releases at {off:.2f} deg with carrier {dx:+.2f} mm x / {dz:+.2f} mm z from the place port: "
                          f"product lands off-register or is dropped from height")
        if _vel(world, off) > vel_eps:
            issues.append(f"carrier moving {_vel(world, off):.0f} mm/s at release: product is thrown, not placed")
        results.append(CheckResult("PROD-PLACE", FAIL if issues else PASS,
                                   f"release effective {off:.2f} deg, registration error {dx:+.3f} mm @ {cph:g} cph",
                                   issues, speed=name))

        # CARRY: inertial load on a gripped sheet
        peak, at = 0.0, None
        t = on
        span = (off - on) % 360.0
        for k in range(int(span / 0.1) + 1):
            tt = (on + k * 0.1) % 360.0
            _, _, ax = world.ax_x.eval(tt)
            _, _, az = world.ax_z.eval(tt)
            a = math.hypot(ax, az) * omega_deg_s(cph) ** 2
            if a > peak:
                peak, at = a, tt
        issues = []
        if peak > slip:
            issues.append(f"peak carrier acceleration {peak:,.0f} mm/s^2 at {at:.2f} deg exceeds sheet slip limit "
                          f"{slip:,.0f} mm/s^2: sheet shifts on the vacuum plate")
        results.append(CheckResult("PROD-CARRY", FAIL if issues else PASS,
                                   f"peak accel while gripped {peak:,.0f} / {slip:,.0f} mm/s^2 @ {cph:g} cph",
                                   issues, speed=name))
    return results


# --------------------------------------------------------------------- glue
def check_glue(proj: Project) -> list[CheckResult]:
    g = proj.layout.get("glue")
    if not g:
        return []
    results = []
    plen = Polygon(proj.layout["product"]["polygon"]).bounds  # minx, minz, maxx, maxz
    bead = g["bead"]
    for name, cph in proj.speeds:
        world = World(proj, cph)
        on, off = world.valve_window(g["valve"])
        span = (off - on) % 360.0
        xs, gaps, off_product = [], [], 0
        n = max(int(span / 0.01), 2)
        for k in range(n + 1):
            t = (on + span * k / n) % 360.0
            cx, cz = world.carrier(t)
            sx = g["nozzle_x"] - cx  # position on the sheet under the nozzle
            if not world.gripped(t) or not (plen[0] <= sx <= plen[2]):
                off_product += 1
                continue
            xs.append(sx)
            droop = world.sheet.at(t, sx) if world.sheet is not None else 0.0
            gaps.append(cz + plen[1] + droop - g["nozzle_z"])
        issues = []
        if off_product:
            issues.append(f"{off_product / (n + 1):.0%} of the glue shot lands off the product (on the machine)")
        if xs:
            lo, hi = min(xs), max(xs)
            if abs(lo - bead["start_mm"]) > bead["tol_mm"] or abs(hi - bead["end_mm"]) > bead["tol_mm"]:
                issues.append(f"bead {lo:.2f}-{hi:.2f} mm from edge; spec {bead['start_mm']}-{bead['end_mm']} "
                              f"+/-{bead['tol_mm']} mm")
            gmin, gmax = min(gaps), max(gaps)
            if gmin < g["gap"]["min_mm"] or gmax > g["gap"]["max_mm"]:
                issues.append(f"nozzle gap {gmin:.2f}-{gmax:.2f} mm; spec {g['gap']['min_mm']}-{g['gap']['max_mm']} mm")
            summary = f"bead {lo:.2f}-{hi:.2f} mm, gap {gmin:.2f}-{gmax:.2f} mm @ {cph:g} cph"
        else:
            summary = f"no glue on product @ {cph:g} cph"
            issues.append("glue never lands on the product")
        results.append(CheckResult("GLUE-BEAD", FAIL if issues else PASS, summary, issues, speed=name))
    return results


def _endpoint(world: World, ref: str, theta: float):
    """pose (x, z) and velocity (vx, vz) of a hand-off endpoint: a frame's product reference, or a port."""
    if ref.startswith("port:"):
        px, pz, _ = world.port(ref[5:])
        return (px, pz), (0.0, 0.0)
    fx, fz = world.frame_pos(ref, theta)
    rx, rz = world.frames[ref].get("product_ref", [0.0, 0.0])
    return (fx + rx, fz + rz), world.frame_vel(ref, theta)


def check_handoffs(proj: Project) -> list[CheckResult]:
    """Every place the product changes owner: positions must coincide and velocities must match
    (a flying hand-off onto a moving conveyor needs matched speed, not zero speed)."""
    hos = proj.layout.get("handoffs", [])
    results = []
    for ho in hos:
        for name, cph in proj.speeds:
            world = World(proj, cph)
            t = world.event_angle(ho["at"])
            (ax, az), (avx, avz) = _endpoint(world, ho["from"], t)
            (bx, bz), (bvx, bvz) = _endpoint(world, ho["to"], t)
            dx, dz = ax - bx, az - bz
            dvx, dvz = avx - bvx, avz - bvz
            vtol = float(ho.get("vel_tol_mm_s", 5.0))
            issues = []
            if abs(dx) > ho["tol_mm"] or abs(dz) > ho["tol_mm"]:
                issues.append(f"position mismatch at {t:.2f} deg: dx {dx:+.3f} mm, dz {dz:+.3f} mm (tol {ho['tol_mm']})")
            if math.hypot(dvx, dvz) > vtol:
                issues.append(f"velocity mismatch at {t:.2f} deg: {ho['from']} ({avx:.0f}, {avz:.0f}) vs "
                              f"{ho['to']} ({bvx:.0f}, {bvz:.0f}) mm/s (tol {vtol}): product is dragged, thrown or skids")
            results.append(CheckResult(ho["id"], FAIL if issues else PASS,
                                       f"{ho['from']} -> {ho['to']} at {ho['at']} ({t:.2f} deg): dx {dx:+.3f} mm, "
                                       f"dv {math.hypot(dvx, dvz):.1f} mm/s @ {cph:g} cph", issues, speed=name))
    return results


def check_sheet(proj: Project) -> list[CheckResult]:
    if "sheet_bending_stiffness_mNm" not in proj.data["params"]["params"]:
        return []
    results = []
    limit = proj.param("sheet_max_deflection_mm")
    for name, cph in proj.speeds:
        world = World(proj, cph)
        sh = world.sheet
        wmin, tmin, wmax, tmax = sh.envelope()
        issues = []
        if max(-wmin, wmax) > limit:
            issues.append(f"overhang deflection {wmin:+.2f}/{wmax:+.2f} mm exceeds {limit} mm")
        notes = [f"first bending mode of the overhang: {sh.first_mode_hz:.1f} Hz; clamped under plate "
                 f"{sh.clamp[0]:.0f}-{sh.clamp[1]:.0f} mm",
                 f"max droop {wmin:+.2f} mm at {tmin:.1f} deg, max lift {wmax:+.2f} mm at {tmax:.1f} deg",
                 "deformed sheet is used by SWEEP-CLEARANCE and GLUE-BEAD",
                 "NOT modelled: edgewise aeroelastic flutter, in-plane buckling, curl, air cushion -> PT video test"]
        results.append(CheckResult("SHEET-DYN", FAIL if issues else PASS,
                                   f"droop {wmin:+.2f} mm / lift {wmax:+.2f} mm, f1 {sh.first_mode_hz:.0f} Hz @ {cph:g} cph",
                                   issues + notes, speed=name))
    return results


def check_req_refs(proj: Project) -> list[CheckResult]:
    """Station requirements that carry out a machine requirement reference it by id and carry no copy of its text.
    Also catches a requirement that looks copied from the machine file without a reference."""
    issues = [msg for _, kind, msg in proj.ref_issues]
    likely = []
    if proj.machine:
        import difflib
        mreq = proj.machine.get("requirements") or []
        for r in proj.data["requirements"]["requirements"]:
            if r.get("implements"):
                continue
            for m in mreq:
                ratio = difflib.SequenceMatcher(None, r["text"].lower(), str(m.get("text", "")).lower()).ratio()
                if ratio > 0.85:
                    likely.append(f"{r['id']} reads like a copy of machine requirement {m['id']} ({ratio:.0%} the same "
                                  f"wording): replace it with `implements: {m['id']}` so it cannot drift")
    elif any(r.get("implements") for r in proj.data["requirements"]["requirements"]):
        issues.append("requirements say `implements:` but this station is not inside a machine folder")
    if not issues and not likely and not proj.machine:
        return []
    n = sum(1 for r in proj.data["requirements"]["requirements"] if r.get("implements"))
    return [CheckResult("REQ-REFS", FAIL if issues else WARN if likely else PASS,
                        f"{n} station requirements reference machine requirements; {len(issues)} problems, "
                        f"{len(likely)} likely copies", issues + likely)]


ALL_CHECKS = [check_req_refs, check_handoffs, check_sheet, check_cycle_law, check_cycle_limits, check_valve_timing, check_sweep, check_product, check_glue]


# Checks that test bookkeeping (cross-references, the lock, policies), not physics: reading a guessed number
# does not make their result a claim about the machine.
BOOKKEEPING = {"BOM-XREF", "IO-MAP", "PLC-GEN", "PLC-COMPILE", "CHECK-LOCK", "ACT-POLICY", "FMEA", "SAFETY",
               "ACCEPTANCE", "REQ-REFS", "TEXT-NUMBERS"}
PROVEN_SOURCES = {"requirement", "datasheet", "measured", "derived", "user_confirmed"}


def unproven_inputs(proj: Project, reads: set) -> list[str]:
    """Plain-language list of the unconfirmed numbers among `reads`."""
    params = proj.data["params"]["params"]
    tests = {t["id"]: t for t in proj.data["tests"]["tests"]}
    from .integrity import _decisions
    decisions = {d["id"]: d for d in _decisions(proj)}
    parts = {p.get("id"): p for p in (proj.data.get("bom") or {}).get("parts", [])}
    out = []
    for kind, name in sorted(reads, key=lambda x: (x[0], str(x[1]))):
        if kind == "param" and name in params:
            e = params[name]
            src = e.get("source")
            if src in PROVEN_SOURCES:
                continue
            val = f"{name} = {dict.__getitem__(e, 'value'):g} {e.get('unit', '')}".rstrip()
            tid = e.get("calibrated_by")
            t = tests.get(tid, {})
            test = (f"bench test {tid} ({t.get('title', '?')}, ${t.get('est_cost_usd', '?')}"
                    + (", already run: enter the measured value)" if t.get("status") == "done" else ", not run yet)")
                    ) if tid else ""
            if src == "user_estimate":
                d = decisions.get(e.get("decision"), {})
                out.append(f"{val}: estimate by {d.get('by', '?')} ({e.get('decision', 'no decision id')})"
                           + (f"; settled by {test}" if test else ""))
            else:
                out.append(f"{val}: Claude's guess; settled by {test or 'NO TEST NAMED'}, "
                           f"or by the chief engineer confirming or estimating it")
        elif kind == "spec":
            pid, key = str(name).split(".", 1)
            part = parts.get(pid)
            if not part:
                continue
            unv = [str(u).split()[0] for u in part.get("unverified", [])]
            if (part.get("fidelity") or {}).get("specs", "estimate") == "estimate" or key in unv:
                out.append(f"{pid} {key}: estimated spec, not from a datasheet yet (look it up)")
    return out


def _tracked(proj, fn, *a) -> list[CheckResult]:
    from .project import tracking
    with tracking() as reads:
        res = fn(proj, *a)
    for r in res:
        own = r.data.pop("_own_reads", None)          # sub-checks that tracked their own inputs
        rr = own if own is not None else reads
        guesses = list(r.data.pop("extra_unproven", []) or []) + unproven_inputs(proj, rr)
        r.data["reads"] = sorted(f"{k}:{n}" for k, n in rr)
        if not guesses or r.check_id in BOOKKEEPING:
            continue
        r.data["unproven"] = guesses
        if r.status == PASS:
            r.status = NOTVER
            r.details[:0] = ["No problem found, but not proven: this result rests on numbers nobody has confirmed:"] + \
                            [f"  - {g}" for g in guesses]
        elif r.status in (WARN, FAIL):
            r.details += ["This result also rests on unconfirmed numbers:"] + [f"  - {g}" for g in guesses]
    return res


def run_all(proj: Project) -> list[CheckResult]:
    from .bom import run_bom
    from .sil import run_sil
    from .sweep3d import run_3d
    out = []
    for fn in ALL_CHECKS:
        out.extend(_tracked(proj, fn))
    out.extend(_tracked(proj, run_3d))
    from .cam import run_cams
    from .policy import check_actuation
    out.extend(_tracked(proj, run_cams))
    out.extend(check_actuation(proj))
    from .stacks import run_stacks
    out.extend(_tracked(proj, run_stacks))
    from .line import check_line
    out.extend(_tracked(proj, check_line))
    out.extend(_tracked(proj, run_bom))
    out.extend(_tracked(proj, run_sil))
    from .timing import station_timing
    out.extend(_tracked(proj, station_timing))
    from .textlint import check_text_numbers
    out.extend(check_text_numbers(proj))
    from .safety import check_safety, check_fmea
    out.extend(check_safety(proj))
    known = {r.check_id for r in out}
    out.extend(check_fmea(proj, known))
    from .integrity import check_lock
    out.extend(check_lock(proj))
    _apply_acceptances(proj, out)
    return out


def _apply_acceptances(proj, results):
    """A chief-engineer acceptance (acceptances.yaml, written by the human) turns a specific WARN into
    ACCEPTED. A FAIL can never be accepted. Acceptances are part of the check lock."""
    acc = proj.data.get("acceptances", {}).get("accepted", [])
    for a in acc:
        hit = False
        for r in results:
            if r.check_id == a["check"] and (a.get("speed") in (None, r.speed)):
                hit = True
                if r.status == WARN:
                    r.status = "ACCEPTED"
                    r.details.insert(0, f"ACCEPTED by {a['by']} on {a['date']}: {a['reason']}"
                                        + (f" Conditions: {a['conditions']}" if a.get("conditions") else ""))
                elif r.status == FAIL:
                    r.details.insert(0, f"acceptance by {a['by']} exists but this result FAILS: acceptances cover WARN only")
        if not hit:
            results.append(CheckResult("ACCEPTANCE", WARN, f"acceptance for {a['check']} matches no result",
                                       ["stale acceptance: remove it or fix the check id"]))
