"""Exploration rounds: the special-case ladder and the idea ledger.

A hard problem is rarely proved head-on. One round does what a mathematician
does with a new problem:

  1. ladder    the planner proposes special cases, simplifications and small
               instances, easiest first, each chosen to teach something
  2. prove     the cases go through the ordinary search (sketch engine, Lean);
               a numeric counterexample screen drops false ones first
  3. pattern   the planner reads what was proved, how, and where proofs stuck,
               and writes ideas: techniques, obstacles, conjectures
  4. review    another seat judges each idea (promising / doubtful / trivial / false)
  5. test      conjectures are screened numerically; one with a Lean statement
               becomes a case of the next round, so the ladder climbs

Everything lands in the project's idea ledger (p["ideas"]). Cases never become
dependencies of the goal and never change the project's verification status:
a case is evidence for an idea, and only Lean decides that a case is proved.
"""
import asyncio
import json

import landscape
import lean_runner
import proof_orchestrator as po
import sketch_engine
import survey
from llm_json import decode_json
from proof_types import IdeaReview, IdeaSet, Ladder

NUMERIC = ('{"variables":["x"], "assume":["x > 0"], "claim":"x + 1/x >= 2", "domain":[-10,10]} in Python '
           'syntax (** for powers; abs/min/max/sqrt allowed), restating the statement faithfully')
LEAN = ("Lean 4.19.0 with Mathlib; all variables explicitly quantified; no definitions, commands, comments "
        "or by blocks")
LADDER_SYSTEM = f'''You design an exploration ladder for a hard problem: special cases, simplifications and
small instances whose proofs could reveal the mechanism of a general proof. Return ONLY JSON
{{"cases":[{{"id":"case_short_name","title":"Korean title","statement":"one-line Lean proposition",
"why":"Korean: what proving this would teach about the general problem"}}]}}.
Order from easiest to hardest; the hardest should lie just beyond what is known ("literature", "ideas").
Each case must be true as far as you can tell and strictly easier than the problem. Specialize
one thing at a time (a configuration, a symmetry, a limit, an extra hypothesis, a parameter).
When the problem quantifies over a parameter (degree, multiplicities, dimension), keep it general:
a fixed small instance teaches little about a proof for all values, and instances settled in
"literature" or "assumptions" teach nothing.
{landscape.RULE}
Do not repeat "existing_cases". When "ideas" holds conjectures or techniques from earlier rounds,
add cases that test or extend the promising ones and avoid the disputed ones.
{LEAN}. id must match ^case_[a-z0-9_]{{1,40}}$. For an inequality over real variables add
"numeric": {NUMERIC}. Do not claim anything proved.'''
PATTERN_SYSTEM = f'''You read the results of an exploration of a hard problem: which special cases were
proved (with their informal and Lean proofs), which resisted (and where they got stuck), and which
a numeric screen refuted. Return ONLY JSON {{"ideas":[{{"kind":"conjecture|technique|obstacle",
"text":"Korean, precise","evidence":["case ids it rests on"]}}]}}, 1 to 6 ideas, most useful first.
technique: a proof mechanism that worked in several cases and might generalize; say how.
obstacle: why some cases resisted, as a mathematical reason, not a complaint about Lean.
conjecture: a statement between the proved cases and the problem. Add "statement" (one-line Lean
proposition; {LEAN}) when it can be stated in Lean, so it is tried next round, and "numeric":
{NUMERIC} when it is an inequality over real variables.
Ground every idea in the evidence (cases, and "landscape" when given: an idea that contradicts
the numeric landscape needs a reason). Do not claim the problem solved.'''
IDEA_REVIEW_SYSTEM = '''You review another model's ideas about a hard problem, read off explored special
cases. For each idea (by index) give a verdict: "promising" (could plausibly lead toward a general
proof), "doubtful" (a concrete reason to distrust it), "trivial" (true but teaches nothing new), or
"false" (you see a counterexample or a flaw: state it). Return ONLY JSON
{"verdicts":[{"index":0,"verdict":"...","reason":"Korean, concrete"}]}. Be skeptical and specific.'''


PATTERN_RESERVE = 0.2   # share of a round's cost cap kept for pattern reading and review


def parse_ladder(output):
    ladder = Ladder.model_validate(decode_json(output))
    for case in ladder.cases:
        lean_runner.validate_fragment(case.statement)
    return ladder


def parse_ideas(output):
    ideas = IdeaSet.model_validate(decode_json(output))
    for idea in ideas.ideas:
        if idea.statement:
            lean_runner.validate_fragment(idea.statement)
    return ideas


def parse_review(output):
    return IdeaReview.model_validate(decode_json(output))


def cases(p):
    return po.cases(p)   # resolved at call time: proof_orchestrator imports this module


def free_id(p, wanted):
    taken = {n["id"] for n in p["nodes"]}
    new_id, k = wanted, 2
    while new_id in taken:
        new_id, k = f"{wanted[:40]}_{k}", k + 1
    return new_id


