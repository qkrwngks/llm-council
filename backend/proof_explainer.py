"""Verified proofs, read back to a person.

Lean decides whether a proof is correct; a researcher still has to see *why* it is
true, and to check that the theorem Lean accepted is the one they meant. Once a node
is verified, this module writes a natural-language reading of its proof (and of every
lemma that proof uses), for a human checker.

The reading is model output and is never verified. Nothing here changes a node's
status, its proof or the project's verdict. Three guards make it checkable:

  1. Lean's own words: a persistent worker re-elaborates the verified file and reports
     the goal before every tactic (lean_repl.tactic_trace). These goals come from
     Lean, not from a model, and are shown next to each step.
  2. Quotes, checked mechanically: every step quotes the exact Lean it explains. A
     quote not found in the verified proof is marked, and proof lines no step quotes
     are listed (like survey.py checks quotes against the paper).
  3. An audit by another seat: does each step say what its Lean does, no more and no
     less, and does the Korean statement say exactly what the Lean statement says?
"""
import asyncio
import hashlib
import json
import os
import re
import time

import lean_repl
import lean_runner
import proof_orchestrator as po  # imports this module back; used only at call time
from llm_json import decode_json
from proof_types import ExplainRequest, ExplanationAudit, ProofExplanation

# An automatic explanation after a run gets its own time, beyond the run's budget.
EXPLAIN_SECONDS = int(os.getenv("COUNCIL_EXPLAIN_SECONDS", "900"))
TRACE_SECONDS = 120
CONCURRENCY = 4          # nodes explained at once
MAX_TRACE = 300          # tactic goals kept per proof
NOTICE = ("이 설명은 모델이 쓴 번역이며 검증 대상이 아닙니다. 정확성은 Lean이 판정했습니다. "
          "각 단계의 Lean 원문과 Lean이 보고한 중간 목표를 대조하며 읽으세요.")

EXPLAIN_SYSTEM = '''You explain a Lean 4 (Mathlib) proof that Lean has ALREADY ACCEPTED, for a mathematician
who will check it by hand without reading Lean fluently. Return ONLY JSON:
{"statement_ko": "...", "idea": "...", "steps": [{"lean": "...", "text": "...", "uses": ["..."]}],
 "roadmap": "...", "reader_checks": ["..."]}
- statement_ko: the Lean statement in precise Korean mathematical language: every quantifier, variable type
  (ℕ, ℤ, ℚ, ℝ, ℂ; note that ℕ subtraction truncates and ℕ/ℤ division rounds), and hypothesis, exactly as
  written. Translate the Lean, not the problem's intent.
- idea: the key idea of the proof in 2-5 Korean sentences, as a mathematician would say it.
- steps: walk through verified_proof in order. "lean" is an EXACT contiguous excerpt of verified_proof
  (copied character for character; it may span several lines). Together the steps must quote every line
  except the leading `by`. "text" says in Korean what the step establishes and why it is valid: for a
  Mathlib lemma, state what it says; for a dependency, name its id; for automation (simp, nlinarith,
  linarith, positivity, omega, norm_num, ring, field_simp, aesop, decide, gcongr), give the mathematical
  reason a person can check (e.g. which squares or products nlinarith combines). If you cannot reconstruct
  the reason, say so plainly; never invent one. "uses": the lemma names the step relies on.
- lean_goals, when given, are the goals Lean itself reported before the tactic on that line of
  verified_proof (line 1 is `by`). Use them to say what remains to be shown at each step.
- roadmap: when dependencies are given and this is the goal, how they combine into the theorem; else "".
- reader_checks: what a human should check by hand, in Korean: above all any way the Lean statement
  differs from the original problem (a weaker claim, an extra hypothesis, a different domain or type),
  conditions that come from cited or certified hypotheses, and steps whose reason you could not give.
Write mathematics in LaTeX between $...$. Explain only what the proof does: add no claims it does not
contain. Do not re-judge correctness; Lean has checked the formal proof.'''

