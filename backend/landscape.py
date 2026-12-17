"""Numeric landscape: what a free CPU search says about a problem before any model plans.

A ladder chosen by intuition aims anywhere; a ladder that sees where an inequality
is tight, which term dominates where, and how the margin moves with the parameters
aims at the mechanism. A landscape tool computes that once per project, for free,
and the planner, the ladder and the pattern reader all read the same summary.

Tools are problem-specific numeric searches registered in TOOLS. Their output is
evidence, never a proof: only Lean (or an exact certificate) decides anything.
"""
import os
import time

import numpy as np

TOP = 10      # lowest configurations kept per wall
SHOWN = 3     # of those, how many the models read
RULE = ('When "landscape" (a free numeric search of the problem) is given, use it as evidence, not proof:\n'
        "aim at where the claim is tight (lowest values, near-equality configurations) and at the structure\n"
        "it shows (which term dominates at the minima, how the margin moves with the parameters); spend\n"
        "nothing on what it already shows far from tight.")


def _dual_smale(params):
    """Dual Smale ratio Q = d * max_i |P(c_i)/c_i| over critical point configurations
    (c_1 = 1), minimized per multiplicity pattern by smale_search; Q >= 1 is the claim."""
    from smale_search.evaluate import certify_result, ratios
    from smale_search.search import sweep

    k = int(params.get("k", 3))
    max_mult = int(params.get("max_mult", 6))
    seeds = int(params.get("seeds", 24))
    walls = [float(s) for s in params.get("min_seps", [0.1, 0.5])]
    workers = int(params.get("workers", max(1, (os.cpu_count() or 2) - 1)))
    out = {"tool": "dual_smale", "params": {"k": k, "max_mult": max_mult, "seeds": seeds, "min_seps": walls},
           "claim": "Q = d·max_i |P(c_i)/c_i| ≥ 1, c_1 = 1, critical points kept apart by min_sep", "by_wall": []}
    for wall in walls:
        best = sweep(max_mult, k, seeds, wall, workers)
        rows = []
        for r in best:
            c = np.array([complex(x, y) for x, y in r["points"]])
            m = np.array(r["multiplicities"])
            d = int(m.sum()) + 1
            s = np.abs(ratios(c, m))
            rows.append({"multiplicities": r["multiplicities"], "degree": d, "symmetry": r["symmetry"],
                         "q": round(r["q"], 6), "on_wall": r["on_wall"],
                         "points": [[round(x, 5), round(y, 5)] for x, y in r["points"]],
                         "dominant": int(s.argmax()), "ratios_scaled": [round(v * d, 5) for v in s]})
        by_degree = {d: min(r["q"] for r in rows if r["degree"] == d) for d in sorted({r["degree"] for r in rows})}
        top = rows[:TOP]
        for row in top[:SHOWN]:   # exact arithmetic at rational points near the best minima
            row["certified"] = certify_result(row)
        out["by_wall"].append({
            "min_sep": wall, "patterns": len(rows),
            "min_q": rows[0]["q"] if rows else None,
            "share_on_wall": round(sum(r["on_wall"] for r in rows) / max(1, len(rows)), 3),
            "min_q_by_degree": {str(d): q for d, q in by_degree.items()},
            "best_by_symmetry": {sym: min((r["q"] for r in rows if r["symmetry"] == sym), default=None)
                                 for sym in sorted({r["symmetry"] for r in rows})},
            "dominant_at_minimum": {str(i): sum(r["dominant"] == i for r in rows) for i in range(k)},
            "lowest": top})
    lows = [w["min_q"] for w in out["by_wall"] if w["min_q"] is not None]
    out["summary"] = f"최솟값 {min(lows):.4f}" if lows else "결과 없음"
    return out


TOOLS = {"dual_smale": _dual_smale}


def run(tool, params):
    """Blocking (CPU): call from a thread."""
    if tool not in TOOLS:
        raise ValueError(f"알 수 없는 수치 지형 도구입니다: {tool}. 가능한 도구: {', '.join(TOOLS)}")
    started = time.time()
    result = TOOLS[tool](params or {})
    return result | {"created_at": started, "seconds": round(time.time() - started, 1)}


def view(p):
    """What the models read: the summary with only the lowest few configurations per wall."""
    land = p.get("landscape")
    if not land:
        return None
    return {k: land[k] for k in ("tool", "claim", "params") if k in land} | {
        "by_wall": [w | {"lowest": w["lowest"][:SHOWN]} for w in land.get("by_wall", [])]}


def context(p):
    """{"landscape": view} for a prompt, or {} when the project has none."""
    shown = view(p)
    return {"landscape": shown} if shown else {}