def add_case(p, case_id, title, statement, *, round_no, why="", origin="ladder"):
    node = po.new_node(free_id(p, case_id), title, statement)
    node.update(kind="case", confirmed=True, status="unverified", round=round_no, why=why, origin=origin)
    p["nodes"].append(node)
    return node


def case_status(node):
    if node["status"] == "verified":
        return "proved"
    if node.get("refuted"):
        return "refuted"
    return "unproved" if node.get("searched") else "untried"


def evidence(node):
    """What the pattern reader sees of one case."""
    item = {"id": node["id"], "statement": node["statement"], "round": node.get("round"),
            "why": node.get("why", ""), "result": case_status(node)}
    found = sketch_engine.summary(node.get("sketches") or [])
    if node["status"] == "verified":
        item["lean_proof"] = (node.get("proof") or "")[:2000]
    if found and found["informal"]:
        item["informal"] = found["informal"]
    if found and found["stuck_on"] and node["status"] != "verified":
        item["stuck_on"] = found["stuck_on"]
    if node.get("refuted"):
        item["counterexample"] = node["refuted"]
    return item


def refresh_ideas(p):
    """An idea's status follows from the evidence it is tied to."""
    by_id = {n["id"]: n for n in p["nodes"]}
    for idea in p.get("ideas") or []:
        node = by_id.get(idea.get("node_id"))
        if node is not None and node["status"] == "verified":
            idea["status"] = "proved"
        elif idea.get("numeric_result", {}).get("status") == "counterexample_candidate" or (node and node.get("refuted")):
            idea["status"] = "refuted"
        elif (idea.get("review") or {}).get("verdict") == "false":
            idea["status"] = "disputed"
        else:
            idea["status"] = "open"


def ledger_view(p):
    return [{k: i[k] for k in ("id", "round", "kind", "text", "status") if k in i}
            | ({"review": i["review"]["verdict"]} if i.get("review") else {}) for i in p.get("ideas") or []]


async def _every_seat(p, run, seats, role, system, prompt, parser):
    """The same planning call by every seat at once (they see the same evidence and
    differ in what they make of it): [(seat, result)] of those that succeeded. Fails
    only when every seat failed."""
    outcomes = po.gathered(await asyncio.gather(
        *(po.structured_call(p, run, seat, f"{role} ({seat.name})", system, prompt, parser) for seat in seats),
        return_exceptions=True))
    done = []
    for seat, out in zip(seats, outcomes):
        if isinstance(out, BaseException):
            po.event(p, "critique_skipped", f"{role} · {seat.name} 실패: {str(out)[:200]}")
        else:
            done.append((seat, out))
    if not done:
        raise next(out for out in outcomes if isinstance(out, BaseException))
    return done


def merge_ladders(proposals, known, limit):
    """Rungs from every seat, taken in turns (each ladder is ordered easiest first),
    without repeating a statement already proposed or explored."""
    picked, seen = [], set(known)
    for depth in range(max((len(cases) for _, cases in proposals), default=0)):
        for seat, cases in proposals:
            if depth < len(cases) and cases[depth].statement not in seen and len(picked) < limit:
                seen.add(cases[depth].statement)
                picked.append((seat, cases[depth]))
    return picked