AUDIT_SYSTEM = '''You audit a natural-language explanation of a Lean 4 proof that Lean has already accepted.
A human will rely on it to understand and check the proof. Return ONLY JSON
{"faithful": true|false, "statement_faithful": true|false,
 "issues": [{"step": <step index, or -1 for the statement or the whole>, "problem": "Korean, concrete"}]}.
statement_faithful: statement_ko says exactly what lean_statement says: quantifiers, types, hypotheses and
conclusion, nothing added, dropped, strengthened or weakened.
faithful: every step describes what its quoted Lean actually does, with a correct mathematical reason (a
misstated Mathlib lemma, a wrong reason for automation or an unstated case split is an issue); no step
claims more than the proof establishes; the idea and roadmap match the proof; nothing essential is skipped.
Use lean_goals (reported by Lean) as ground truth. Be skeptical and specific; do not judge style.'''


def parse_explanation(output):
    return ProofExplanation.model_validate(decode_json(output))


def parse_audit(output):
    return ExplanationAudit.model_validate(decode_json(output))


def proof_sha(node):
    return hashlib.sha256(f"{node['statement']}\n{node.get('proof') or ''}".encode()).hexdigest()


def verified_attempt(node):
    """The attempt whose proof Lean accepted (the one kept as the node's proof)."""
    verified = [a for a in node.get("attempts") or [] if a.get("status") == "verified"]
    return next((a for a in verified if a.get("proof") == node.get("proof")), verified[0] if verified else None)


def verified_source(p, node):
    """The Lean file that passed, or the same file rebuilt; None when neither is possible."""
    attempt = verified_attempt(node)
    if attempt and attempt.get("source"):
        return attempt["source"]
    try:
        return lean_runner.source_for(node["statement"], node["proof"], po.dependencies(p, node))
    except (ValueError, KeyError):
        return None


_THEOREM = re.compile(r"^theorem (lemma_[a-z0-9_]+)\b", re.M)
_HEADER = re.compile(r"^theorem [^\n]*", re.M)
_BINDER = re.compile(r"\((lemma_[a-z0-9_]+) :")


def source_ids(source):
    """Lemma ids the file proves (in order) and hypotheses its theorems take as binders."""
    proved = _THEOREM.findall(source)
    hypotheses = [i for line in _HEADER.findall(source) for i in _BINDER.findall(line)]
    return proved, list(dict.fromkeys(i for i in hypotheses if i not in proved))


def proof_nodes(p, target):
    """(proved nodes to explain: the target's verified lemmas in order, then the target;
    the cited or certified hypotheses it rests on), read off the file Lean checked."""
    by_id = {n["id"]: n for n in p["nodes"]}
    source = verified_source(p, target) or ""
    proved, hypotheses = source_ids(source)
    lemmas = [by_id[i] for i in proved if i in by_id and by_id[i].get("status") == "verified"]
    return lemmas + [target], [by_id[i] for i in hypotheses if i in by_id]


def dependency_view(p, source):
    by_id = {n["id"]: n for n in p["nodes"]}
    proved, hypotheses = source_ids(source or "")
    out = []
    for i in hypotheses + proved:
        if i not in by_id:
            continue
        n = by_id[i]
        entry = {"id": i, "statement": n["statement"],
                 "kind": n.get("kind") if po.hypothesis(n) else "proved_in_lean"}
        if n.get("kind") == "cited" and n.get("citation"):
            entry["citation"] = n["citation"]
        if n.get("kind") == "certified" and n.get("claim"):
            entry["certified_claim"] = n["claim"]
        if (n.get("explanation") or {}).get("statement_ko"):
            entry["meaning"] = n["explanation"]["statement_ko"]
        out.append(entry)
    return out


