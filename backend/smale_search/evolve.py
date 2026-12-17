"""AlphaEvolve-style search: models propose where to look, the CPU evaluates.

Each generation one panel model (round-robin) reads the archive of best
configurations so far and proposes search jobs (multiplicity patterns,
symmetry, starting points). The local optimizer in search.py runs them and the
results feed the next generation. Model output is parsed as data and
validated; no model-written code runs on this machine. Any configuration
with Q < 1 is re-checked with exact rational arithmetic (evaluate.certify).

THIS SPENDS API CREDITS. From the repository root:
  PYTHONPATH=backend backend/.venv/bin/python -m smale_search.evolve --generations 10 --max-cost 20
"""
import argparse
import asyncio
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent / ".env")

from llm_json import decode_json  # noqa: E402
from models import get_clients, track_usage  # noqa: E402
from pricing import budget_cost  # noqa: E402
from smale_search.evaluate import certify_result, format_points  # noqa: E402
from smale_search.search import SYMMETRIES, chunked, n_free, random_seeds, run_job  # noqa: E402

PROPOSER_SYSTEM = r"""You direct a computer search on the dual Smale mean value conjecture.

Setting: P'(z) = prod_j (1 - z/c_j)^{m_j} with distinct nonzero critical points
c_j and multiplicities m_j, P(0) = 0, n = sum m_j, d = n + 1, and
  S_i = P(c_i)/c_i = int_0^1 prod_j (1 - t c_i/c_j)^{m_j} dt.
Conjecture: Q := d * max_i |S_i| >= 1. Q is scale invariant, so c_1 = 1 is fixed.
Proved: one critical point gives Q = 1 exactly; two distinct critical points
always give Q >= 1, approaching 1 only as they merge. Merging is therefore
uninteresting: every job enforces a minimum relative separation min_sep.

You cannot run the evaluator. You propose jobs; a Nelder-Mead optimizer runs
them from your starting points (plus optional random starts) and you see the
best Q per job next generation. Use the archive to form hypotheses (where Q
dips, which multiplicity patterns or geometries come closest to 1, whether
minima sit on the separation wall or in the interior) and design jobs that
test them. Spend some jobs exploiting the best region and some exploring
patterns nobody tried (more critical points, unbalanced or large
multiplicities, symmetric families).

Return ONLY a JSON object:
{"hypothesis": "what you expect and why, 1-3 sentences",
 "proposals": [{"multiplicities": [m_1, ..., m_k],
                "symmetry": "none" | "conjugate" | "real",
                "min_sep": 0.1,
                "seeds": [[[re, im], ...], ...],
                "random_seeds": 10,
                "note": "what this job tests"}]}
Rules: 2 <= k <= 5; each m_j in 1..40; sum m_j <= 80. A seed lists the points
c_2..c_k (k-1 points); "conjugate" needs k = 3 and a seed is [[re, im]] for c_2
with c_3 = conj(c_2); "real" uses only the re parts. Coordinates in [-10, 10].
min_sep in [0.01, 1]. At most 20 seeds and 50 random_seeds per job."""

MAX_PROPOSALS = 8
# Float Q is exact up to rounding; certifying costs < 1 s, so check anything close.
CERTIFY_BELOW = 1 + 1e-3


def validate(p: dict) -> tuple[list[int], list[list[complex]], str, float, int]:
    """(multiplicities, seeds, symmetry, min_sep, random_seeds) or ValueError."""
    m = [int(x) for x in p["multiplicities"]]
    k = len(m)
    if not 2 <= k <= 5 or not all(1 <= x <= 40 for x in m) or sum(m) > 80:
        raise ValueError(f"multiplicities out of range: {m}")
    symmetry = p.get("symmetry", "none")
    if symmetry not in SYMMETRIES or (symmetry == "conjugate" and k != 3):
        raise ValueError(f"bad symmetry {symmetry!r} for k={k}")
    min_sep = float(p.get("min_sep", 0.1))
    if not 0.01 <= min_sep <= 1:
        raise ValueError(f"min_sep out of range: {min_sep}")
    need = n_free(k, symmetry)
    seeds = []
    for seed in (p.get("seeds") or [])[:20]:
        pts = [complex(float(z[0]), 0.0 if symmetry == "real" else float(z[1])) for z in seed]
        if len(pts) != need or any(abs(z.real) > 10 or abs(z.imag) > 10 for z in pts):
            raise ValueError(f"seed needs {need} points within [-10, 10]: {seed}")
        seeds.append(pts)
    return m, seeds, symmetry, min_sep, max(0, min(50, int(p.get("random_seeds", 0))))


def describe(r: dict) -> str:
    wall = "on separation wall" if r["on_wall"] else "interior"
    return (f"m={r['multiplicities']} sym={r['symmetry']} min_sep={r['min_sep']} -> "
            f"Q={r['q']:.6f} ({wall}, sep={r['separation']:.3f}) at c2..ck = {format_points(r)}")


def load_baseline() -> list[dict]:
    rows = [r for f in sorted((HERE / "runs").glob("baseline-*.json")) for r in json.loads(f.read_text())["results"]]
    return sorted(rows, key=lambda r: r["q"])


