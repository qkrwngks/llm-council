"""Does the council make a model better? Same problems, same model, same budget.

Arms (each problem gets the same list-price cost cap and time cap in every arm):

  raw      the writer model alone: it writes a whole proof, Lean checks it, the
           error goes back, until verified or the budget is spent
  council  the full pipeline on the same fixed statement: perspective shift,
           several plans reviewed by each other, lemmas, the sketch engine with
           automation and experience, proof runs until verified or budget spent

The benchmark auto-confirms every planned statement (a human would review them;
the goal itself is fixed, so a verified goal is a real result either way).

Experience is part of the council arm. Each invocation uses its own database
(<output>.db) unless --db names one: run the set twice on the same --db to see
what the council learned from the first pass.

  check statements only (no API):   python council_bench.py --check
  verifier smoke test (no API):     python council_bench.py --fixtures --problems benchmarks/small_theorems.json
  see what a run would spend:       python council_bench.py --arms raw,council --tiers easy,medium
  run it (SPENDS API CREDITS):      python council_bench.py --arms raw,council --tiers easy,medium --spend
  summarize a finished report:      python council_bench.py --report results.json
"""
import argparse
import asyncio
import json
import os
import time
import uuid
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).with_name(".env"))

import lean_repl  # noqa: E402
import lean_runner  # noqa: E402
import proof_orchestrator as po  # noqa: E402
import storage  # noqa: E402
from llm_json import decode_json  # noqa: E402
from models import get_clients, quota_blocked, track_usage  # noqa: E402
from pricing import budget_cost, cost_of  # noqa: E402
from proof_types import RunRequest  # noqa: E402

PROBLEMS = Path(__file__).with_name("benchmarks") / "council_v1.json"
TIERS = ("easy", "medium", "hard", "frontier")
MAX_RAW_CALLS = 30
STALE_RUNS = 2   # council proof runs in a row without a newly verified node before giving up


def load(path, tiers, ids=None):
    """Problems of the given tiers (a file without tiers, like the fixture sets, counts as all)."""
    problems = [p for p in json.loads(Path(path).read_text())
                if p.get("tier", tiers[0] if tiers else "") in tiers and (not ids or p["id"] in ids)]
    for p in problems:
        lean_runner.validate_fragment(p["statement"])
    return problems


async def check(problems):
    """Every statement elaborates in the pinned Lean + Mathlib (proved by sorry: no API)."""
    bad = 0
    for p in problems:
        response = await lean_repl.respond(f"import Mathlib\ntheorem bench_check : {p['statement']} := by\n  sorry", 120)
        errors = [m["data"] for m in response.get("messages") or [] if m.get("severity") == "error"]
        bad += bool(errors)
        print(f"{'✗' if errors else '✓'} {p['id']}" + (f": {errors[0][:300]}" if errors else ""), flush=True)
    return bad


async def fixtures(problems):
    """Verifier smoke test: every stored reference proof must pass the full verifier
    (fragment policy, one-shot Lean, axiom check). No API."""
    bad = 0
    for p in problems:
        if "proof" not in p:
            continue
        result = await lean_runner.verify(p["statement"], p["proof"])
        bad += result["status"] != "verified"
        print(f"{'✓' if result['status'] == 'verified' else '✗'} {p['id']}: {result['status']}", flush=True)
    return bad


async def raw_arm(problem, writer, cap, seconds):
    """The model alone with Lean feedback: PROOF_SYSTEM, the fixed statement, the last errors."""
    attempts, started, error = [], time.monotonic(), None
    with track_usage() as usage:
        try:
            async with asyncio.timeout(seconds):
                while len(attempts) < MAX_RAW_CALLS and budget_cost(usage) < cap:
                    prompt = {"problem": problem["problem"], "fixed_statement": problem["statement"],
                              "verified_dependencies": [],
                              "previous_attempts": [{k: a.get(k, "")[-3000:] for k in ("proof", "status", "log")}
                                                    for a in attempts[-3:]]}
                    output = await writer.complete(po.PROOF_SYSTEM, json.dumps(prompt, ensure_ascii=False))
                    try:
                        proof = decode_json(output)["proof"]
                        if not isinstance(proof, str) or not proof.strip():
                            raise ValueError("proof가 비어 있습니다.")
                    except (ValueError, KeyError, TypeError) as exc:
                        attempts.append({"status": "invalid_output", "log": str(exc)})
                        continue
                    result = await lean_runner.verify(problem["statement"], proof)
                    attempts.append({"proof": proof, "status": result["status"], "log": result.get("log", "")})
                    if result["status"] in ("verified", "unavailable"):
                        break
        except TimeoutError:
            pass
        except Exception as exc:   # a provider failure ends this arm, not the benchmark
            error = str(exc)[:300]
    return {"verified": any(a["status"] == "verified" for a in attempts), "calls": len(usage), "error": error,
            "attempts": len(attempts), "cost_usd": cost_of(usage), "seconds": round(time.monotonic() - started, 1)}


