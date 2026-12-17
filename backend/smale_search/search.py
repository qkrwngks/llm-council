"""Local minimization of Q over critical-point positions (CPU only, no API).

A configuration is k critical points with c_1 = 1 fixed. Positions are kept
at relative separation >= min_sep (points may not merge: merging is the known
equality limit Q -> 1 and tells us nothing) and |c| <= radius.

Free baseline sweep over small multiplicities:
  PYTHONPATH=backend backend/.venv/bin/python -m smale_search.search --max-mult 4
"""
import argparse
import json
import time
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations_with_replacement
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

from smale_search.evaluate import certify_result, format_points, q_value, separation

SYMMETRIES = ("none", "conjugate", "real")


def n_free(k: int, symmetry: str) -> int:
    """How many points (c_2..c_k) a seed specifies."""
    return 1 if symmetry == "conjugate" else k - 1


def unpack(x: np.ndarray, symmetry: str) -> np.ndarray:
    """Free parameters -> critical points, with c_1 = 1."""
    if symmetry == "real":
        return np.concatenate([[1.0 + 0j], x.astype(complex)])
    if symmetry == "conjugate":  # k = 3: c_3 = conj(c_2), a real polynomial up to scaling
        c2 = complex(x[0], x[1])
        return np.array([1.0 + 0j, c2, c2.conjugate()])
    return np.concatenate([[1.0 + 0j], x[0::2] + 1j * x[1::2]])


def pack(points: list[complex], symmetry: str) -> np.ndarray:
    """Seed points for c_2..c_k -> free parameters."""
    if symmetry == "real":
        return np.array([p.real for p in points])
    return np.array([v for p in points for v in (p.real, p.imag)])


def objective(x, m, symmetry, min_sep, radius):
    c = unpack(x, symmetry)
    a = np.abs(c)
    if not np.all(np.isfinite(c)) or a.min() < 1e-6:
        return 1e6
    # Linear walls push back into the allowed region instead of a hard reject.
    return q_value(c, m) + 10 * max(0.0, min_sep - separation(c)) + max(0.0, a.max() - radius)


def optimize(m, seed_points, symmetry="none", min_sep=0.1, radius=10.0) -> dict:
    m = np.asarray(m)
    res = minimize(objective, pack(seed_points, symmetry), args=(m, symmetry, min_sep, radius),
                   method="Nelder-Mead",
                   options={"xatol": 1e-9, "fatol": 1e-12, "maxiter": 4000, "maxfev": 8000})
    c = unpack(res.x, symmetry)
    sep = separation(c)
    return {
        "multiplicities": [int(v) for v in m],
        "symmetry": symmetry,
        "min_sep": min_sep,
        "points": [[float(z.real), float(z.imag)] for z in c],
        "q": float(q_value(c, m)),
        "separation": float(sep),
        "on_wall": bool(sep <= min_sep * 1.01),
        "feasible": bool(sep >= min_sep * 0.999 and np.abs(c).max() <= radius * 1.001),
    }


def random_seeds(rng, k, count, symmetry, radius=4.0):
    def point():
        return complex(rng.uniform(-radius, radius), 0.0 if symmetry == "real" else rng.uniform(-radius, radius))
    return [[point() for _ in range(n_free(k, symmetry))] for _ in range(count)]


def run_job(job):
    """Best feasible result over a list of seeds (one process-pool task)."""
    m, seeds, symmetry, min_sep = job
    results = [r for r in (optimize(m, s, symmetry, min_sep) for s in seeds) if r["feasible"]]
    return min(results, key=lambda r: r["q"], default=None)


def chunked(m, seeds, symmetry, min_sep, size=8):
    """Split one job's seeds so a process pool can spread it across cores."""
    return [(m, seeds[i:i + size], symmetry, min_sep) for i in range(0, len(seeds), size)]


def sweep(max_mult: int, k: int, seeds_per: int, min_sep: float, workers: int, rng_seed=0):
    rng = np.random.default_rng(rng_seed)
    jobs = []
    for m in combinations_with_replacement(range(1, max_mult + 1), k):
        for symmetry in ("none", "conjugate") if k == 3 else ("none",):
            jobs += chunked(list(m), random_seeds(rng, k, seeds_per, symmetry), symmetry, min_sep, 25)
    best: dict[tuple, dict] = {}
    with ProcessPoolExecutor(workers) as pool:
        for r in pool.map(run_job, jobs):
            if r is None:
                continue
            key = (tuple(r["multiplicities"]), r["symmetry"])
            if key not in best or r["q"] < best[key]["q"]:
                best[key] = r
    return sorted(best.values(), key=lambda r: r["q"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=3, help="number of distinct critical points")
    ap.add_argument("--max-mult", type=int, default=4)
    ap.add_argument("--seeds", type=int, default=100, help="random starts per pattern")
    ap.add_argument("--min-sep", type=float, default=0.1)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    started = time.time()
    results = sweep(args.max_mult, args.k, args.seeds, args.min_sep, args.workers)
    for r in results[:5]:
        r["certificate"] = certify_result(r)
    elapsed = time.time() - started
    out = Path(args.out or Path(__file__).with_name("runs") / time.strftime("baseline-%Y%m%d-%H%M%S.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"args": vars(args), "seconds": round(elapsed, 1), "results": results}, indent=2))
    print(f"{len(results)} patterns in {elapsed:.0f}s -> {out}")
    print(f"{'multiplicities':16} {'sym':10} {'Q':>10} {'sep':>6}  best points (c1=1)")
    for r in results[:15]:
        print(f"{str(r['multiplicities']):16} {r['symmetry']:10} {r['q']:10.6f} {r['separation']:6.3f}  "
              f"{format_points(r, 4)}")
    found = any(r["certificate"]["counterexample"] for r in results[:5])
    print("\nexact check of top 5:", "COUNTEREXAMPLE FOUND" if found else "all Q >= 1 (no counterexample)")
    for r in results[:5]:
        print(f"  {r['multiplicities']} exact Q = {r['certificate']['q']:.9f}")


if __name__ == "__main__":
    main()
