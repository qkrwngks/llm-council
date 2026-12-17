"""Math council: independent solutions -> anonymous cross-verification ->
repair of refuted solutions -> chairman selects (never splices) a solution.

Mathematics can be checked, so the panel's job is to find a solution that
survives skeptical review, not to average opinions. Verification here is
model judgment; only the Lean research mode gives a machine-checked proof.
"""
import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable

from llm_json import decode_json
from models import MODEL_NAMES, env_int, get_clients

SOLVER_SYSTEM = r"""You are an expert research mathematician solving a hard problem.
Solve it completely and rigorously. Think as long as you need.

You may run Python (sympy, numpy, etc.) to explore small cases, test conjectures,
search for counterexamples and check computations. Treat computation as evidence,
not proof, unless it exhaustively covers a finite case split that you state.
Use known theorems freely, but state each precisely and check that its hypotheses
hold in your setting. Keep what is proved separate from what is only conjectured
or checked numerically.

Write the solution in the user's language with LaTeX ($...$ inline, $$...$$ display):
## 핵심 아이디어 — the main idea in a few sentences
## 풀이 — numbered steps; justify every non-obvious step, state every case
## 검산 — how you checked the result (small cases, substitution, limits)

End with exactly one final line:
- a definite answer: `최종 답: \boxed{<answer>}`
- a proof problem you proved: `최종 답: \boxed{\text{증명 완료}}`
- if you could not finish: `최종 답: \boxed{\text{미해결}}`, after stating precisely which step is unproven.
Never present a gap as finished. An honest partial solution beats a confident wrong one."""

STRATEGY_HINTS = [
    "First look for a reduction to known results; state their exact hypotheses and verify them.",
    "First compute special and small cases with code, find the pattern (or a counterexample), "
    "then prove the general statement.",
    "First try to disprove the statement: search systematically for counterexamples. If none "
    "exist, the failed attempts show what a proof must use.",
    "First look for an invariant, extremal principle, or a reformulation (symmetry, generating "
    "functions, a complex-analytic or geometric viewpoint).",
]

VERIFY_SYSTEM = r"""You are a strict referee for a research mathematics journal.
You will see one anonymized solution. Check every step and find the FIRST step
that is false, unjustified, or silently assumes what must be proved. In particular:
- every cited theorem: do its hypotheses actually hold here?
- every case covered, including degenerate and boundary cases?
- quantifier order and uniformity of constants correct?
- computational claims: re-run them with Python where feasible; a finite
  computation must not stand in for infinitely many cases.

Grading:
- "correct": complete and rigorous; any slips are purely cosmetic
- "minor_gap": the argument is right but a step needs a short, routine fix
- "incomplete": a substantial step is missing or only asserted
- "wrong": contains a false claim, or the final answer is wrong
A correct final answer reached by flawed reasoning is "wrong" or "incomplete".

Return ONLY a JSON object, no prose before or after:
{"verdict": "correct|minor_gap|incomplete|wrong",
 "first_error": "the first faulty step and why, or empty",
 "comment": "short justification, including your own answer if you determined one"}
Write the text fields in the user's language."""

REPAIR_SYSTEM = SOLVER_SYSTEM + r"""

You previously submitted a solution and referees found problems in it.
Read their reports carefully. If they are right, fix the argument or switch
approach entirely; if a referee is mistaken, explain precisely why. Then write
the complete corrected solution from scratch in the same format."""

CHAIR_REVISE_NOTE = r"""

An independent referee checked your write-up and reported a problem (below).
If the referee is right, fix the argument; if the referee is mistaken, keep it
and add one sentence explaining why. Then output the complete final write-up
again in the same format."""

CHAIRMAN_SYSTEM = r"""You are the chair of a panel of mathematicians. Several anonymized
solutions were written independently and then cross-refereed.

Your job is to SELECT, not to blend. Pick the solution that best survived
review as the base. You may repair minor gaps the referees identified, but
never splice incompatible arguments from different solutions. If no solution
survived, say so plainly, present the most promising partial progress, and
mark exactly which steps remain unproven. Check the referees' claims yourself
where they disagree; referees can be wrong too.

Write for the user in their language with LaTeX ($...$, $$...$$):
**검증 요약** — one or two sentences: which solution you used, how the referees
judged it, whether the panel's final answers agreed.
Then the complete final solution (not a summary of the panel).
End with exactly one line `최종 답: \boxed{...}` (use \text{미해결} if unsolved).
Do not mention model names."""

VERDICT_SCORE = {"correct": 2, "minor_gap": 1, "incomplete": 0, "wrong": 0}

ProgressFn = Callable[[dict], Awaitable[None]]


async def _noop(_event: dict) -> None:
    return None


async def _try_complete(client, system: str, user: str, *, tools: bool = False):
    """(text, error). One panelist failing (bad key, no credits, retired model)
    shouldn't sink the whole council; the failure is kept as data, not text."""
    try:
        return await client.complete(system, user, tools=tools), None
    except Exception as e:
        return None, f"{client.name}: {type(e).__name__}: {e}"


# Only the most recent turns are sent as context.
MAX_HISTORY_TURNS = 3