async def council_arm(problem, req, cap, seconds):
    """The pipeline on a fresh project whose goal is the fixed statement."""
    started = time.monotonic()
    p = storage.save_project({"id": "bench-" + uuid.uuid4().hex[:12], "title": problem["id"], "problem": problem["problem"],
                              "assumptions": "", "formal_statement": problem["statement"], "created_at": time.time(),
                              "status": "draft", "plan": None, "nodes": [], "reviews": [], "sources": [],
                              "events": [], "runs": []}, new=True)

    def spent():
        return sum(r.get("estimated_cost_usd") or 0 for r in storage.get_project(p["id"])["runs"])

    async def run_once(config):
        left, budget = min(seconds - (time.monotonic() - started), 7200), cap - spent()
        if left < 30 or budget <= 0.001:
            return None
        po.launch(storage.get_project(p["id"]), RunRequest(**config | {"max_seconds": int(left),
                                                                         "max_cost_usd": round(budget, 4)}))
        await po.TASKS[p["id"]]
        return storage.get_project(p["id"])

    base = req.model_dump() | {"target": None}
    project = await run_once(base)
    stale = 0
    while project is not None and project["nodes"] and project["status"] not in ("verified", "conditionally_verified"):
        for node in project["nodes"]:          # the benchmark stands in for the human review
            if not node["confirmed"]:
                po.confirm(node)
        project["status"] = po.project_status(project)
        storage.save_project(project)
        before = sum(n["status"] == "verified" for n in project["nodes"])
        project = await run_once(base)
        if project is None or project["runs"][-1]["status"] in ("budget", "timeout", "failed"):
            break
        stale = 0 if sum(n["status"] == "verified" for n in project["nodes"]) > before else stale + 1
        if stale >= STALE_RUNS:
            break
    project = storage.get_project(p["id"])
    goal = po.goal_of(project)
    runs = project["runs"]
    return {"verified": bool(goal and goal["status"] == "verified"), "project": project["id"],
            "calls": sum(len(r["calls"]) for r in runs), "runs": len(runs),
            "lemmas_verified": sum(n["status"] == "verified" for n in project["nodes"] if n["id"] != "goal"),
            "cost_usd": round(sum(r.get("estimated_cost_usd") or 0 for r in runs), 4),
            "seconds": round(time.monotonic() - started, 1),
            "last_run": runs[-1]["status"] if runs else None,
            "error": next((e["text"][:300] for e in reversed(project["events"]) if e["kind"] == "error"), None)}


def summarize(rows):
    table = defaultdict(lambda: {"problems": 0, "verified": 0, "cost_usd": 0.0, "seconds": 0.0})
    for r in rows:
        for key in ((r["arm"], r["tier"]), (r["arm"], "all")):
            t = table[key]
            t["problems"] += 1
            t["verified"] += r["verified"]
            t["cost_usd"] += r.get("cost_usd") or 0
            t["seconds"] += r["seconds"]
    out = {f"{arm}/{tier}": v | {"cost_usd": round(v["cost_usd"], 4), "seconds": round(v["seconds"], 1),
                                 "cost_per_verified": round(v["cost_usd"] / v["verified"], 4) if v["verified"] else None}
           for (arm, tier), v in sorted(table.items())}
    by_problem = defaultdict(dict)
    for r in rows:
        by_problem[r["id"]][r["arm"]] = r["verified"]
    if all(len(v) >= 2 for v in by_problem.values()) and by_problem:
        arms = sorted({a for v in by_problem.values() for a in v})
        if {"raw", "council"} <= set(arms):
            out["paired"] = {"council_only": sorted(i for i, v in by_problem.items() if v.get("council") and not v.get("raw")),
                             "raw_only": sorted(i for i, v in by_problem.items() if v.get("raw") and not v.get("council")),
                             "both": sorted(i for i, v in by_problem.items() if v.get("raw") and v.get("council"))}
    return out


def markdown(summary):
    lines = ["| arm / tier | verified | cost (US$) | cost per verified | seconds |", "|---|---|---|---|---|"]
    for key, v in summary.items():
        if key != "paired":
            per = "-" if v["cost_per_verified"] is None else f"{v['cost_per_verified']:.2f}"
            lines.append(f"| {key} | {v['verified']}/{v['problems']} | {v['cost_usd']:.2f} | {per} | {v['seconds']:.0f} |")
    if "paired" in summary:
        lines += ["", f"council only: {', '.join(summary['paired']['council_only']) or '-'}",
                  f"raw only: {', '.join(summary['paired']['raw_only']) or '-'}"]
    return "\n".join(lines)