def trace_of(source, response):
    """Lean's goal before each tactic of the checked theorem, by line of its proof
    (line 1 is `by`): one entry per line, the outermost tactic starting there."""
    lines = lean_repl.body_of(source).splitlines()
    header = next((i for i, l in enumerate(lines) if l.startswith("theorem council_goal")), None)
    if header is None:
        return []
    entries = {}
    for t in response.get("tactics") or []:
        pos = t.get("pos") or {}
        line = pos.get("line", 0) - (header + 1)   # REPL lines are 1-based; header is 0-based
        if line < 1 or not t.get("goals"):
            continue
        entry = {"line": line, "column": pos.get("column", 0), "tactic": str(t.get("tactic", ""))[:300],
                 "goals": str(t["goals"])[:2000]}
        if line not in entries or entry["column"] < entries[line]["column"]:
            entries[line] = entry
    return [entries[k] for k in sorted(entries)][:MAX_TRACE]


async def lean_goals(source):
    """(trace, note): Lean's reported goals for the verified file, or why there are none."""
    if not source:
        return None, "검증된 Lean 파일을 찾지 못해 중간 목표를 받지 못했습니다."
    if not lean_repl.enabled():
        return None, "상주 Lean 작업자가 꺼져 있어 중간 목표를 받지 못했습니다."
    try:
        response = await lean_repl.tactic_trace(source, TRACE_SECONDS)
    except (lean_repl.Unavailable, TimeoutError, ValueError) as exc:
        return None, f"Lean 작업자에서 중간 목표를 받지 못했습니다: {str(exc)[:200]}"
    if any(m.get("severity") == "error" for m in response.get("messages") or []):
        return None, "Lean 작업자가 이 파일에서 오류를 보고해 중간 목표를 쓰지 않습니다."
    trace = trace_of(source, response)
    return (trace, "") if trace else (None, "Lean 작업자가 tactic별 목표를 보고하지 않았습니다.")


# Tokens that carry no step of their own: the block opener and the focusing dot.
_FILLER = {"by", "·"}


def anchor(proof, steps):
    """Check each step's quote against the verified proof, whitespace-insensitively.
    Returns (steps with "anchored" and "lines" [first, last], 1-based; proof lines,
    other than the leading `by`, that no found quote covers)."""
    tokens, line_of, starts, at = [], [], [], 0
    for number, line in enumerate(proof.splitlines(), start=1):
        for token in line.split():
            tokens.append(token)
            line_of.append(number)
            starts.append(at)
            at += len(token) + 1
    flat = " ".join(tokens)
    covered = [t in _FILLER for t in tokens]
    out, cursor = [], 0
    for step in steps:
        needle = " ".join(step["lean"].split())
        found = flat.find(needle, cursor) if needle else -1
        if found < 0 and needle:
            found = flat.find(needle)   # steps may revisit an earlier line
        if found < 0:
            out.append(step | {"anchored": False, "lines": None})
            continue
        end = found + len(needle)
        span = [j for j, s in enumerate(starts) if s < end and s + len(tokens[j]) > found]
        for j in span:
            covered[j] = True
        out.append(step | {"anchored": True, "lines": [line_of[span[0]], line_of[span[-1]]]})
        cursor = end
    texts = proof.splitlines()
    missing = sorted({line_of[j] for j, c in enumerate(covered) if not c})
    return out, [{"line": n, "text": texts[n - 1].strip()} for n in missing]


def gaps(steps, uncovered):
    return sum(not s["anchored"] for s in steps) + len(uncovered)


def status_of(explanation):
    audit = explanation.get("audit")
    if not audit:
        return "unaudited"
    clean = (audit["faithful"] and audit["statement_faithful"]
             and all(s["anchored"] for s in explanation["steps"]) and not explanation["uncovered_lines"])
    return "checked" if clean else "issues"