def _with_history(question: str, history: list[dict] | None) -> str:
    if not history:
        return question
    past = "\n\n".join(
        f"User: {t['question']}\nAssistant: {t['answer']}"
        for t in history[-MAX_HISTORY_TURNS:]
    )
    return (
        f"Previous conversation (for context):\n{past}\n\n"
        f"Current question:\n{question}"
    )


def extract_boxed(text: str) -> str | None:
    r"""Content of the last \boxed{...}, with nested braces handled."""
    start = text.rfind("\\boxed{")
    if start < 0:
        return None
    begin, depth = start + len("\\boxed{"), 1
    for i in range(begin, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[begin:i].strip()
    return None


def normalize_answer(answer: str | None) -> str | None:
    if not answer:
        return None
    a = re.sub(r"\\text\{([^}]*)\}", r"\1", answer)
    a = re.sub(r"\\[,;:! ]|\\left|\\right|\$", "", a)
    a = re.sub(r"\s+", "", a).rstrip(".")
    return a or None


def parse_review(text: str) -> dict | None:
    """The verdict from one referee report, or None if it can't be read."""
    try:
        data = decode_json(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    verdict = str(data.get("verdict", "")).strip().lower()
    return {
        "verdict": verdict if verdict in VERDICT_SCORE else "incomplete",
        "first_error": str(data.get("first_error") or ""),
        "comment": str(data.get("comment") or ""),
    }


def _grade(live: list[dict], reports: list[dict]) -> bool:
    """Attach this round's verdicts to each solution; True if any survived."""
    for s in live:
        s["verdicts"] = [{"by": rep["by"], **rep["review"]} for rep in reports
                         if rep["target"] == s["label"] and rep["review"]]
        v = s["verdicts"]
        s["passed"] = bool(v) and all(x["verdict"] in ("correct", "minor_gap") for x in v)
        s["score"] = round(sum(VERDICT_SCORE[x["verdict"]] for x in v) / len(v), 2) if v else 0
    return any(s["passed"] for s in live)


def _answer_groups(live: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for s in live:
        key = normalize_answer(s["answer"])
        if key is not None:
            groups.setdefault(key, {"answer": s["answer"], "labels": []})["labels"].append(s["label"])
    return sorted(groups.values(), key=lambda g: -len(g["labels"]))


def _blocks(kind: str, items: list[dict], key: str) -> str:
    return "\n\n".join(f"=== {kind} {x['label']} ===\n{x[key]}" for x in items)


async def _review(client, question: str, label: str, text: str):
    """(report text, parsed verdict) from one focused referee call, or None."""
    prompt = f"Problem:\n{question}\n\n=== Solution {label} ===\n{text}"
    report, error = await _try_complete(client, VERIFY_SYSTEM, prompt, tools=True)
    return None if error else (report, parse_review(report))


async def _referee_round(clients, live, question, progress) -> list[dict]:
    """Every solution gets its own call from each *other* model, so a long proof
    gets a referee's full attention. A lone model has to referee itself."""
    if not live:
        return []
    await progress({"stage": "verify", "message": "풀이를 익명으로 교차 검증하는 중…"})
    seats = list(clients)

    async def referee(s: dict, seat: str) -> dict | None:
        result = await _review(clients[seat], question, s["label"], s["solution"])
        if result is None:
            return None
        rid = f"R{seats.index(seat) + 1}"
        return {"label": f"{rid}→{s['label']}", "by": rid, "target": s["label"],
                "critique": result[0], "review": result[1]}

    pairs = [(s, seat) for s in live
             for seat in ([m for m in seats if m != s["model_id"]] or [s["model_id"]])]
    reports = await asyncio.gather(*(referee(s, seat) for s, seat in pairs))
    return [r for r in reports if r]


def _feedback(verdicts: list[dict]) -> str:
    lines = [f"- Referee {v['by']}: {v['verdict']}. First error: {v['first_error'] or '-'}. {v['comment']}"
             for v in verdicts]
    return "\n".join(lines) or "- Referees could not confirm the argument."


async def run_council(
    question: str,
    chairman_id: str = "claude",
    history: list[dict] | None = None,
    progress: ProgressFn | None = None,
) -> dict:
    progress = progress or _noop
    question = _with_history(question, history)
    clients = get_clients()
    model_ids = list(clients.keys())
    repair_rounds = env_int("COUNCIL_REPAIR_ROUNDS", 2)

    # Stage 1: independent solutions with different opening strategies.
    await progress({"stage": "solve", "message": f"패널 {len(model_ids)}개 모델이 독립적으로 풀이하는 중…"})

    async def solve(i: int, mid: str) -> dict:
        hint = STRATEGY_HINTS[i % len(STRATEGY_HINTS)]
        prompt = f"{question}\n\n(Suggested opening: {hint} Switch approach if it stalls.)"
        text, error = await _try_complete(clients[mid], SOLVER_SYSTEM, prompt, tools=True)
        return {"label": chr(65 + i), "model_id": mid, "model_name": MODEL_NAMES[mid],
                "solution": text, "answer": text and extract_boxed(text), "error": error,
                "revisions": 0, "verdicts": [], "passed": False, "score": 0}

    # Several samples per model widen the search and make answer votes meaningful.
    samples = max(1, min(4, env_int("COUNCIL_SAMPLES_PER_MODEL", 1)))
    slots = [mid for _ in range(samples) for mid in model_ids]
    solutions = list(await asyncio.gather(*(solve(i, m) for i, m in enumerate(slots))))
    # A failed repair keeps the previous text, so only stage 1 can fail a solution.
    live = [s for s in solutions if not s["error"]]

    async def repair(s: dict) -> bool:
        prompt = (f"Problem:\n{question}\n\nYour previous solution:\n{s['solution']}\n\n"
                  f"Referee reports:\n{_feedback(s['verdicts'])}")
        text, error = await _try_complete(clients[s["model_id"]], REPAIR_SYSTEM, prompt, tools=True)
        if error:
            return False
        s.update(solution=text, answer=extract_boxed(text), revisions=s["revisions"] + 1)
        return True

    # Stage 2/3: referee; if nothing survives, authors repair and we referee again.
    reports = await _referee_round(clients, live, question, progress)
    verified = _grade(live, reports)
    for round_no in range(1, repair_rounds + 1):
        if verified or not live:
            break
        await progress({"stage": "repair", "message": f"검증을 통과한 풀이가 없어 수정 라운드 {round_no} 진행 중…"})
        if not any(await asyncio.gather(*(repair(s) for s in live))):
            break  # nothing changed, so re-refereeing would only repeat verdicts
        reports = await _referee_round(clients, live, question, progress)
        verified = _grade(live, reports)

    # Stage 4: chairman selects and writes up the best surviving solution.
    if chairman_id not in clients:
        chairman_id = model_ids[0]
    await progress({"stage": "chair", "message": "의장이 검증을 통과한 풀이를 선택해 정리하는 중…"})
    review_lines = []
    for s in sorted(live, key=lambda s: (not s["passed"], -s["score"])):
        verdicts = ", ".join(f"{v['by']}→{v['verdict']}" for v in s["verdicts"]) or "no reviews"
        review_lines.append(f"Solution {s['label']}: answer={s['answer']!r}; passed={s['passed']}; "
                            f"score={s['score']}; verdicts: {verdicts}")
    groups = "; ".join(f"{g['answer']!r}: {', '.join(g['labels'])}" for g in _answer_groups(live)) or "none"
    final_prompt = (
        f"Problem:\n{question}\n\n--- Review scoreboard (best first) ---\n" + "\n".join(review_lines)
        + f"\nFinal-answer groups: {groups}\n\n--- Solutions ---\n{_blocks('Solution', live, 'solution')}\n\n"
        f"--- Referee reports ---\n{_blocks('Referee', reports, 'critique')}\n\nWrite the final answer now."
    )
    # No fallback for the chair: a failure ends the run as an error instead of
    # being saved into the conversation as if it were an answer.
    chair = clients[chairman_id]
    final_answer = await chair.complete(CHAIRMAN_SYSTEM, final_prompt, tools=True)

    # Every rewrite is a new artifact. At most one revision is allowed, and
    # the revised text always gets its own report. A stale candidate verdict
    # cannot certify the chairman's final text.
    checker = next((c for m, c in clients.items() if m != chairman_id), chair)
    independent = checker is not chair
    final_checks = []
    final_check = None
    revised = False
    for revision in range(2):
        await progress({"stage": "final_check", "message": "최종 풀이를 다시 심사하는 중…"})
        answer_hash = hashlib.sha256(final_answer.encode()).hexdigest()
        check = await _review(checker, question, "F", final_answer)
        parsed = check and check[1]
        final_checks.append({
            "answer_sha256": answer_hash, "revision": revision,
            "referee_model": checker.model_id, "independent": independent,
            "review": parsed, "status": "reviewed" if parsed else "unavailable",
        })
        final_check = ({**parsed, "answer_sha256": answer_hash,
                        "independent": independent, **({"revised": True} if revised else {})}
                       if parsed else None)
        if not parsed or parsed["verdict"] == "correct" or revision == 1:
            break
        await progress({"stage": "final_fix", "message": "심사 지적을 반영한 뒤 수정본도 다시 검사합니다…"})
        final_answer = await chair.complete(
            CHAIRMAN_SYSTEM + CHAIR_REVISE_NOTE,
            f"{final_prompt}\n\n--- Your write-up ---\n{final_answer}\n\n--- Referee report ---\n{check[0]}",
            tools=True)
        revised = True
    final_verified = bool(
        final_check and final_check["verdict"] == "correct"
        and not final_check["first_error"].strip()
        and independent and not checker.is_mock and not chair.is_mock
    )

    return {
        "summary": solutions,
        "final": {
            "chairman_name": MODEL_NAMES[chairman_id],
            "answer": final_answer,
            "verified_by_panel": final_verified,
            "candidate_passed_panel": verified,
            "verification_kind": "model_review_not_formal_proof",
            "answer_sha256": hashlib.sha256(final_answer.encode()).hexdigest(),
            "final_checks": final_checks,
            "final_check": final_check,
        },
    }