def build_prompt(archive, last_gen, errors, gen, generations, spent, max_cost):
    parts = [f"Generation {gen} of {generations}. Budget used ${spent:.2f} of ${max_cost:.2f}."]
    parts.append("Best configurations found so far (lowest Q first):\n"
                 + ("\n".join(describe(r) for r in archive[:20]) or "none yet"))
    if last_gen:
        parts.append(f"Last generation's hypothesis: {last_gen['hypothesis']}\nIts job results:\n"
                     + "\n".join(f"- {j['note']}: " + (describe(j["best"]) if j["best"] else "no feasible result")
                                 for j in last_gen["jobs"]))
    if errors:
        parts.append("Your previous output had problems, fix them:\n" + "\n".join(errors))
    parts.append(f"Propose up to {MAX_PROPOSALS} jobs.")
    return "\n\n".join(parts)


async def main(args):
    clients = {k: c for k, c in get_clients().items() if not c.is_mock and k != "math"}
    if not clients and not args.allow_mock:
        raise SystemExit("API 키가 있는 모델이 없습니다. (--allow-mock은 파이프라인 점검용)")
    clients = clients or get_clients()
    seats = list(clients)
    out = Path(args.out or HERE / "runs" / time.strftime("evolve-%Y%m%d-%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    log = out / "generations.jsonl"
    rng = np.random.default_rng(args.seed)

    archive = load_baseline()[: args.archive_from_baseline]
    last_gen, errors, spent, found = None, [], 0.0, None
    loop = asyncio.get_running_loop()
    with ProcessPoolExecutor(args.workers) as pool:
        for gen in range(1, args.generations + 1):
            if spent >= args.max_cost:
                print(f"예산 ${args.max_cost} 도달(또는 가격표에 없는 모델), 중단")
                break
            seat = seats[(gen - 1) % len(seats)]
            prompt = build_prompt(archive, last_gen, errors, gen, args.generations, spent, args.max_cost)
            errors, raw, plan = [], [], {}
            with track_usage() as usage:
                try:
                    plan = decode_json(await clients[seat].complete(PROPOSER_SYSTEM, prompt, tools=True))
                    raw = list(plan.get("proposals") or [])[:MAX_PROPOSALS]
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}"[:300])
            cost = budget_cost(usage)
            spent += cost

            jobs = []  # (note, job)
            for p in raw:
                try:
                    m, seeds, symmetry, min_sep, n_random = validate(p)
                except (KeyError, TypeError, ValueError) as exc:
                    errors.append(f"proposal {p!r:.120}: {exc}")
                    continue
                seeds += random_seeds(rng, len(m), n_random, symmetry)
                if seeds:
                    jobs.append((str(p.get("note", ""))[:200], (m, seeds, symmetry, min_sep)))

            # Chunk each job's seeds so all cores stay busy, then take each job's best.
            chunk_lists = [chunked(*job) for _, job in jobs]
            chunk_results = await asyncio.gather(*(loop.run_in_executor(pool, run_job, c)
                                                   for chunks in chunk_lists for c in chunks))
            gen_jobs, i = [], 0
            for (note, _), chunks in zip(jobs, chunk_lists):
                found_here = [r for r in chunk_results[i:i + len(chunks)] if r]
                i += len(chunks)
                best = min(found_here, key=lambda r: r["q"], default=None)
                if best:
                    if best["q"] < CERTIFY_BELOW:
                        best["certificate"] = certify_result(best)
                        found = found or (best if best["certificate"].get("counterexample") else None)
                    archive.append(best)
                gen_jobs.append({"note": note, "best": best})
            archive.sort(key=lambda r: r["q"])

            last_gen = {"hypothesis": str(plan.get("hypothesis", ""))[:500], "jobs": gen_jobs}
            with log.open("a") as f:
                f.write(json.dumps({"generation": gen, "proposer": seat, "cost_usd": cost,
                                    "spent_usd": round(spent, 4), "errors": errors, **last_gen},
                                   ensure_ascii=False) + "\n")
            if archive:
                print(f"[gen {gen}] {clients[seat].name}: {len(jobs)} jobs, {len(errors)} rejected, "
                      f"best Q={archive[0]['q']:.6f} ${spent:.2f}", flush=True)
            else:
                print(f"[gen {gen}] no results", flush=True)
            if found:
                print("\n*** 정확 산술로 확인된 반례 ***\n" + json.dumps(found["certificate"], indent=2))
                break

    (out / "archive.json").write_text(json.dumps(archive[:200], indent=2))
    print(f"\n결과: {out}\n상위 5개:")
    for r in archive[:5]:
        print("  " + describe(r))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--generations", type=int, default=10)
    ap.add_argument("--max-cost", type=float, default=20.0,
                    help="USD estimate; stop starting new generations (unpriced models count as over budget)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--archive-from-baseline", type=int, default=20)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out")
    ap.add_argument("--allow-mock", action="store_true")
    asyncio.run(main(ap.parse_args()))