async def explain_node(p, run, node, writer, auditor, *, force=False):
    """A checked reading of one verified node, stored as node["explanation"]. A current
    one (same statement and proof) is reused unless force."""
    key = proof_sha(node)
    current = node.get("explanation")
    if current and current.get("proof_sha256") == key and not force:
        return current
    source = verified_source(p, node)
    trace, trace_note = await lean_goals(source)
    deps = dependency_view(p, source)
    payload = {"is_goal": node["id"] == "goal", "problem": p["problem"], "assumptions": p["assumptions"],
               "node": {"id": node["id"], "title": node["title"]}, "lean_statement": node["statement"],
               "verified_proof": node["proof"], "dependencies": deps,
               "lean_goals": trace or trace_note}
    role = f"자연어 증명 · {node['title']}"
    parsed = await po.structured_call(p, run, writer, role, EXPLAIN_SYSTEM,
                                      json.dumps(payload, ensure_ascii=False), parse_explanation)
    steps, uncovered = anchor(node["proof"], [s.model_dump() for s in parsed.steps])
    if gaps(steps, uncovered):
        # Quotes are cheap to fix: send the mismatches back once, keep the better answer.
        feedback = {"quotes_not_found": [i for i, s in enumerate(steps) if not s["anchored"]],
                    "lines_not_quoted": uncovered[:40],
                    "instruction": "Copy each lean excerpt exactly from verified_proof and quote every line."}
        try:
            again = await po.structured_call(
                p, run, writer, f"{role} (인용 보정)", EXPLAIN_SYSTEM,
                json.dumps(payload | {"previous_answer": parsed.model_dump(), "quote_check": feedback},
                           ensure_ascii=False), parse_explanation)
            steps2, uncovered2 = anchor(node["proof"], [s.model_dump() for s in again.steps])
            if gaps(steps2, uncovered2) <= gaps(steps, uncovered):
                parsed, steps, uncovered = again, steps2, uncovered2
        except ValueError as exc:
            po.event(p, "explain", f"{node['title']} · 인용 보정 실패, 첫 설명을 씁니다: {str(exc)[:200]}")
    explanation = parsed.model_dump() | {
        "steps": steps, "uncovered_lines": uncovered, "proof_sha256": key, "by": writer.model_id,
        "created_at": time.time(), "lean_goals": trace or [], "lean_goals_note": trace_note,
        "source_sha256": (verified_attempt(node) or {}).get("source_sha256"), "notice": NOTICE}
    try:
        audit = await po.structured_call(
            p, run, auditor, f"자연어 증명 대조 · {node['title']}", AUDIT_SYSTEM,
            json.dumps({k: payload[k] for k in ("lean_statement", "verified_proof", "dependencies", "lean_goals")}
                       | {"explanation": {k: explanation[k] for k in ("statement_ko", "idea", "roadmap")}
                          | {"steps": [{"index": i, **{k: s[k] for k in ("lean", "text", "uses")}}
                                       for i, s in enumerate(steps)]}}, ensure_ascii=False),
            parse_audit)
        explanation["audit"] = audit.model_dump() | {"by": auditor.model_id}
    except Exception as exc:
        # the reading is still useful unaudited, and is labeled so
        explanation["audit"] = None
        explanation["audit_error"] = str(exc)[:300]
    explanation["status"] = status_of(explanation)
    node["explanation"] = explanation
    issues = len((explanation["audit"] or {}).get("issues") or [])
    po.event(p, "explain", f"{node['title']} · 자연어 설명 {len(steps)}단계 · "
                           f"인용 미확인 {sum(not s['anchored'] for s in steps)} · 설명 없는 줄 {len(uncovered)} · "
                           + (f"대조 지적 {issues}건" if explanation["audit"] else "대조 검토 실패"))
    po.checkpoint(p)
    return explanation


def seats(req):
    """(writer, auditor): the auditor is another family whenever one is live."""
    clients = po.get_clients()   # the orchestrator's seats (and its test doubles)
    writer, critic = clients.get(req.writer), clients.get(req.critic)
    if not writer or not critic or writer.is_mock:
        raise ValueError("자연어 설명에는 실제 모델 API 키가 필요합니다.")
    live = [c for c in dict.fromkeys(clients.values()) if not c.is_mock and c is not writer]
    auditor = critic if critic is not writer and not critic.is_mock else (live[0] if live else writer)
    return writer, po.live_seat(auditor, live or [auditor])


def report_current(p):
    goal, report = po.goal_of(p), p.get("proof_report")
    if not goal or not report or report.get("goal_proof_sha256") != proof_sha(goal):
        return False
    by_id = {n["id"]: n for n in p["nodes"]}
    return all((by_id.get(i, {}).get("explanation") or {}).get("proof_sha256") == proof_sha(by_id[i])
               for i in report["order"] if i in by_id)


