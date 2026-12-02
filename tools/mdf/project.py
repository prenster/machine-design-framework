"""Load and schema-validate a machine/station project directory."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from .motion import Axis

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schemas"

FILES = {
    "requirements": "requirements.yaml",
    "params": "params.yaml",
    "cycle": "cycle.yaml",
    "layout": "layout.yaml",
    "tests": "tests.yaml",
}
OPTIONAL = {
    "bom": "bom.yaml",
    "constraints": "constraints.yaml",
    "io_list": "io_list.yaml",
    "assembly3d": "assembly3d.yaml",
    "sil": "sil.yaml",
    "stacks": "stacks.yaml",
    "safety": "safety.yaml",
    "fmea": "fmea.yaml",
    "acceptances": "acceptances.yaml",
    "interfaces": "interfaces.yaml",
    "decisions": "decisions.yaml",
    "timing": "timing.yaml",
}



# ------------------------------------------------------------------ read tracking
# Every check runs inside `tracking()`. Reads of a parameter value, of a part spec, or any use of a number
# computed from parameters by an '=expression' are recorded, so the report can say which numbers a verdict
# rests on. A check whose result depends on an unproven number cannot report PASS (see checks.run_all).
import contextvars
from contextlib import contextmanager

_READS: contextvars.ContextVar = contextvars.ContextVar("mdf_reads", default=None)


def _note(*tags) -> None:
    s = _READS.get()
    if s is not None:
        s.update(tags)


@contextmanager
def tracking():
    reads: set = set()
    tok = _READS.set(reads)
    try:
        yield reads
    finally:
        _READS.reset(tok)


class _Param(dict):
    """One params.yaml entry; reading its value is recorded."""
    def __getitem__(self, k):
        if k == "value":
            _note(("param", self.__dict__.get("_name")))
        return super().__getitem__(k)

    def get(self, k, d=None):
        if k == "value" and k in self:
            _note(("param", self.__dict__.get("_name")))
        return super().get(k, d)


class _Specs(dict):
    """One bom.yaml part's specs; reading a spec is recorded."""
    def __getitem__(self, k):
        _note(("spec", f"{self.__dict__.get('_pid')}.{k}"))
        return super().__getitem__(k)

    def get(self, k, d=None):
        if k in self:
            _note(("spec", f"{self.__dict__.get('_pid')}.{k}"))
        return super().get(k, d)


def _mk_dep():
    """float that records the parameters it was computed from whenever it is used."""
    def wrap(name):
        base = getattr(float, name)

        def f(self, *a):
            _note(*(("param", n) for n in self._deps))
            return base(self, *a)
        f.__name__ = name
        return f
    ns = {"__slots__": ("_deps",), "__repr__": float.__repr__}
    for n in ("__float__", "__int__", "__add__", "__radd__", "__sub__", "__rsub__", "__mul__", "__rmul__",
              "__truediv__", "__rtruediv__", "__floordiv__", "__mod__", "__pow__", "__neg__", "__abs__",
              "__lt__", "__le__", "__gt__", "__ge__", "__eq__", "__ne__", "__round__", "__format__", "__bool__"):
        ns[n] = wrap(n)
    ns["__hash__"] = float.__hash__

    def new(cls, v, deps):
        o = float.__new__(cls, v)
        o._deps = tuple(deps)
        return o
    ns["__new__"] = new
    ns["__reduce__"] = lambda self: (float, (float(self),))
    return type("_Dep", (float,), ns)


_Dep = _mk_dep()


class _Lazy(dict):
    """All values present (a plain mapping for scripts and expressions), but each lookup is recorded."""
    def __getitem__(self, k):
        _note((self.__dict__["_kind"], self.__dict__["_fmt"].format(k)))
        return super().__getitem__(k)

    def get(self, k, d=None):
        if k in self:
            return self[k]
        return d


def values(proj, kind: str = "param", pid: str | None = None, specs: dict | None = None) -> dict:
    """params as {name: value}, or one part's specs as {key: value}, with read tracking."""
    if kind == "param":
        src = {k: dict.__getitem__(v, "value") for k, v in proj.data["params"]["params"].items()}
        d = _Lazy(src)
        d.__dict__.update(_kind="param", _fmt="{}")
    else:
        src = {k: (dict.__getitem__(v, "value") if isinstance(v, dict) and "value" in v else v)
               for k, v in dict.items(specs or {})}
        d = _Lazy(src)
        d.__dict__.update(_kind="spec", _fmt=f"{pid}.{{}}")
    return d


