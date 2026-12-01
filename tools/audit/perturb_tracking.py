"""Proves the read tracking behind NOT VERIFIED: change each assumed number by 37 % and confirm that every
result that moves lists that number as an input. Any HOLE means a check reads a number the tracking misses.
Run: python tools/audit/perturb_tracking.py   (CI runs it on Linux; about 5 minutes)."""
import sys, re, multiprocessing as mp
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import warnings; warnings.filterwarnings("ignore")
from mdf.project import load
from mdf.checks import run_all

def sig(results):
    out = {}
    for r in results:
        if r.check_id in ("CHECK-LOCK",): continue
        key = (r.check_id, r.speed)
        num = re.sub(r"\s+", " ", r.summary + " | " + " ".join(d for d in r.details if not d.startswith(("  - ", "No problem", "This result also"))))
        out[key] = (r.status.replace("NOT VERIFIED", "PASS"), num, set(r.data.get("reads", [])))
    return out

def run(arg):
    name = arg
    p = load(str(ROOT / 'examples/pick-glue-place'), 'nominal')
    if name:
        e = p.data["params"]["params"][name]
        v = dict.__getitem__(e, "value")
        dict.__setitem__(e, "value", v * 1.37 + (0.01 if v == 0 else 0))
        from mdf import motion
        for aid, spec in p.cycle["axes"].items():
            p.axes[aid] = motion.Axis(aid, spec)
    return name, sig(run_all(p))

if __name__ == "__main__":
    import yaml
    params = yaml.safe_load(open('examples/pick-glue-place/params.yaml'))["params"]
    names = [k for k, v in params.items() if v.get("source") == "assumed"]
    with mp.Pool(4) as pool:
        res = dict(pool.map(run, [None] + names))
    base = res[None]
    holes = 0
    for n in names:
        for key, (st, num, reads) in res[n].items():
            b = base.get(key)
            if b and (b[0], b[1]) != (st, num) and f"param:{n}" not in b[2]:
                holes += 1
                print(f"HOLE: {n} changes {key} but it is not tracked as an input")
        moved = sum(1 for k in res[n] if base.get(k) and (base[k][0], base[k][1]) != res[n][k][:2])
        print(f"{n}: moved {moved} results")
    print("holes:", holes)
    sys.exit(1 if holes else 0)