def build_report(p, goal, nodes, hypotheses):
    attempt = verified_attempt(goal) or {}
    statuses = [(n.get("explanation") or {}).get("status") for n in nodes]
    return {"created_at": time.time(), "goal_proof_sha256": proof_sha(goal), "order": [n["id"] for n in nodes],
            "hypotheses": [h["id"] for h in hypotheses], "conditional_on": goal.get("conditional_on") or [],
            "axioms": attempt.get("axioms"), "source_sha256": attempt.get("source_sha256"),
            "toolchain": attempt.get("toolchain"), "mathlib": attempt.get("mathlib"),
            "status": ("incomplete" if None in statuses else
                       "checked" if all(s == "checked" for s in statuses) else "issues"),
            "notice": NOTICE}


async def explain(p, run, req: ExplainRequest):
    """Explain the target (the goal by default) and every verified lemma its proof uses.
    Lemmas already explained for the same proof are reused. The goal gets a report."""
    writer, auditor = seats(req)
    target = next((n for n in p["nodes"] if n["id"] == (req.target or "goal")), None)
    if not target or target.get("status") != "verified" or not target.get("proof"):
        raise ValueError("Lean 검증을 통과한 명제만 자연어로 설명합니다.")
    nodes, hypotheses = proof_nodes(p, target)
    po.event(p, "explain", f"{target['title']} · 검증된 증명을 자연어로 옮깁니다 · 명제 {len(nodes)}개 · "
                           f"작성 {writer.name}, 대조 {auditor.name}")
    po.checkpoint(p)
    slots = asyncio.Semaphore(CONCURRENCY)

    async def one(node):
        async with slots:
            return await explain_node(p, run, node, writer, auditor, force=req.force and node is target)
    outcomes = po.gathered(await asyncio.gather(*(one(n) for n in nodes), return_exceptions=True))
    failures = [(n, o) for n, o in zip(nodes, outcomes) if isinstance(o, BaseException)]
    for node, failure in failures:
        po.event(p, "explain", f"{node['title']} · 자연어 설명을 쓰지 못했습니다: {str(failure)[:200]}")
    if target["id"] == "goal":
        p["proof_report"] = build_report(p, target, nodes, hypotheses)
    po.checkpoint(p)
    if failures and len(failures) == len(nodes):
        raise failures[0][1]


async def after_run(p, run, req):
    """At the end of a run that left the goal verified: explain the proof for the
    researcher. Bounded by its own time; a failure (no key, cost cap, timeout) is an
    event, never a change to the run's result."""
    goal = po.goal_of(p)
    if not getattr(req, "explain_proof", True) or not goal or goal["status"] != "verified" or report_current(p):
        return
    if not any(not c.is_mock for c in po.get_clients().values()):
        return
    try:
        async with asyncio.timeout(EXPLAIN_SECONDS):
            await explain(p, run, ExplainRequest(writer=req.writer, critic=req.critic))
    except (Exception, po.BudgetExhausted) as exc:
        po.event(p, "explain", f"자연어 설명을 마치지 못했습니다: {str(exc)[:200] or type(exc).__name__} · "
                               "'자연어 증명' 탭에서 다시 만들 수 있습니다. 검증 결과는 그대로입니다.")
        po.checkpoint(p)