async def run_round(p, run, req):
    clients, writer, critic, context = po.seats_and_context(p, req)
    seats = po.usable_seats(clients, writer, req.search_writers)
    round_no = p.get("explore_round", 0) + 1
    p.setdefault("ideas", [])
    refresh_ideas(p)
    goal = po.goal_of(p)
    prior = survey.plan_context(p)
    land = landscape.context(p)   # the same for every call of the round

    # 1. ladder: every seat proposes at once (a share of the rungs plus one spare, since
    # duplicates are dropped); rungs are merged in turns
    explored = cases(p)
    prompt = (po.brief(p, ("problem", "assumptions"))
              | ({"goal_statement": goal["statement"]} if goal else {})
              | ({"literature": prior} if prior else {}) | land
              | {"ideas": ledger_view(p), "existing_cases": [{k: e[k] for k in ("id", "statement", "result")}
                                                            for e in map(evidence, explored)],
                 "number_of_cases": min(req.cases, -(-req.cases // len(seats)) + 1)})
    ladders = await _every_seat(p, run, seats, f"탐색 {round_no} · 특수한 경우 사다리", LADDER_SYSTEM,
                                json.dumps(prompt, ensure_ascii=False), parse_ladder)
    picked = merge_ladders([(seat, ladder.cases) for seat, ladder in ladders],
                           {n["statement"] for n in explored}, req.cases)
    new = []
    for seat, c in picked:
        node = add_case(p, c.id, c.title, c.statement, round_no=round_no, why=c.why)
        node["by"] = seat.model_id
        new.append((node, c.numeric))
    async def screen_case(node, spec):
        result = await po.screen(p, node["id"], spec.model_dump())
        if result["status"] == "counterexample_candidate":
            node["refuted"] = {"margin": result["margin"], "point": result.get("point")}
    await asyncio.gather(*(screen_case(n, spec) for n, spec in new if spec))
    po.event(p, "ladder", f"탐색 {round_no} · 특수한 경우 {len(new)}개: "
                          + ", ".join(f"{n['title']} ({n['by']})" for n, _ in new))
    po.checkpoint(p)

    # 2. prove (this round's cases and conjectures queued by the last round), leaving
    # PATTERN_RESERVE of the cost cap so a round always ends with what it learned
    if req.max_cost_usd:
        run["phase_cap"] = req.max_cost_usd * (1 - PATTERN_RESERVE)
    try:
        attempted = await po.proof_phase(p, run, req, clients, writer, critic, context, cases=True) or []
    except po.BudgetExhausted:
        attempted = list(run.get("targets") or [])
        po.event(p, "budget", f"탐색 {round_no} · 증명 단계 예산을 다 써서 패턴 읽기로 넘어갑니다.")
    finally:
        run.pop("phase_cap", None)
    for node in cases(p):
        if node["id"] in attempted:
            node["searched"] = True
    by_id = {n["id"]: n for n in p["nodes"]}
    proved = [i for i in attempted if by_id[i]["status"] == "verified"]
    po.checkpoint(p)

    # 3. pattern: every seat reads the same evidence at once
    shown = {"problem": p["problem"], "cases": [evidence(n) for n in cases(p)]}
    found = await _every_seat(
        p, run, seats, f"탐색 {round_no} · 패턴 읽기", PATTERN_SYSTEM,
        json.dumps(shown | {"goal_statement": goal["statement"] if goal else None, "ideas_so_far": ledger_view(p)}
                   | land, ensure_ascii=False),
        parse_ideas)
    ideas = [(seat, idea) for seat, found_set in found for idea in found_set.ideas]

    # 4. each seat's ideas reviewed by the next seat, and 5. numeric screens, all at once
    reviewers = [po.next_seat(seats, seat, critic) for seat, _ in found]
    numeric = [k for k, (_, i) in enumerate(ideas) if i.numeric]
    reviews, screens = await asyncio.gather(
        asyncio.gather(*(po.structured_call(
            p, run, reviewer, f"탐색 {round_no} · 아이디어 교차 검토 ({seat.name}의 아이디어)", IDEA_REVIEW_SYSTEM,
            json.dumps(shown | {"ideas": [{"index": k, **i.model_dump(exclude_none=True)}
                                          for k, i in enumerate(found_set.ideas)]}, ensure_ascii=False),
            parse_review) for (seat, found_set), reviewer in zip(found, reviewers)), return_exceptions=True),
        asyncio.gather(*(po.screen(p, f"아이디어 {k + 1}", ideas[k][1].numeric.model_dump()) for k in numeric),
                       return_exceptions=True))
    po.gathered([*reviews, *screens])   # re-raise cancellation or the cost cap
    verdicts, offset = {}, 0
    for (seat, found_set), reviewer, review in zip(found, reviewers, reviews):
        if isinstance(review, BaseException):
            po.event(p, "critique_skipped", f"아이디어 검토 실패 ({seat.name}의 아이디어): {str(review)[:200]}")
        else:
            verdicts |= {offset + v.index: (v, reviewer) for v in review.verdicts if v.index < len(found_set.ideas)}
        offset += len(found_set.ideas)
    screened = {k: r for k, r in zip(numeric, screens) if not isinstance(r, BaseException)}
    for k, (seat, idea) in enumerate(ideas):
        entry = {"id": f"I{len(p['ideas']) + 1}", "round": round_no, **idea.model_dump(exclude_none=True, exclude={"numeric"}),
                 "by": seat.model_id}
        if k in verdicts:
            verdict, reviewer = verdicts[k]
            entry["review"] = verdict.model_dump(exclude={"index"}) | {"by": reviewer.model_id}
        if k in screened:
            entry["numeric_result"] = {key: screened[k][key] for key in ("status", "margin") if key in screened[k]}
        refuted = screened.get(k, {}).get("status") == "counterexample_candidate"
        if idea.kind == "conjecture" and idea.statement and not refuted and entry.get("review", {}).get("verdict") != "false":
            node = add_case(p, f"case_{entry['id'].lower()}", f"추측 {entry['id']}", idea.statement,
                            round_no=round_no + 1, why=idea.text[:1500], origin=entry["id"])
            entry["node_id"] = node["id"]
        p["ideas"].append(entry)
    refresh_ideas(p)
    p["explore_round"] = round_no
    p["status"] = po.project_status(p)
    promising = sum(1 for i in p["ideas"] if i["round"] == round_no and (i.get("review") or {}).get("verdict") == "promising")
    queued = sum(1 for i in p["ideas"] if i["round"] == round_no and i.get("node_id"))
    po.event(p, "explore", f"탐색 {round_no} 완료 · 경우 {len(attempted)}개 탐색, {len(proved)}개 증명 · "
                           f"아이디어 {len(ideas)}개 (유망 {promising}) · 다음 탐색에 추측 {queued}개")
