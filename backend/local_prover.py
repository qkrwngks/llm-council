"""A local open Lean prover (DeepSeek-Prover, Kimina, Goedel, ...) as a free tier.

The model runs on this machine behind an OpenAI-compatible server (mlx_lm server)
and costs nothing per call, so Council asks it first: for a whole statement
before the paid direct attempt, and for a sketch hole after automation and
before the paid fill model. Everything it writes goes through the same checks as
any other candidate (Council's fragment policy, then Lean); it is never trusted.

  COUNCIL_PROVER_URL       e.g. http://127.0.0.1:8081/v1   (unset: tier off)
  COUNCIL_PROVER_MODEL     default_model
  COUNCIL_PROVER_SAMPLES   proofs asked per statement or hole (default 4)
  COUNCIL_PROVER_TOKENS    max tokens per proof (default 2048)
"""
import asyncio
import os
import re
import weakref

import httpx

from models import env_int
from theorem_retrieval import strip_comments

HEADER = "import Mathlib\nimport Aesop\nset_option maxHeartbeats 400000\nopen BigOperators Real Nat Topology Rat\n"
BLOCK = re.compile(r"```lean4?\s*\n(.*?)```", re.S)
# One GPU: requests take turns (one gate per event loop, dropped with the loop).
_gate: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def url():
    return os.getenv("COUNCIL_PROVER_URL", "").rstrip("/")


def available():
    return bool(url())


def name():
    return os.getenv("COUNCIL_PROVER_NAME", "local prover")


def prompt_for(statement, cot=False):
    code = f"{HEADER}\ntheorem council_goal : {statement} := by\n  sorry"
    text = f"Complete the following Lean 4 code:\n\n```lean4\n{code}\n```"
    if cot:
        text += ("\n\nBefore producing the Lean 4 code to formally prove the given theorem, provide a detailed "
                 "proof plan outlining the main proof steps and strategies.\nThe plan should highlight key ideas, "
                 "intermediate lemmas, and proof structures that will guide the construction of the final formal proof.")
    return text


def extract_proof(output):
    """The tactic lines after `council_goal ... := by` in the last Lean block, dedented,
    without comments or blank lines; None when there is no such block."""
    blocks = BLOCK.findall(output) or [output]
    code = strip_comments(blocks[-1])
    match = re.search(r"theorem\s+council_goal.*?:=\s*by\b", code, re.S)
    if not match:
        return None
    out = []
    for line in code[match.end():].split("\n"):
        if line and not line[0].isspace() and out:
            break   # the next top-level declaration
        if line.strip():
            out.append(line.rstrip())
    if not out:
        return None
    pad = min(len(l) - len(l.lstrip()) for l in out)
    return "\n".join(l[pad:] for l in out)


_HYP = re.compile(r"^([^\s:][^:]*?) : (.+)$")


def parse_goal(goal):
    """A hole's goal (context lines, then ⊢ target) as (closed statement, context
    names): `x y : ℝ`, `h : P` ⊢ `Q` becomes `∀ (x y : ℝ) (h : P), Q` with names
    [x, y, h]. A whole-theorem prover attacks the statement; `revert` of the names
    turns the hole back into it, so the proof fits the hole. None when the context
    is not plain binders (inaccessible names, lets)."""
    lines = [l for l in goal.strip().split("\n") if l.strip() and not l.startswith("case ")]
    if not lines or not lines[-1].startswith("⊢ "):
        return None
    binders, names = [], []
    for line in lines[:-1]:
        match = _HYP.match(line)
        if not match or "✝" in line or ":=" in line:
            return None
        binders.append(f"({match.group(1)} : {match.group(2)})")
        names += match.group(1).split()
    target = lines[-1][2:].strip()
    return (f"∀ {' '.join(binders)}, {target}" if binders else target), names


async def complete(client, statement, *, max_tokens=None, temperature=0.6, cot=False):
    """One completion for statement: (text, completion tokens or None)."""
    gate = _gate.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(1))
    async with gate:
        response = await client.post(f"{url()}/chat/completions", json={
            "model": os.getenv("COUNCIL_PROVER_MODEL", "default_model"),
            "messages": [{"role": "user", "content": prompt_for(statement, cot)}],
            "max_tokens": max_tokens or env_int("COUNCIL_PROVER_TOKENS", 2048), "temperature": temperature},
            timeout=900)
    response.raise_for_status()
    data = response.json()
    return data["choices"][0]["message"]["content"], (data.get("usage") or {}).get("completion_tokens")


async def sample(statement, *, n=None, temperature=0.6):
    """Up to n candidate tactic blocks for statement (distinct, comments removed)."""
    found = []
    async with httpx.AsyncClient() as client:
        for _ in range(n or env_int("COUNCIL_PROVER_SAMPLES", 4)):
            proof = extract_proof((await complete(client, statement, temperature=temperature))[0])
            if proof and proof not in found:
                found.append(proof)
    return found