def _md_node(n, heading):
    e = n.get("explanation")
    out = [f"{heading} {n['title']} (`{n['id']}`)", "", "**Lean 명제**", "", "```lean", n["statement"], "```", ""]
    if not e:
        return out + ["_자연어 설명이 아직 없습니다._", ""]
    status = {"checked": "인용 대조·교차 검토 통과", "issues": "검토 지적 있음", "unaudited": "교차 검토 없음"}
    out += [f"**뜻** — {e['statement_ko']}", "", f"**핵심 아이디어** — {e['idea']}", "",
            f"_설명 상태: {status.get(e['status'], e['status'])} · 작성 {e['by']}"
            + (f" · 대조 {e['audit']['by']}" if e.get("audit") else "") + "_", ""]
    if e.get("roadmap"):
        out += ["**증명의 큰 그림**", "", e["roadmap"], ""]
    goals = {g["line"]: g["goals"] for g in e.get("lean_goals") or []}
    out += ["**단계별 설명**", ""]
    for i, s in enumerate(e["steps"], start=1):
        where = f"{s['lines'][0]}–{s['lines'][1]}행" if s.get("lines") else "원문에서 찾지 못한 인용"
        out += [f"{i}. {s['text']}", "", f"   - Lean ({where}){'' if s['anchored'] else ' ⚠ 원문 불일치'}:", "",
                "     ```lean", *["     " + l for l in s["lean"].splitlines()], "     ```", ""]
        if s.get("lines") and s["lines"][0] in goals:
            out += ["   - 이 단계 전에 Lean이 보고한 목표:", "", "     ```", *["     " + l for l in goals[s["lines"][0]].splitlines()],
                    "     ```", ""]
    if e["uncovered_lines"]:
        out += ["**설명이 다루지 않은 Lean 줄**", ""] + [f"- {u['line']}행: `{u['text']}`" for u in e["uncovered_lines"]] + [""]
    if e.get("reader_checks"):
        out += ["**사람이 직접 확인할 점**", ""] + [f"- {c}" for c in e["reader_checks"]] + [""]
    audit = e.get("audit")
    if audit:
        verdict = ("명제 번역 충실" if audit["statement_faithful"] else "명제 번역 문제") + " · " + \
                  ("단계 설명 충실" if audit["faithful"] else "단계 설명 문제")
        out += [f"**교차 검토 ({audit['by']})** — {verdict}", ""]
        out += ["- " + ("전체" if x["step"] < 0 else f"{x['step'] + 1}단계") + f": {x['problem']}"
                for x in audit["issues"]] + [""]
    out += ["<details><summary>Lean 증명 전체</summary>", "", "```lean", n["proof"], "```", "", "</details>", ""]
    return out


def markdown(p):
    """The researcher's reading copy: verdict and conditions first, then the theorem,
    then the lemmas bottom-up, then the final assembly."""
    by_id = {n["id"]: n for n in p["nodes"]}
    report = p.get("proof_report")
    out = [f"# {p['title']} — 사람이 읽는 증명", "", f"> {NOTICE}", "", "## 문제", "", p["problem"], ""]
    if p.get("assumptions"):
        out += ["**정의와 가정** — " + p["assumptions"], ""]
    if report:
        goal = by_id.get("goal")
        out += ["## 검증 정보", "",
                f"- 판정: {'조건부 검증' if report['conditional_on'] else '형식 검증'} (Lean {report.get('toolchain') or ''}"
                f" · Mathlib {report.get('mathlib') or ''})",
                f"- 사용 공리: {', '.join(report.get('axioms') or []) or '없음'}",
                f"- 검증 파일 SHA-256: `{report.get('source_sha256')}`", ""]
        if report["hypotheses"]:
            out += ["## 가설로 둔 결과 (여기서 증명하지 않음)", ""]
            for i in report["hypotheses"]:
                h = by_id.get(i)
                if h:
                    origin = "인용된 문헌 결과" if h.get("kind") == "cited" else "계산 인증"
                    out += [f"- `{i}` ({origin}): `{h['statement']}`"]
            out += [""]
        lemmas = [by_id[i] for i in report["order"] if i in by_id and i != "goal"]
        if goal:
            out += ["## 목표 정리", ""] + _md_node(goal, "###")[1:]
        if lemmas:
            out += ["## 보조정리 (증명 순서)", ""]
            for n in lemmas:
                out += _md_node(n, "###")
        return "\n".join(out)
    explained = [n for n in p["nodes"] if n.get("explanation")]
    out += ["## 설명된 명제", ""] if explained else ["_아직 자연어로 설명한 명제가 없습니다._"]
    for n in explained:
        out += _md_node(n, "###")
    return "\n".join(out)