def write(path, report):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    tmp.replace(path)


async def main(args):
    tiers = tuple(t for t in args.tiers.split(",") if t)
    problems = load(args.problems, tiers, set(args.ids.split(",")) if args.ids else None)
    arms = [a for a in args.arms.split(",") if a]
    if args.check or args.fixtures:
        bad = await (fixtures(problems) if args.fixtures else check(problems))
        await lean_repl.pool().close()
        raise SystemExit(1 if bad else 0)
    ceiling = len(problems) * len(arms) * args.budget
    print(f"{len(problems)} problems × {len(arms)} arms × at most US$ {args.budget:.2f} = at most US$ {ceiling:.2f} "
          f"(list prices), at most {args.seconds}s per problem and arm.")
    if not args.spend:
        print("Nothing run. Add --spend to run it (this spends API credits).")
        return
    output = Path(args.output)
    storage.DB_PATH = args.db or str(output.with_suffix(".db"))
    storage.init_db(); storage.init_research()
    clients = get_clients()
    writer = clients.get(args.writer)
    if writer is None or writer.is_mock:
        raise SystemExit(f"{args.writer}: 실제 모델 키가 필요합니다.")
    req = RunRequest(writer=args.writer, critic=args.critic or args.writer, plans=args.plans, chains=args.chains,
                     fill_model=args.fill_model, max_attempts=args.max_attempts, parallel_nodes=3,
                     search_writers=[s for s in args.seats.split(",") if s])
    report = {"problems": str(args.problems), "arms": arms, "budget_usd_per_problem": args.budget,
              "seconds_per_problem": args.seconds, "writer": writer.model_id, "council_config": req.model_dump(),
              "db": storage.DB_PATH, "started_at": time.time(), "status": "running", "rows": []}
    for problem in problems:
        for arm in arms:
            if arm == "raw":
                row = await raw_arm(problem, writer, args.budget, args.seconds)
            else:
                row = await council_arm(problem, req, args.budget, args.seconds)
            row.update(id=problem["id"], tier=problem["tier"], arm=arm)
            report["rows"].append(row)
            if row.get("error") and quota_blocked(args.writer):
                report["status"] = "stopped: " + row["error"]
                write(output, report)
                raise SystemExit(f"API 한도 또는 크레딧 문제로 중단합니다: {row['error']}")
            report["summary"] = summarize(report["rows"])
            write(output, report)
            print(f"{arm:8} {problem['id']:22} {'verified' if row['verified'] else '—':9} "
                  f"US$ {row.get('cost_usd') or 0:.3f}  {row['seconds']:.0f}s", flush=True)
    report["status"] = "completed"
    write(output, report)
    print(markdown(report["summary"]))
    await lean_repl.pool().close()


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--problems", default=str(PROBLEMS))
    parser.add_argument("--tiers", default="easy,medium,hard")
    parser.add_argument("--ids", default="", help="comma-separated problem ids (default: all in the tiers)")
    parser.add_argument("--arms", default="raw,council")
    parser.add_argument("--budget", type=float, default=1.0, help="US$ list-price cap per problem and arm")
    parser.add_argument("--seconds", type=int, default=900, help="time cap per problem and arm")
    parser.add_argument("--writer", default="claude")
    parser.add_argument("--critic", default="")
    parser.add_argument("--seats", default="", help="extra council seats, e.g. gpt,gemini")
    parser.add_argument("--plans", type=int, default=3)
    parser.add_argument("--chains", type=int, default=1)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--fill-model", default="gemini-4-argon")
    parser.add_argument("--output", default="benchmarks/results/council_bench.json")
    parser.add_argument("--db", default="", help="experience/project database; reuse it to measure learning")
    parser.add_argument("--check", action="store_true", help="only check that every statement elaborates (no API)")
    parser.add_argument("--fixtures", action="store_true",
                        help="verifier smoke test: verify each problem's reference proof (e.g. --problems benchmarks/small_theorems.json)")
    parser.add_argument("--spend", action="store_true", help="actually run the model arms (spends API credits)")
    parser.add_argument("--report", default="", help="print the summary of an existing report and exit")
    return parser


if __name__ == "__main__":
    arguments = build_parser().parse_args()
    if arguments.report:
        print(markdown(summarize(json.loads(Path(arguments.report).read_text())["rows"])))
    else:
        Path(arguments.output).parent.mkdir(parents=True, exist_ok=True)
        asyncio.run(main(arguments))