class ProjectError(Exception):
    pass


@dataclass
class Project:
    root: Path
    variant: str | None = None
    mode: str | None = None
    machine: dict | None = None     # {root, station, doc, requirements, decisions} when inside a machine folder
    ref_issues: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)   # files as written (before variant overrides and expressions)
    data: dict = field(default_factory=dict)
    axes: dict[str, Axis] = field(default_factory=dict)

    def param(self, name: str) -> float:
        try:
            return float(self.data["params"]["params"][name]["value"])
        except KeyError as e:
            raise ProjectError(f"unknown parameter {name!r}") from e

    def num(self, v) -> float:
        """A number, or the name of a parameter."""
        return self.param(v) if isinstance(v, str) else float(v)

    @property
    def speeds(self) -> list[tuple[str, float]]:
        p = self.data["params"]["params"]
        return [(k, float(p[k]["value"])) for k in ("speed_min_cph", "speed_nom_cph", "speed_max_cph")]

    @property
    def layout(self) -> dict:
        return self.data["layout"]

    @property
    def cycle(self) -> dict:
        return self.data["cycle"]


def _substitute(node, ns):
    """Strings beginning with '=' are expressions over parameter names, e.g. '=sheet_length_mm + 2'."""
    if isinstance(node, dict):
        return {k: _substitute(v, ns) for k, v in node.items()}
    if isinstance(node, list):
        return [_substitute(v, ns) for v in node]
    if isinstance(node, str) and node.startswith("="):
        import ast
        from .bom import _eval
        try:
            tree = ast.parse(node[1:].strip(), mode="eval")
            val = _eval(tree, ns)
        except Exception as e:  # noqa: BLE001
            raise ProjectError(f"cannot evaluate expression {node!r}: {e}") from e
        deps = sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in ns})
        if deps and isinstance(val, (int, float)) and not isinstance(val, bool):
            return _Dep(float(val), deps)
        return val
    return node


# ------------------------------------------------------------------ machine context
def find_machine(root: str | Path) -> Path | None:
    """The machine folder a station sits in: the nearest parent holding machine.yaml."""
    r = Path(root).resolve()
    for d in r.parents:
        if (d / "machine.yaml").exists():
            return d
    return None


def _yaml(path: Path):
    if not path.exists():
        return None
    with path.open() as fh:
        return yaml.safe_load(fh)


def machine_context(station_root: str | Path) -> dict | None:
    mroot = find_machine(station_root)
    if mroot is None:
        return None
    doc = _yaml(mroot / "machine.yaml") or {}
    jsonschema.validate(doc, json.loads((SCHEMA_DIR / "machine.schema.json").read_text()))
    here = Path(station_root).resolve()
    sid = next((st["id"] for st in doc.get("stations", []) if (mroot / st["path"]).resolve() == here), None)
    if sid is None:
        raise ProjectError(f"{station_root} is inside machine {mroot} but not listed in its machine.yaml stations")
    return {"root": mroot, "station": sid, "doc": doc,
            "requirements": (_yaml(mroot / "requirements.yaml") or {}).get("requirements", []),
            "decisions": (_yaml(mroot / "decisions.yaml") or {}).get("decisions", []) or []}


def modes(root: str | Path) -> list[str]:
    """Operating modes defined for this station (machine-wide and station-level); [] if none."""
    out = []
    ctx = machine_context(root)
    if ctx:
        out += list((ctx["doc"].get("modes") or {}).keys())
    with (Path(root) / "params.yaml").open() as fh:
        out += [m for m in (yaml.safe_load(fh).get("modes") or {}) if m not in out]
    return out


def _filter_modes(node, mode):
    """List items tagged `modes: [...]` exist only in those modes; the tag itself is removed after filtering."""
    if isinstance(node, dict):
        return {k: _filter_modes(v, mode) for k, v in node.items() if k != "modes" or not _is_tag(v)}
    if isinstance(node, list):
        out = []
        for v in node:
            if isinstance(v, dict) and _is_tag(v.get("modes")) and mode is not None and mode not in v["modes"]:
                continue
            out.append(_filter_modes(v, mode))
        return out
    return node


