"""How well does an open Lean prover model do on our problems, on this Mac?

Runs against an OpenAI-compatible local server (mlx_lm server), samples k proofs
per problem, and counts two things separately:

  lean      the sandboxed Lean (persistent REPL worker) accepts the proof in the
            header the model was trained with: no error, no sorry, standard axioms
  council   lean_runner.verify accepts it: Council's fragment policy (no comments,
            allowed tactics, `<;>` only between them) plus the one-shot verifier

No API credits: only the local model and Lean.

  .venv-mlx/bin/python -m mlx_lm server --model <path> --port 8081 &
  backend/.venv/bin/python backend/training/prover_eval.py --url http://127.0.0.1:8081/v1 \\
      --problems backend/benchmarks/council_v1.json --k 4 --output training-runs/prover-eval/deepseek-v2-7b.json
"""
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lean_repl  # noqa: E402
import lean_runner  # noqa: E402

import local_prover  # noqa: E402
from council_bench import TIERS, load  # noqa: E402
from local_prover import HEADER, extract_proof  # noqa: E402


async def lean_check(statement, proof):
    """Sandboxed Lean in the model's own header (the worker already has Mathlib, which
    includes Aesop): (accepted, first lines of the log), judged by lean_runner's rules."""
    header = HEADER.replace("import Aesop\n", "")
    source = f"{header}\ntheorem council_goal : {statement} := {lean_runner.by_block(proof)}\n\n#print axioms council_goal"
    try:
        result = lean_runner.parse_result(*lean_repl.to_text(await lean_repl.respond(source, 120), line_offset=1))
    except TimeoutError:
        return False, "timeout"
    return result["status"] == "verified", "" if result["status"] == "verified" else result["log"][:300]


async def sample(client, statement, args):
    started = time.monotonic()
    text, tokens = await local_prover.complete(client, statement, max_tokens=args.max_tokens,
                                               temperature=args.temperature, cot=args.cot)
    return text, tokens or len(text) // 3, time.monotonic() - started


async def main(args):
    os.environ["COUNCIL_PROVER_URL"], os.environ["COUNCIL_PROVER_MODEL"] = args.url, args.model
    problems = load(args.problems, tuple(args.tiers.split(",")) if args.tiers else TIERS,
                    set(args.ids.split(",")) if args.ids else None)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {"url": args.url, "model": args.model, "k": args.k, "cot": args.cot, "temperature": args.temperature,
              "max_tokens": args.max_tokens, "rows": []}
    async with httpx.AsyncClient() as client:
        for problem in problems:
            row = {"id": problem["id"], "tier": problem.get("tier"), "samples": []}
            for _ in range(args.k):
                try:
                    text, tokens, seconds = await sample(client, problem["statement"], args)
                except Exception as exc:
                    row["samples"].append({"error": str(exc)[:200]})
                    continue
                proof = extract_proof(text)
                item = {"tokens": tokens, "seconds": round(seconds, 1), "tok_per_s": round(tokens / seconds, 1)}
                if proof is None:
                    item.update(lean=False, council=False, error="no proof block")
                else:
                    item["proof"] = proof
                    item["lean"], item["error"] = await lean_check(problem["statement"], proof)
                    if item["lean"]:
                        result = await lean_runner.verify(problem["statement"], lean_runner.by_block(proof))
                        item["council"] = result["status"] == "verified"
                        if not item["council"]:
                            item["council_error"] = result.get("log", "")[:300]
                    else:
                        item["council"] = False
                row["samples"].append(item)
                if item.get("council"):
                    break  # solved under Council's rules: no need for more samples
            row["lean"] = any(s.get("lean") for s in row["samples"])
            row["council"] = any(s.get("council") for s in row["samples"])
            report["rows"].append(row)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=1))
            speeds = [s["tok_per_s"] for s in row["samples"] if "tok_per_s" in s]
            print(f"{problem['id']:22} lean {'✓' if row['lean'] else '·'}  council {'✓' if row['council'] else '·'}  "
                  f"samples {len(row['samples'])}  {sum(speeds) / max(1, len(speeds)):.1f} tok/s", flush=True)
    rows = report["rows"]
    print(f"\nlean {sum(r['lean'] for r in rows)}/{len(rows)} · council {sum(r['council'] for r in rows)}/{len(rows)}")
    await lean_repl.pool().close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8081/v1")
    parser.add_argument("--model", default="default_model")
    parser.add_argument("--problems", default=str(Path(__file__).resolve().parents[1] / "benchmarks" / "council_v1.json"))
    parser.add_argument("--tiers", default="")
    parser.add_argument("--ids", default="")
    parser.add_argument("--k", type=int, default=4)
    parser.add_argument("--cot", action="store_true")
    parser.add_argument("--temperature", type=float, default=0.6)
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--output", default="training-runs/prover-eval/result.json")
    asyncio.run(main(parser.parse_args()))
