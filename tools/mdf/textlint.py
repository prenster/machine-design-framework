"""TEXT-NUMBERS: numbers quoted in notes and rationale that went stale when the design changed.

Two ways a note can quote a design number:
  - `{param_name}` in any note/why/rationale/... text: reports show the current value. Unknown names are flagged.
  - a plain number. This lint looks at the project's own git history: when a value changed, any free text in the
    same entry, or text that names that parameter, still quoting the old value is flagged. "was 0.3" /
    "previously 0.3" / "from 0.3" are history and are left alone.
WARN only: it is a heuristic about prose, not a check on the machine.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

from .checks import PASS, WARN, CheckResult
from .integrity import TEXT_KEYS

NUM = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?![\w.]*\w)")
HISTORY = re.compile(r"\b(was|previously|from|formerly|old|used to be)\s*$", re.I)
REF = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
UNIT_AFTER = re.compile(r"\s?(mm/s\^?2|mm/s|mm|ms|deg|cph|ml|l|nm|n|kg|hz|%|s|bar|mbar|w|a|v|um|gsm|rpm)\b", re.I)
_CACHE: dict = {}


def _leaves(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            if k in TEXT_KEYS:
                continue
            yield from _leaves(v, path + (str(k),))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _leaves(v, path + (f"[{i}]",))
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        yield path, float(node)


def _texts(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            if k in TEXT_KEYS and isinstance(v, str):
                yield path, k, v
            else:
                yield from _texts(v, path + (str(k),))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _texts(v, path + (f"[{i}]",))


def _unit_of(doc, path) -> str | None:
    """unit of a params-style entry ({value, unit}) or of a key ending in _mm/_ms/_deg..."""
    node = doc
    for k in path[:-1]:
        node = node[int(k[1:-1])] if k.startswith("[") else node.get(k) if isinstance(node, dict) else None
        if node is None:
            return None
    if isinstance(node, dict) and path[-1] == "value" and isinstance(node.get("unit"), str):
        return node["unit"].lower()
    m = re.search(r"_(mm|ms|deg|cph|nm|kg|hz|pct|s)$", path[-1])
    return {"pct": "%"}.get(m.group(1), m.group(1)) if m else None


def _git(root: Path, *args) -> str:
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _history(root: Path, fname: str, depth: int = 25) -> list[tuple[str, dict]]:
    revs = _git(root, "log", f"-n{depth}", "--format=%h", "--", fname).split()
    out = []
    for rev in revs:
        rel = _git(root, "ls-files", "--full-name", fname).strip() or fname
        txt = _git(root, "show", f"{rev}:{rel}")
        try:
            doc = yaml.safe_load(txt)
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict):
            out.append((rev, doc))
    return out


def _fmt(v: float) -> str:
    return f"{v:g}"


def check_text_numbers(proj) -> list[CheckResult]:
    root = Path(proj.root)
    head = _git(root, "rev-parse", "HEAD").strip()
    params = proj.data["params"]["params"]
    findings, refs = [], 0
    for f in sorted(root.glob("*.yaml")):
        try:
            cur = yaml.safe_load(f.read_text())
        except yaml.YAMLError:
            continue
        if not isinstance(cur, dict):
            continue
        current = dict(_leaves(cur))
        key = (str(f.resolve()), head, f.stat().st_mtime)
        if key not in _CACHE:
            old: dict = {}
            for rev, doc in _history(root, f.name):
                for path, v in _leaves(doc):
                    if path in current and abs(current[path] - v) > 1e-9:
                        old.setdefault(path, {}).setdefault(_fmt(v), rev)
            _CACHE[key] = old
        old = _CACHE[key]
        for tpath, tkey, text in _texts(cur):
            for name in REF.findall(text):
                refs += 1
                if name not in params:
                    findings.append(f"{f.name} {'.'.join(tpath)}.{tkey}: {{{name}}} is not a parameter")
            clean = REF.sub("", text)
            for m in NUM.finditer(clean):
                tok = _fmt(float(m.group()))
                if HISTORY.search(clean[:m.start()]):
                    continue
                um = UNIT_AFTER.match(clean, m.end())
                unit_after = um.group(1).lower() if um else None
                for lpath, olds in old.items():
                    if tok not in olds or _fmt(current[lpath]) == tok:
                        continue
                    leaf_unit = _unit_of(cur, lpath)
                    if unit_after and leaf_unit and unit_after != leaf_unit:
                        continue          # "15 ml" is not the 15 ms that changed
                    same_entry = lpath[:len(tpath)] == tpath and len(lpath) - len(tpath) <= 2
                    nm = lpath[-2] if lpath[-1] == "value" and len(lpath) >= 2 else lpath[-1]
                    named = len(nm) >= 4 and not nm.startswith("[") and re.search(rf"\b{re.escape(nm)}\b", text)
                    if same_entry or named:
                        findings.append(
                            f"{f.name} {'.'.join(tpath) or '(top)'}.{tkey} says {m.group()}, but "
                            f"{'.'.join(lpath)} changed from {tok} to {_fmt(current[lpath])} (commit {olds[tok]}): "
                            f"update the text, or write {{{lpath[-2] if lpath[-1] == 'value' else lpath[-1]}}}"
                            f" so it always shows the current value")
                        break
    findings = sorted(set(findings))
    return [CheckResult("TEXT-NUMBERS", WARN if findings else PASS,
                        f"notes quoting design numbers: {len(findings)} stale or broken, {refs} live {{param}} references",
                        findings[:40])]


def render(text: str, proj) -> str:
    """Replace {param} with its current value and unit, for reports."""
    params = proj.data["params"]["params"]

    def sub(m):
        e = params.get(m.group(1))
        if e is None:
            return m.group(0)
        return f"{dict.__getitem__(e, 'value'):g} {e.get('unit', '')}".rstrip()
    return REF.sub(sub, text)