def _is_tag(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _mode_overrides(doc: dict, mode: str, ctx: dict | None) -> dict:
    mm = ((ctx or {}).get("doc", {}).get("modes") or {}).get(mode)
    sm = (doc.get("modes") or {}).get(mode)
    if mm is None and sm is None:
        raise ProjectError(f"unknown mode {mode!r}")
    over = {}
    if mm:
        for k, v in (mm.get("speeds") or {}).items():
            over[k] = v
        for k, v in (mm.get("params") or {}).items():
            if k in doc["params"]:
                over[k] = v                       # machine-wide: applies where the station has the parameter
        for k, v in (((mm.get("stations") or {}).get(ctx["station"]) or {}).get("params") or {}).items():
            if k not in doc["params"]:
                raise ProjectError(f"mode {mode} sets unknown param {k} on station {ctx['station']}")
            over[k] = v
    for k, v in (sm or {}).items():
        if k not in doc["params"]:
            raise ProjectError(f"mode {mode} (params.yaml) overrides unknown param {k}")
        over[k] = v
    return over


def _resolve_refs(doc: dict, ctx: dict | None, mode, issues: list) -> dict:
    mreq = {r["id"]: r for r in _filter_modes((ctx or {}).get("requirements", []), mode)}
    for r in doc.get("requirements", []):
        mid = r.get("implements")
        if not mid:
            continue
        if "text" in r:
            issues.append((r["id"], "copy", f"{r['id']} repeats the text of {mid}: delete its text; it comes from "
                                            f"the machine requirements"))
        m = mreq.get(mid)
        if m is None:
            issues.append((r["id"], "unresolved", f"{r['id']} implements {mid}, which is not in the machine "
                                                  f"requirements" + (" (or not in force in this mode)" if mode else "")))
            r.setdefault("text", f"(unresolved: {mid})")
            r.setdefault("category", "process")
            continue
        r.setdefault("text", m["text"])
        r.setdefault("category", m.get("category", "process"))
    return doc


def variants(root: str | Path) -> list[str]:
    with (Path(root) / "params.yaml").open() as fh:
        doc = yaml.safe_load(fh)
    return list((doc.get("variants") or {}).keys())


def load(root: str | Path, variant: str | None = None, mode: str | None = None) -> Project:
    root = Path(root)
    proj = Project(root=root)
    proj.variant = variant
    proj.mode = mode
    proj.machine = machine_context(root)
    ns = None
    for key, fname in list(FILES.items()) + list(OPTIONAL.items()):
        path = root / fname
        if not path.exists():
            if key in OPTIONAL:
                continue
            raise ProjectError(f"missing {fname} in {root}")
        with path.open() as fh:
            doc = yaml.safe_load(fh)
        import copy
        proj.raw[key] = copy.deepcopy(doc)
        if key == "params":
            vs = doc.get("variants") or {}
            if variant is not None:
                if variant not in vs:
                    raise ProjectError(f"unknown variant {variant!r}; params.yaml defines {list(vs)}")
                for name, val in vs[variant].items():
                    if name not in doc["params"]:
                        raise ProjectError(f"variant {variant} overrides unknown param {name}")
                    doc["params"][name] = {**doc["params"][name], "value": val}
            if mode is not None:
                for name, val in _mode_overrides(doc, mode, proj.machine).items():
                    doc["params"][name] = {**doc["params"][name], "value": val}
            ns = {k: v["value"] for k, v in doc["params"].items()}
            # a mode or variant value may itself be an expression over the base parameters
            for k, v in list(ns.items()):
                if isinstance(v, str) and v.startswith("="):
                    ns[k] = _substitute(v, ns)
                    doc["params"][k] = {**doc["params"][k], "value": ns[k]}
        elif ns is not None:
            doc = _substitute(doc, ns)
        doc = _filter_modes(doc, mode)
        if key == "requirements":
            doc = _resolve_refs(doc, proj.machine, mode, proj.ref_issues)
        schema_path = SCHEMA_DIR / f"{key}.schema.json"
        schema = json.loads(schema_path.read_text())
        try:
            jsonschema.validate(doc, schema)
        except jsonschema.ValidationError as e:
            loc = "/".join(str(p) for p in e.absolute_path) or "(root)"
            raise ProjectError(f"{fname}: schema error at {loc}: {e.message}") from e
        proj.data[key] = doc
    for name, entry in list(proj.data["params"]["params"].items()):
        w = _Param(entry)
        w.__dict__["_name"] = name
        proj.data["params"]["params"][name] = w
    for part in (proj.data.get("bom") or {}).get("parts") or []:
        if isinstance(part, dict) and isinstance(part.get("specs"), dict):
            sp = _Specs(part["specs"])
            sp.__dict__["_pid"] = part.get("id")
            part["specs"] = sp
    for axis_id, spec in proj.cycle["axes"].items():
        proj.axes[axis_id] = Axis(axis_id, spec)
    return proj
