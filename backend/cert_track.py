"""Computer-assisted lemmas: rigorous interval arithmetic instead of a Lean proof.

Some statements are finite checks no one would formalize by hand: an inequality
over a bounded parameter region, covered by boxes and decided by interval
arithmetic (Arb). A plan marks such a lemma method "certify" and states the claim
precisely. Then:

  1. two seats of different families each write a certification program from the
     claim alone, without seeing each other's (independent implementations)
  2. both run in the sandbox (no network, read-only, unprivileged; cert/Dockerfile);
     a failure is fed back once
  3. a third seat checks that both programs certify exactly the stated lemma
     (whole region, rigorous enclosures, no floating-point decisions)

Only when both programs report certified and the review finds them faithful does
the lemma count: as kind "certified", a hypothesis of every Lean theorem that rests
on it, like a cited published result. The verdict is therefore always conditional
on the certificate, which is stored with both programs, their outputs and the review.
"""
import asyncio
import json
import os
import uuid

import lean_runner
import proof_orchestrator as po
from llm_json import decode_json
from proof_types import CertProgram, CertReview

IMAGE = os.getenv("COUNCIL_CERT_IMAGE", "council-cert:1")
RUN_SECONDS = int(os.getenv("COUNCIL_CERT_SECONDS", "900"))
TRIES = 2

CERT_SYSTEM = '''You write a self-contained Python 3 program that RIGOROUSLY certifies one mathematical
claim with interval arithmetic. Return ONLY JSON {"code": "<the program>", "explanation": "Korean, brief"}.
The program may import only: flint (python-flint 0.7: arb, acb, arb_poly, acb_poly, fmpq, fmpz), math,
itertools, fractions, json. It reads nothing and writes nothing but stdout. It runs with no network.
Rigour: every decision must follow from interval enclosures (arb/acb or exact rationals); a float may
choose how to subdivide but never decide that the claim holds. Cover the WHOLE region of the claim
(subdivide adaptively; boundaries included); if some box cannot be decided, report certified false.
Finish by printing exactly one JSON line as the last line of output:
{"certified": true|false, "cells": <boxes checked>, "detail": "<where it failed, or the worst margin>"}.
It must finish within the time limit given. Certify the claim exactly as stated: never weaken it,
never shrink the region, never assume more.'''

CERT_REVIEW_SYSTEM = '''You audit two independent programs that claim to certify a lemma by interval arithmetic.
Return ONLY JSON {"faithful": true|false, "issues": ["Korean, concrete"]}.
faithful is true only if EACH program (a) checks exactly the stated claim and Lean statement, on the
whole stated region, with no extra assumption or weakening; (b) decides only through rigorous
enclosures (arb/acb or exact arithmetic), never through floating-point comparisons; (c) cannot
report certified while leaving part of the region unchecked. Be skeptical and specific.'''


def parse_program(output):
    program = CertProgram.model_validate(decode_json(output))
    if "subprocess" in program.code or "socket" in program.code or "__import__" in program.code:
        raise ValueError("허용되지 않는 모듈 사용입니다.")
    return program


def parse_review(output):
    return CertReview.model_validate(decode_json(output))


def verdict_of(output):
    """The program's last JSON line, or None."""
    for line in reversed(output.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and "certified" in value:
            return value
    return None


async def run_program(code, timeout=RUN_SECONDS):
    """(verdict or None, output tail) for code run in the certification sandbox."""
    name = f"council-cert-{uuid.uuid4().hex[:12]}"
    argv = ["docker", "run", "--rm", "-i", "--name", name, "--network=none", "--read-only", "--memory=2g",
            "--cpus=2", "--pids-limit=64", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=65534:65534", "--tmpfs=/tmp:rw,noexec,nosuid,size=64m", IMAGE, "python", "-I", "-"]
    try:
        code_, output = await lean_runner._command(*argv, timeout=timeout, input_text=code)
    except TimeoutError:
        await lean_runner._command("docker", "rm", "-f", name, timeout=30)
        return None, f"시간 제한({timeout}초)을 초과했습니다."
    verdict = verdict_of(output) if code_ == 0 else None
    return verdict, output[-4000:]


def claim_payload(p, node):
    return {"problem": p["problem"], "lemma": node["title"], "lean_statement": node["statement"],
            "claim": node.get("claim", ""), "time_limit_seconds": RUN_SECONDS}


async def write_and_run(p, run, node, seat):
    """One seat's program, rerun once with the failure fed back. Returns a record."""
    payload, record = claim_payload(p, node), {"by": seat.model_id, "tries": []}
    for attempt in range(TRIES):
        prompt = json.dumps(payload | ({"previous_attempt": record["tries"][-1]} if record["tries"] else {}),
                            ensure_ascii=False)
        program = await po.structured_call(p, run, seat, f"계산 인증 프로그램 · {node['title']}", CERT_SYSTEM,
                                           prompt, parse_program)
        verdict, output = await run_program(program.code)
        record["tries"].append({"code": program.code, "explanation": program.explanation,
                                "verdict": verdict, "output": output})
        po.event(p, "certify", f"{node['title']} · {seat.name} 프로그램 {attempt + 1}: "
                               + ("인증" if verdict and verdict.get("certified") is True else "실패"))
        po.checkpoint(p)
        if verdict and verdict.get("certified") is True:
            record["certified"] = True
            return record
    record["certified"] = False
    return record


async def certify_node(p, run, node, seats, critic):
    """Two independent programs and one review; node becomes kind "certified" on success."""
    writers = seats[:2] if len(seats) > 1 else seats * 2
    reviewer = seats[2] if len(seats) > 2 else critic
    records = po.gathered(await asyncio.gather(*(write_and_run(p, run, node, s) for s in writers),
                                               return_exceptions=True))
    failed = [r for r in records if isinstance(r, BaseException) or not r.get("certified")]
    certificate = {"programs": [r if not isinstance(r, BaseException) else {"error": str(r)[:300]} for r in records]}
    node["certificate"] = certificate
    if failed:
        po.event(p, "certify", f"{node['title']} · 독립 구현 둘 중 하나 이상이 인증하지 못했습니다.")
        po.checkpoint(p)
        return False
    review = await po.structured_call(
        p, run, reviewer, f"계산 인증 검토 · {node['title']}", CERT_REVIEW_SYSTEM,
        json.dumps(claim_payload(p, node) | {"programs": [r["tries"][-1]["code"] for r in records]},
                   ensure_ascii=False), parse_review)
    certificate["review"] = review.model_dump() | {"by": reviewer.model_id}
    if not review.faithful:
        po.event(p, "certify", f"{node['title']} · 검토({reviewer.name})가 프로그램이 명제와 다르다고 판단했습니다.")
        po.checkpoint(p)
        return False
    node.update(kind="certified", status="certified")
    po.event(p, "certify", f"{node['title']} · 독립 구현 2개와 교차 검토로 계산 인증되었습니다.")
    po.checkpoint(p)
    return True
