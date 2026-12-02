"""Timing across cycles, stations and clocks (timing.yaml).

The cycle diagram describes one product on one master over 0-360 deg. Some conflicts only exist between
consecutive products ("the next feed may not start until the plate has returned from the previous set") or
between two masters tied by a sensor (our machine slaved to a binder's clamp signal, with a latency range).
This check puts every declared event on a real time axis, in milliseconds, for several consecutive cycles, at
every speed, format and mode, and at both ends of every latency range, and reports the worst margin of every
declared relation.

Event instance k = the occurrence that starts in machine cycle k. Time zero = machine angle 0 of cycle 0.
Station angle = machine angle + phase_deg (machine.yaml); so an event at station angle a starts at
T * (k + ((a - phase) mod 360) / 360).

timing.yaml:
  clocks:                       # optional: other masters tied to ours by a signal
    binder:
      tie: {station: transfer, at_deg: 0}   # where our machine sees the binder's signal
      latency_ms: [5, 15]       # the binder event happened this long before we saw it
  events:
    feed:       {station: feed, from_deg: 20, to_deg: 120}         # interval of a station's cycle
    release:    {station: feed, valve: vacuum, edge: off}          # effective valve edge (ms delays included)
    grip:       {station: transfer, valve: vacuum}                 # whole effective valve window
    dwell:      {station: press, at_deg: 100, duration_ms: 250}    # start angle + fixed time
    clamp:      {clock: binder, at_deg: 30, duration_ms: 300}      # on the other master: its degrees after the
                                                                   # tie (at_ms for a fixed time instead)
  relations:
    - id: T-FEED-AFTER-RETURN
      text: "the next feed starts only after the plate is back"
      first: {event: plate_return, edge: end}
      then:  {event: feed, edge: start, cycle: 1}    # cycle: instance offset relative to `first`
      min_gap_ms: 10
    - id: T-PRESS-VS-FEED
      exclusive: [press_down, feed]                  # never overlap, in any pair of nearby cycles
      min_gap_ms: 0
  (`modes: [...]` on any relation or event limits it to those operating modes.)
"""
from __future__ import annotations

import itertools

from .checks import FAIL, PASS, CheckResult, World

K_RANGE = range(-2, 3)


class TimingError(Exception):
    pass


class _Ctx:
    def __init__(self, stations: dict, cph: float, latencies: dict, doc: dict):
        self.stations = stations          # sid -> (proj, phase_deg)
        self.cph = cph
        self.T = 3600_000.0 / cph         # ms per cycle
        self.lat = latencies
        self.doc = doc
        self._worlds = {}

    def world(self, sid):
        if sid not in self._worlds:
            proj, _ = self.stations[sid]
            self._worlds[sid] = World(proj, self.cph)
        return self._worlds[sid]

    def _sid(self, ev):
        sid = ev.get("station")
        if sid is None:
            if len(self.stations) != 1:
                raise TimingError(f"event {ev} needs `station:` (this machine has several)")
            sid = next(iter(self.stations))
        if sid not in self.stations:
            raise TimingError(f"unknown station {sid!r} in timing.yaml")
        return sid

    def _angle_time(self, sid, angle, k):
        _, phase = self.stations[sid]
        return self.T * (k + ((angle - phase) % 360.0) / 360.0)

    def interval(self, name: str, k: int) -> tuple[float, float]:
        ev = self.doc["events"].get(name)
        if ev is None:
            raise TimingError(f"unknown event {name!r}")
        if "clock" in ev:
            ck = self.doc.get("clocks", {}).get(ev["clock"])
            if ck is None:
                raise TimingError(f"unknown clock {ev['clock']!r}")
            tie = self.interval_raw(ck["tie"], k)[0]
            # the other master runs one cycle per product too (slaved): its degrees scale with our cycle time
            start = (tie - self.lat[ev["clock"]] + float(ev.get("at_ms", 0.0))
                     + self.T * float(ev.get("at_deg", 0.0)) / 360.0)
            return start, start + float(ev.get("duration_ms", 0.0))
        return self.interval_raw(ev, k)

    def interval_raw(self, ev: dict, k: int) -> tuple[float, float]:
        sid = self._sid(ev)
        proj, _ = self.stations[sid]
        if "valve" in ev:
            on, off = self.world(sid).valve_window(ev["valve"])
            edge = {True: "on", False: "off"}.get(ev.get("edge"), ev.get("edge"))   # YAML: bare on/off = bool
            if edge in ("on", "off"):
                t = self._angle_time(sid, on if edge == "on" else off, k)
                return t, t + float(ev.get("duration_ms", 0.0))
            a, b = on, off
        elif "from_deg" in ev:
            a, b = proj.num(ev["from_deg"]), proj.num(ev["to_deg"])
        elif "at_deg" in ev:
            a = b = proj.num(ev["at_deg"])
        else:
            raise TimingError(f"event {ev} needs valve, from_deg/to_deg or at_deg")
        start = self._angle_time(sid, a, k)
        if "duration_ms" in ev:
            return start, start + proj.num(ev["duration_ms"])
        return start, start + self.T * (((b - a) % 360.0) / 360.0)


def _edge(iv, edge):
    return iv[0] if edge == "start" else iv[1]


def _worst(rel: dict, doc: dict, stations: dict, speeds, lat_axes):
    """Smallest margin of one relation over every speed and latency combination: (margin, what, where)."""
    worst = None
    for name, cph in speeds:
        for combo in (itertools.product(*lat_axes) if lat_axes else [()]):
            ctx = _Ctx(stations, cph, dict(combo), doc)
            lat_txt = ", ".join(f"{c} latency {v:g} ms" for c, v in combo)
            where = f"{cph:g} cph" + (f", {lat_txt}" if lat_txt else "")
            if "exclusive" in rel:
                a, b = rel["exclusive"]
                need = float(rel.get("min_gap_ms", 0.0))
                ia = ctx.interval(a, 0)
                for k in K_RANGE:
                    ib = ctx.interval(b, k)
                    gap = max(ib[0] - ia[1], ia[0] - ib[1])          # negative = overlap
                    what = (f"{a} (cycle 0: {ia[0]:.1f}-{ia[1]:.1f} ms) and {b} (cycle {k}: {ib[0]:.1f}-{ib[1]:.1f} ms) "
                            + (f"overlap by {-gap:.1f} ms" if gap < 0 else f"are {gap:.1f} ms apart"))
                    if worst is None or gap - need < worst[0]:
                        worst = (gap - need, what, where)
            else:
                f, t = rel["first"], rel["then"]
                tf = _edge(ctx.interval(f["event"], 0), f.get("edge", "end"))
                c = int(t.get("cycle", 0))
                tt = _edge(ctx.interval(t["event"], c), t.get("edge", "start"))
                need = float(rel.get("min_gap_ms", 0.0))
                nxt = " of the next product" if c == 1 else f" (cycle {c:+d})" if c else ""
                what = (f"{f['event']} {f.get('edge', 'end')} at {tf:.1f} ms, then {t['event']} "
                        f"{t.get('edge', 'start')}{nxt} at {tt:.1f} ms: {tt - tf:.1f} ms apart, needs >= {need:g} ms")
                if worst is None or (tt - tf) - need < worst[0]:
                    worst = ((tt - tf) - need, what, where)
    return worst


def _latency_guesses(clocks: dict) -> list[str]:
    out = []
    for c, ck in clocks.items():
        src = ck.get("source", "assumed")
        if src in ("requirement", "datasheet", "measured", "user_confirmed"):
            continue
        who = f"estimate ({ck.get('decision', '?')})" if src == "user_estimate" else "Claude's guess"
        how = f"bench test {ck['calibrated_by']}" if ck.get("calibrated_by") else \
            "the host-machine documentation or a scope trace of the signal"
        out.append(f"{c} latency {ck['latency_ms'][0]:g}-{ck['latency_ms'][1]:g} ms: {who}; settled by {how}")
    return out


def run_timing(doc: dict, stations: dict, speeds: list[tuple[str, float]], label: str = "") -> list[CheckResult]:
    """stations: sid -> (Project, phase_deg). One result per relation, worst case over speeds and latencies.
    Each result carries the inputs it read, so NOT VERIFIED names only the numbers that relation depends on."""
    from .project import tracking
    if not doc or not doc.get("relations"):
        return []
    clocks = doc.get("clocks") or {}
    lat_axes = [[(c, float(v)) for v in clocks[c].get("latency_ms", [0, 0])] for c in clocks]
    lat_guess = _latency_guesses(clocks)
    results = []
    for rel in doc["relations"]:
        names = [rel["first"]["event"], rel["then"]["event"]] if "first" in rel else list(rel.get("exclusive", []))
        uses_clock = any("clock" in (doc.get("events", {}).get(n) or {}) for n in names)
        with tracking() as reads:
            try:
                worst = _worst(rel, doc, stations, speeds, lat_axes if uses_clock else [])
            except TimingError as e:
                results.append(CheckResult(rel["id"], FAIL, f"timing definition error: {e}", [str(e)]))
                continue
        m, what, where = worst
        text = rel.get("text", "")
        ok = m >= -1e-9
        results.append(CheckResult(
            rel["id"], PASS if ok else FAIL,
            f"{text + ': ' if text else ''}worst margin {m:+.1f} ms ({where}{', ' + label if label else ''})",
            [f"worst case: {what} ({where})",
             ("holds at every speed" + (" and latency" if uses_clock else "") + " checked") if ok else
             "does not hold: change the cycle (angles, phase, speed range) or the order of operations"],
            data={"_own_reads": set(reads), "extra_unproven": lat_guess if uses_clock else []}))
    return results


def station_timing(proj) -> list[CheckResult]:
    """timing.yaml inside a single station: consecutive-cycle relations on that station alone."""
    doc = proj.data.get("timing")
    if not doc:
        return []
    return run_timing(doc, {None: (proj, 0.0)}, proj.speeds)
