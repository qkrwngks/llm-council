"""Checkpointed, bounded research runs. Only lean_runner can verify a proof."""
import asyncio
import hashlib
import json
import re
import time
import uuid

import cert_track  # imports this module back; used only at call time
import experience
import explore  # imports this module back; used only at call time
import lean_name_lookup
import lean_repl
import lean_runner
import local_prover
import numeric_screen
import premise_hints
import pricing
import proof_explainer  # imports this module back; used only at call time
import storage
import sketch_engine  # sketch_engine and survey import this module back; used only at call time
import landscape
import models
import survey
import theorem_retrieval
from proof_search import next_action, proof_key
from llm_json import decode_json
from models import GENERATION_OPTIONS, get_clients, quota_blocked, track_usage
from proof_types import CrossCritique, Plan, ReformulationSet, RunRequest, SurveyRequest

TASKS: dict[str, asyncio.Task] = {}


class BudgetExhausted(BaseException):
    """The run's cost cap is reached. Like cancellation, it passes through the
    `except Exception` of individual attempts and ends the whole run."""


# Outcomes of gathered work that end the run instead of counting as one path's failure.
FATAL = (asyncio.CancelledError, BudgetExhausted)


def run_usage(run):
    return [u for c in run["calls"] for u in c.get("usage") or []]


def run_cost(run):
    """Spent so far in this run, at list prices; an unpriced model counts as infinite."""
    return pricing.budget_cost(run_usage(run))


def gathered(outcomes):
    """Outcomes of asyncio.gather(..., return_exceptions=True), after re-raising any
    that must end the run (cancellation, the cost cap)."""
    for outcome in outcomes:
        if isinstance(outcome, FATAL):
            raise outcome
    return outcomes


def settle_paths(p, node, outcomes, label):
    """Parallel search paths: each failure is logged; if every path failed and the
    node is still unproved, the first failure is the run's."""
    failures = [o for o in gathered(outcomes) if isinstance(o, BaseException)]
    for failure in failures:
        event(p, "chain_failed", f"{label} 하나가 중단되었습니다: {str(failure)[:200]}")
    if failures and len(failures) == len(outcomes) and node["status"] != "verified":
        raise failures[0]


def goal_of(p):
    return next((n for n in p["nodes"] if n["id"] == "goal"), None)


PROVED = ("verified", "certified")


def same_statement(a, b):
    return " ".join(a.split()) == " ".join(b.split())


def proved_results(p):
    """What this project has already proved, for a planner to build on."""
    return [{k: n[k] for k in ("id", "title", "statement")} for n in p["nodes"]
            if n.get("status") in PROVED and n["id"] != "goal"]


def reuse_proofs(known, nodes):
    """A planned lemma stated exactly like a proved one takes its proof instead of a new search."""
    for node in nodes:
        match = next((k for k in known if same_statement(k["statement"], node["statement"])), None)
        if match and node["id"] != "goal" and node.get("status") not in PROVED:
            node.update({key: match[key] for key in ("status", "proof", "attempts", "kind", "certificate")
                         if key in match and key != "kind"} | {"confirmed": True, "reused_from": match["id"]})


def replan(p):
    """Drop the plan but keep what it proved: proved lemmas become exploration cases (they
    stay, and the next plan sees and may reuse them), the goal statement stays fixed."""
    goal = goal_of(p)
    if goal and not p.get("formal_statement"):
        p["formal_statement"] = goal["statement"]
    kept = []
    for n in p["nodes"]:
        if n.get("kind") == "case":
            kept.append(n)
        elif n["id"] != "goal" and n.get("status") in PROVED:
            kept.append(n | {"kind": "case", "origin": "plan"})
    p["nodes"], p["plan"], p["plans"] = kept, None, None
    p["status"] = "draft"


def cases(p):
    """Exploration cases (explore.py): never dependencies, never part of the verdict."""
    return [n for n in p["nodes"] if n.get("kind") == "case"]


def confirm(node):
    node.update(confirmed=True, status=confirmed_status(node))


GUIDANCE_NOTE = ("Guidance from the researcher (a person who knows this problem): directions, known "
                 "reductions and where the difficulty lies. Take it seriously as a route, but it is not "
                 "proved here: every step still needs its own proof or Lean check.")


def brief(p, keys=("problem", "assumptions", "sources")):
    """The project as every prompt states it, with the researcher's guidance when given."""
    out = {k: p[k] for k in keys}
    if p.get("guidance"):
        out["researcher_guidance"] = {"note": GUIDANCE_NOTE, "text": p["guidance"]}
    return out


def seats_and_context(p, req):
    clients = get_clients()
    writer, critic = clients.get(req.writer), clients.get(req.critic)
    if not writer or not critic:
        raise ValueError("선택한 모델을 사용할 수 없습니다. 모델 설정을 확인하세요.")
    return clients, writer, critic, json.dumps(brief(p), ensure_ascii=False)

PLAN_SYSTEM = '''You are a mathematics research planner. Return ONLY a JSON object:
{"interpretation":"precise meaning and assumptions in Korean", "formal_statement":"one-line Lean proposition",
 "strategies":["distinct approach in Korean"], "lemmas":[{"id":"lemma_short_name", "title":"Korean title", "statement":"one-line Lean proposition", "depends_on":[]}],
 "goal_dependencies":[], "gaps":["unresolved issues in Korean"]}.
Use Lean 4.19.0 with Mathlib. All variables must be explicitly quantified, autoImplicit is false.
Use no definitions, commands, comments, by blocks, or new axioms in statements. Preserve the user's exact mathematical claim and assumptions.
Prefer zero lemmas for simple problems. For complex problems use at most 6 lemmas in topological order.
Every lemma id must match ^lemma_[a-z0-9_]{1,40}$ (e.g. lemma_degree_two).
Dependencies name only earlier lemmas. Do not strengthen assumptions to make the problem easy.
When a statement (the goal or a lemma) is an inequality over real variables, also give it a
"numeric" field: {"variables":["x"], "assume":["x > 0"], "claim":"x + 1/x >= 2", "domain":[-10,10]}
in Python syntax (** for powers; abs/min/max/sqrt allowed). It must restate that statement
faithfully — a CPU search will look for counterexamples before any proof attempt. Omit it otherwise.
If "reformulations" from other fields are given, weigh them: when they apply, make the
strategies span at least two different fields and name the field in each strategy. A
reformulation is only a search direction; formal_statement must still state the ORIGINAL claim.
If "literature" (a prior-work survey) is given, start from its frontier, not from zero: do not
plan lemmas that reprove results it lists as known. When the plan needs such a known result,
state it as a cited assumption: a lemma with "cited_from":["F3"] naming the checked findings it
formalizes and no depends_on. Its statement must say exactly what the cited text states, never
more (keep every hypothesis and exception). Cited assumptions are not proved here; results using
them are verified only conditionally. Spend the proved lemmas on what lies beyond the frontier,
and say in gaps which barriers from the survey the plan must get past.
A lemma that is a finite check over a BOUNDED parameter region (an inequality on a compact box,
a nonvanishing on a compact set) may set "method":"certify" and "claim": a precise, self-contained
statement of the region and the inequality for an interval-arithmetic program. It is certified by
two independent programs instead of a Lean proof and becomes a hypothesis of the goal (the result is
then verified conditionally on the certificate). Keep its Lean statement exact. Unbounded regions,
limits and all-degree statements need analytic (Lean) lemmas that reduce them to bounded checks.
''' + landscape.RULE + '''
If "proved_results" is given, those statements are already proved in this project (Lean-verified).
To build on one, list it as a lemma with EXACTLY the same statement: its proof is reused, it is not
proved again. Prefer routes that use them; spend new lemmas only on what they do not cover.
If "required_formal_statement" is given, set formal_statement to exactly it.
If "alternative_to" is given, another plan already exists: propose a genuinely different route
(a different key idea or decomposition, not a renaming) through the given "lens".
If "revise" is given, you wrote "your_plan" and a different reviewer wrote "critique": return your
plan improved: fix or drop suspect lemmas, answer the fatal flaw, borrow from "other_plans" what
helps. Keep what was sound; do not merely rename.
If "direct_attempts" are given, a direct proof of the goal already failed with these Lean errors:
plan lemmas that get past exactly what blocked it, and do not plan lemmas a direct proof would close.
If "experience" lists earlier plans on similar problems and how far each got, prefer routes that
progressed, and do not repeat a route that stalled unless you say in gaps what is different now.
Do not claim an open problem solved. All output is an unverified proposal. Do not fabricate references.'''
REFORMULATE_SYSTEM = '''You are a mathematician who crosses field boundaries. Restate the given problem
in the language of 2 to 4 DIFFERENT fields other than its native one (e.g. linear algebra, probability,
complex analysis, convex geometry, potential theory, combinatorics, topology, optimization).
Return ONLY JSON {"reformulations":[{"field":"field name in Korean",
 "restatement":"the problem as an exact statement in that field, in Korean",
 "key_tools":["theorems or techniques of that field that could apply"],
 "search_terms":["Mathlib-style identifiers or keywords, e.g. inner_mul_le_norm_mul_norm, convexHull, Finset.sum"],
 "promise":"why this view might expose a proof, in Korean",
 "risk":"where the translation could lose or change information, in Korean"}]}.
Limits: at most 6 key_tools and at most 8 search_terms per view (each term at most 60 characters).
Each restatement must be equivalent to the problem or explicitly say in risk what is weakened.
Prefer views that change which tools apply, not mere rewording. Do not claim any proof.
Do not fabricate theorem names or references; mark uncertain names as uncertain.'''
BACKTRANSLATE_SYSTEM = '''You see ONLY Lean propositions, with no problem context. Translate each into
precise Korean mathematical language, stating quantifiers, variable types, and hypotheses exactly
as written. Do not guess unstated intent, do not add assumptions, do not judge truth. Text only.'''
CRITIC_SYSTEM = '''You are a skeptical mathematical reviewer. In Korean, identify missing assumptions,
circular dependencies, potential counterexamples, and gaps. For a cited assumption, check that its
Lean statement is not stronger than the cited source (every hypothesis and exception kept). Distinguish a conjectured counterexample
from a checked one. Review whether the Lean statement matches the original problem.
Never certify a proof or claim to have executed code. Be specific and concise. Text only.'''
CROSS_CRITIQUE_SYSTEM = '''You review ANOTHER planner's proof plan for a fixed theorem. Return ONLY JSON
{"score": 1-10 (how likely this route ends in a complete formal proof), "fatal_flaw": "Korean, or empty",
 "suspect_lemmas": ["ids of lemmas likely false, or as hard as the theorem itself"],
 "missing_idea": "Korean: what the route lacks, or empty", "advice": "Korean: the single most useful change"}.
Test each lemma for truth (try small or extreme cases), check that the lemmas really imply the goal,
and flag any lemma that is a restatement of the difficulty. Be concrete; do not rewrite the plan.'''
PROOF_SYSTEM = '''Produce ONLY JSON {"proof":"by\\n  ...", "explanation":"brief Korean explanation"}.
Prove the EXACT fixed Lean proposition given, with Lean 4.19.0 and Mathlib.
Only a tactic block starting with by. No sorry, admit, axioms, definitions, commands, comments,
strings, metaprogramming, native_decide, nested by blocks, semicolons, or tactic quotations
(the combinator `t1 <;> t2` is allowed when both are allowed tactics).
One tactic per line. Basic tactics allowed: intro, exact, apply, refine, rfl, simp, simpa, rw,
omega, ring, norm_num, linarith, nlinarith, positivity, gcongr, field_simp, norm_cast,
push_cast, constructor, cases, rcases, induction, assumption, decide, ext, have, show,
change, use, classical, aesop, tauto.
calc chains are allowed for inequalities. Format: the calc line and each _ step must end
with := by, and that step's tactics go indented on the following lines. Example:
calc a = b := by
    ring
  _ ≤ c := by
    linarith
Use only the verified dependencies provided and declarations actually available in Mathlib.
Retrieved declarations and past proofs are hints, not certificates. Check all hypotheses.
name_checks lists names a model proposed. Never use a name whose lean_check is unknown.
lean_check exists only confirms the name and the shown type; check its hypotheses yourself.
A name with index missing and no lean_check is unconfirmed, not known to exist.
reformulations and cross_domain_theorems are views from other fields: use one if it gives a
shorter route, but the proof must close the fixed Lean proposition itself.
Follow the selected next_action and strategy. Never repeat an explicitly rejected candidate.
Do not change the proposition or assumptions.
Use the previous Lean diagnostic to correct a failed attempt. If stuck, explain honestly.'''
PROOF_SYSTEM_SHA256 = hashlib.sha256(PROOF_SYSTEM.encode()).hexdigest()


def event(p, kind, text):
    p["events"].append({"time": time.time(), "kind": kind, "text": text})


def checkpoint(p):
    saved = storage.save_project(p)
    p.update(saved)


def new_node(node_id, title, statement, deps=None, citation=None):
    """citation (from survey.citation) makes the node a cited assumption: a published
    result taken as a hypothesis after human review, never proved or verified here."""
    node = {"id": node_id, "title": title, "statement": statement, "depends_on": deps or [],
            "confirmed": False, "status": "awaiting_review", "attempts": [], "proof": None}
    if citation:
        node.update(kind="cited", citation=citation)
    return node


def confirmed_status(node):
    return "cited" if node.get("kind") == "cited" else "unverified"


def hypothesis(node):
    """A cited published result or a computer-certified lemma: a hypothesis of every
    theorem resting on it, never proved in Lean (lean_runner.HYPOTHESES)."""
    return node.get("kind") in lean_runner.HYPOTHESES


def settled(node):
    """Usable as a dependency: a confirmed statement that is proved, cited or certified.
    The frontend's `satisfied` mirrors this."""
    return bool(node and node["confirmed"] and (node["status"] == "verified" or hypothesis(node)))


def dep_ids(p, node):
    """The dependency list this node can use now, or None. A goal reached by several
    plans has one list per plan ("alternatives"); any fully satisfied one will do."""
    by_id = {n["id"]: n for n in p["nodes"]}
    options = [a["depends_on"] for a in node["alternatives"]] if node.get("alternatives") else [node["depends_on"]]
    return next((ids for ids in options if all(settled(by_id.get(k)) for k in ids)), None)


def dependencies(p, node):
    by_id = {n["id"]: n for n in p["nodes"]}
    result, visited = [], set()
    def visit(key):
        if key in visited:
            return
        item = by_id[key]
        if hypothesis(item):
            if not item["confirmed"]:
                raise ValueError(f"인용된 가정 {key}의 명제를 먼저 확인하고 고정하세요.")
        elif item["status"] != "verified" or not item["confirmed"] or not item["proof"]:
            raise ValueError(f"선행 보조정리 {key}의 검증이 필요합니다.")
        for dep in item["depends_on"]:
            visit(dep)
        visited.add(key)
        result.append(item)
    ids = node["depends_on"]
    if node.get("alternatives"):
        ids = dep_ids(p, node)
        if ids is None:
            raise ValueError("목표 정리의 어느 계획도 선행 보조정리가 모두 검증되지 않았습니다.")
    for dep in ids:
        visit(dep)
    return result


def dependency_context(p, node):
    """Proved dependencies, plus cited assumptions when there are any. A cited
    assumption is a hypothesis of the theorem being proved, and a dependency that
    rests on cited assumptions takes them as explicit arguments first."""
    deps = dependencies(p, node)
    needs = lean_runner.cited_requirements(deps)
    context = {"verified_dependencies": [
        {"id": d["id"], "statement": d["statement"]} | ({"arguments": needs[d["id"]]} if needs[d["id"]] else {})
        for d in deps if not hypothesis(d)]}
    cited = [d for d in deps if hypothesis(d)]
    if cited:
        context["cited_assumptions"] = {
            "note": "Published results or computer-certified lemmas taken as hypotheses of the theorem being "
                    "proved, each named by its id; "
                    "use them like lemmas. A verified dependency with arguments must be applied to those "
                    "hypotheses first, e.g. (lemma_b lemma_a).",
            "hypotheses": [{"id": d["id"], "statement": d["statement"]} for d in cited]}
    return context


def project_status(p):
    goal = goal_of(p)
    if goal is None:   # not planned yet (exploration cases alone are no plan)
        return "draft"
    if goal["status"] == "verified":
        return "conditionally_verified" if goal.get("conditional_on") else "verified"
    if any(not n["confirmed"] for n in p["nodes"] if n.get("kind") != "case"):
        return "awaiting_review"
    return "ready"


async def model_call(p, run, client, role, system, prompt):
    if client.is_mock:
        raise ValueError("실제 모델 API 키가 필요합니다. 키 없이도 명제 입력과 수동 증명 검증은 가능합니다.")
    # a phase may run under a lower cap (phase_cap) so a later phase keeps its share
    cap = run.get("phase_cap") or run.get("config", {}).get("max_cost_usd")
    if cap is not None and run_cost(run) >= cap:
        raise BudgetExhausted(f"비용 한도 US$ {cap:.2f}에 도달했습니다.")
    call = {"role": role, "model": client.model_id, "started_at": time.time(), "status": "running"}
    run["calls"].append(call)
    event(p, "model", f"{client.name} · {role}")
    checkpoint(p)
    try:
        # complete() enforces the per-call time limit itself.
        with track_usage() as usage:
            output = await client.complete(system, prompt)
        call.update(status="completed", output=output,
                    used_tokens=sum(u["input_tokens"] + u["output_tokens"] for u in usage),
                    usage=[dict(u) for u in usage])  # per provider record: model, input/output tokens
        return output
    except BaseException as exc:
        cancelled = isinstance(exc, asyncio.CancelledError)
        call.update(status="interrupted" if cancelled else "failed",
                    error=type(exc).__name__ if cancelled else str(exc))
        raise
    finally:
        call["finished_at"] = time.time()
        checkpoint(p)


async def structured_call(p, run, client, role, system, prompt, parse):
    """model_call whose output must pass `parse`. A malformed answer (bad JSON, a
    schema violation, a disallowed Lean fragment: all ValueErrors) is sent back once
    with the error, since such format slips are common and cheap to correct."""
    output = await model_call(p, run, client, role, system, prompt)
    try:
        return parse(output)
    except ValueError as exc:
        event(p, "format_retry", f"{client.name} · {role}: 형식 오류로 한 번 다시 요청합니다.")
        retry = (f"{prompt}\n\nYour previous answer:\n{output}\n\nIt was rejected:\n{str(exc)[:3000]}\n"
                 "Return the corrected JSON object only.")
        return parse(await model_call(p, run, client, f"{role} (형식 수정)", system, retry))


def parse_reformulations(output):
    return ReformulationSet.model_validate(decode_json(output))


def plan_parser(checked_findings=frozenset(), formal_statement=None):
    def parse(output):
        plan = Plan.model_validate(decode_json(output))
        if formal_statement is not None and " ".join(plan.formal_statement.split()) != " ".join(formal_statement.split()):
            raise ValueError("formal_statement must be exactly required_formal_statement.")
        for statement in [plan.formal_statement] + [x.statement for x in plan.lemmas]:
            lean_runner.validate_fragment(statement)
        unknown = {i for x in plan.lemmas for i in x.cited_from} - set(checked_findings)
        if unknown:
            raise ValueError(f"cited_from must name checked survey findings; unknown: {sorted(unknown)}")
        return plan
    return parse


def settle_status(node):
    """A node's status follows from its attempts, so concurrent attempts (parallel
    chains) cannot leave it inconsistent: verified once any attempt verified (the
    first verified proof is kept), checking while one runs, else unverified."""
    verified = next((a for a in node["attempts"] if a["status"] == "verified"), None)
    if verified:
        node["status"], node["proof"] = "verified", node.get("proof") or verified["proof"]
    elif any(a["status"] == "checking" for a in node["attempts"]):
        node["status"] = "checking"
    else:
        node["status"] = "unverified"


async def verify_attempt(p, node, proof, *, model="manual", explanation="", search_context=None):
    deps = dependencies(p, node)
    attempt = {"id": uuid.uuid4().hex, "created_at": time.time(), "model": model,
               "proof": proof, "explanation": explanation, "status": "checking"}
    if search_context is not None:
        attempt["search"] = search_context
    node["attempts"].append(attempt)
    settle_status(node)
    event(p, "verify", f"{node['title']} · Lean 검증 시작")
    checkpoint(p)
    try:
        result = await lean_runner.verify(node["statement"], proof, deps)
    except asyncio.CancelledError:
        attempt.update(status="interrupted", log="검증이 중단되었습니다.")
        settle_status(node)
        checkpoint(p)
        raise
    except Exception as exc:
        result = {"status": "unavailable", "log": str(exc)}
    attempt.update(result)
    settle_status(node)
    if node["status"] == "verified":
        # The checked theorem takes these published results as hypotheses.
        node["conditional_on"] = [d["id"] for d in deps if hypothesis(d)]
    event(p, "verify", f"{node['title']} · {result['status']}")
    checkpoint(p)
    return result


async def _screen(spec: dict) -> dict:
    """numeric_screen.screen off the event loop; a malformed spec is a result, not an error."""
    try:
        return await asyncio.to_thread(numeric_screen.screen, spec)
    except ValueError as exc:
        return {"status": "invalid_spec", "error": str(exc)}


async def screen(p, target, spec: dict) -> dict:
    """_screen, with a counterexample candidate announced (advisory evidence, never a verdict)."""
    result = await _screen(spec)
    if result["status"] == "counterexample_candidate":
        event(p, "numeric_counterexample",
              f"{target} · 수치 반례 후보 (margin {result['margin']:.4g}) — 명제 또는 수치 재서술을 재검토하세요.")
    return result


async def reformulate(p, run, clients, context):
    """Every live general seat restates the problem in other fields, concurrently.
    Different model families err differently, so the views are pooled. A seat
    that fails or returns malformed JSON is skipped: views are optional input."""
    seats = [c for mid, c in clients.items() if mid != "math" and not c.is_mock]
    seats = list({id(c): c for c in seats}.values())
    outputs = await asyncio.gather(*(structured_call(p, run, c, "관점 전환", REFORMULATE_SYSTEM, context,
                                                     parse_reformulations)
                                     for c in seats), return_exceptions=True)
    views = []
    for seat, parsed in zip(seats, gathered(outputs)):
        if isinstance(parsed, BaseException):
            event(p, "reformulation_skipped", f"{seat.name} · 관점 전환 결과를 사용할 수 없습니다: {str(parsed)[:200]}")
            continue
        views += [{"model": seat.model_id, **r.model_dump()} for r in parsed.reformulations]
    event(p, "reformulation", f"관점 전환 {len(views)}개: " + ", ".join(v["field"] for v in views))
    return views


def _reformulation_terms(p):
    return [t for v in p.get("reformulations") or [] for t in v["key_tools"] + v["search_terms"]]


def cross_domain_theorems(p, limit=4):
    """Mathlib declarations matching the reformulations' vocabulary, not the statement's."""
    terms = " ".join(_reformulation_terms(p))
    if not terms:
        return []
    return theorem_retrieval.search(terms, limit=limit, include_projects=False)["theorems"]


# Global declaration names a model wrote: dotted (Real.log_le) or snake_case (sq_nonneg).
_NAME_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)+|[A-Za-z][A-Za-z0-9']*_[A-Za-z0-9_']+")
_BINDERS = re.compile(r"(?:\b(?:intro|intros|rintro|obtain|fun|have|with)\b|[|∀∃λ])([^:=⟩\n]*)")
NAME_CHECK_NOTICE = ("Names proposed by models, not verified facts. index: source-index lookup "
                     "(missing does not mean absent). lean_check: `#check` in Mathlib v4.19.0; exists "
                     "confirms only the name and its type, never that it proves this goal; unknown means "
                     "Lean has no such global name.")


def suggested_names(p, node, diagnostics):
    """Model-proposed declaration names: the perspective-shift tools/terms and the
    global names used in the latest attempt. Locally bound names are excluded."""
    names = _reformulation_terms(p)
    last = diagnostics[-1].get("proof", "") if diagnostics else ""
    local = {w for chunk in _BINDERS.findall(node["statement"] + "\n" + last) for w in re.findall(r"[\w']+", chunk)}
    names += [n for n in _NAME_TOKEN.findall(last) if n.split(".")[0] not in local]
    return [n for n in dict.fromkeys(names)
            if lean_name_lookup.valid_name(n) and n not in lean_runner.TACTICS][:lean_name_lookup.MAX_NAMES]


async def premise_context(node, diagnostic, names):
    """Index hints plus a Lean #check for names the index lacks or cannot resolve.
    Model suggestions stay labeled as such; nothing here is a verified dependency."""
    # The index scan is CPU-bound; keep it off the event loop so concurrent problems progress.
    hints = await asyncio.to_thread(premise_hints.build_hints, node["statement"], diagnostic, suggested_names=names)
    unresolved = [c["requested"] for c in hints["name_checks"] if c["status"] in ("missing", "ambiguous")]
    lean = await lean_name_lookup.check_names(unresolved) if unresolved else {}
    checks = []
    for c in hints["name_checks"]:
        if c["status"] == "invalid":
            continue
        entry = {"name": c["requested"], "source": "model_suggested", "index": c["status"],
                 "index_matches": c["matches"][:5]}
        if found := lean.get(c["requested"]):
            entry["lean_check"] = found["status"]
            if "type" in found:
                entry["lean_type"] = found["type"]
        checks.append(entry)
    return hints, checks


MAX_PROOF_CHARS = 16000


async def repair_loop(p, run, node, writer, *, review="", diagnostics, attempted_keys, budget,
                      strategies=(), use_hints=True, exclude_names=frozenset(), past_proofs=True,
                      retry_sampling=None, stop=None, strategy_offset=0, cross_domain=None):
    """Bounded generate -> Lean -> diagnose -> regenerate loop for one fixed statement.

    The statement and dependencies never change between attempts. An identical
    candidate is never re-verified. unavailable stops the loop; neither it nor a
    timeout is ever recorded as a mathematical success. Each attempt keeps the
    exact prompt the model saw, so traces never mix in hints learned later.

    stop (asyncio.Event) lets parallel chains end once any of them verifies;
    strategy_offset starts each chain on a different strategy.
    """
    # exclude_names hides declarations from retrieval, e.g. the Mathlib theorem a
    # benchmark problem was taken from; a model may still recall it by itself.
    def keep(theorems):
        return [t for t in theorems if t["name"] not in exclude_names]
    if use_hints:
        cross_domain = keep(cross_domain_theorems(p) if cross_domain is None else cross_domain)
    else:
        cross_domain = []
    stop = stop or asyncio.Event()
    for _ in range(budget):
        if stop.is_set():
            break
        action = next_action(diagnostics, attempt_index=len(diagnostics) + strategy_offset,
                             strategies=list(strategies))
        if action["action"] == "stop":
            break
        diagnostic = diagnostics[-1].get("log", "") if diagnostics else ""
        payload = {"problem": p["problem"], "assumptions": p["assumptions"],
                   "fixed_statement": node["statement"], "review": review,
                   **dependency_context(p, node),
                   "previous_attempts": [{"proof": a.get("proof", ""), "status": a["status"], "log": a.get("log", "")[-8000:]}
                                         for a in diagnostics[-3:]],
                   "next_action": action,
                   "reformulations": [{k: v[k] for k in ("field", "restatement", "key_tools")}
                                      for v in p.get("reformulations") or []]}
        search_context = dict(action)
        if use_hints:
            # Theorem hints come from premise_hints; the search here is only for past
            # project proofs. past_proofs=False keeps benchmark problems independent.
            retrieval = (theorem_retrieval.search(node["statement"], diagnostic, project_id=p["id"])
                         if past_proofs else {"past_proofs": []})
            hints, checks = await premise_context(node, diagnostic, suggested_names(p, node, diagnostics))
            hints = {**hints, "theorems": keep(hints["theorems"])}
            payload["retrieval_hints"] = {"theorems": hints["theorems"], "past_proofs": retrieval["past_proofs"],
                                          "cross_domain_theorems": cross_domain, "notice": hints["notice"]}
            payload["name_checks"] = {"names": checks, "notice": NAME_CHECK_NOTICE}
            search_context.update(retrieval={**retrieval, "theorems": hints["theorems"]}, name_checks=checks,
                                  omitted=hints["omitted"])
            event(p, "search", f"{node['title']} · {action['action']} · 정리 후보 {len(hints['theorems'])}개"
                               f" · 이름 확인 {len(checks)}개")
        prompt = json.dumps(payload, ensure_ascii=False)
        search_context.update(prompt=prompt, system_sha256=PROOF_SYSTEM_SHA256, writer=writer.model_id)
        run.setdefault("search_steps", []).append(search_context)
        checkpoint(p)
        # retry_sampling={"temperature": t, "seed": s}: the first generation stays
        # greedy; each retry samples with a seed fixed by its position, so runs
        # are reproducible and every compared model gets identical conditions.
        options = {}
        if retry_sampling and diagnostics:
            options = {"temperature": retry_sampling["temperature"], "seed": retry_sampling["seed"] + len(diagnostics)}
            search_context["sampling"] = options
        try:
            token = GENERATION_OPTIONS.set(options)
            try:
                output = await model_call(p, run, writer, "증명 생성·수정", PROOF_SYSTEM, prompt)
            finally:
                GENERATION_OPTIONS.reset(token)
            candidate = decode_json(output)
            proof = candidate["proof"]
            if not isinstance(proof, str) or not proof.strip() or len(proof) > MAX_PROOF_CHARS:
                raise ValueError("증명 응답이 비었거나 형식 또는 길이가 잘못되었습니다.")
        except Exception as exc:
            # An empty answer, a refusal or a provider error costs this attempt, not the node.
            diagnostics.append({"status": "invalid_output", "proof": "", "log": str(exc)})
            search_context["outcome"] = "invalid_output"
            event(p, "invalid_output", f"모델 응답을 증명으로 읽을 수 없습니다: {exc}")
            checkpoint(p)
            continue
        key = proof_key(proof)
        if key in attempted_keys:
            # Spend the generation budget, but do not rerun an identical failed proof.
            diagnostic = {"status": "failed", "proof": proof, "log": "Repeated identical proof candidate; change strategy."}
            diagnostics.extend([diagnostic, diagnostic])
            search_context["outcome"] = "duplicate_candidate"
            event(p, "duplicate", "이미 시도한 동일 증명입니다. 다음 시도는 전략을 변경합니다.")
            checkpoint(p)
            continue
        if stop.is_set():
            search_context["outcome"] = "stopped_after_other_chain_verified"  # not verified, not failed
            break
        attempted_keys.add(key)
        result = await verify_attempt(p, node, proof, model=writer.model_id,
                                      explanation=str(candidate.get("explanation", "")), search_context=search_context)
        diagnostics.append({"proof": proof, **result})
        search_context["outcome"] = result["status"]
        if result["status"] in ("verified", "unavailable"):
            stop.set()  # verified: other chains are done; unavailable: none can verify now
            break


async def parallel_repair(p, run, node, writers, *, chains, review="", diagnostics, attempted_keys, budget,
                          strategies=()):
    """Wider search: `chains` independent repair loops on the same fixed statement,
    run concurrently. Writers rotate across chains (different model families err
    differently) and each chain starts from a different strategy. Candidates are
    shared through attempted_keys, so no proof is verified twice; the first Lean
    success stops every chain. Lean concurrency is bounded in lean_runner."""
    stop = asyncio.Event()
    cross_domain = cross_domain_theorems(p)  # depends only on p: once for all chains
    event(p, "search", f"{node['title']} · 병렬 탐색 {chains}개 경로 · " + ", ".join(w.name for w in writers))
    outcomes = await asyncio.gather(*(
        repair_loop(p, run, node, writers[i % len(writers)], review=review, diagnostics=list(diagnostics),
                    attempted_keys=attempted_keys, budget=budget, strategies=strategies, stop=stop,
                    strategy_offset=i, cross_domain=cross_domain)
        for i in range(chains)), return_exceptions=True)
    settle_paths(p, node, outcomes, "탐색 경로")


PLAN_TAGS = "abcd"
# Lenses for alternative plans when the reformulations offer too few distinct fields.
PLAN_LENSES = ["가장 직접적인 계산과 정규화", "귀류법과 극단 사례 분석", "귀납·경우 분석과 축소", "더 강한 명제로 일반화"]
DIRECT_TRIES = 2     # direct proof attempts (the second sees the first's Lean error) before planning or sketching
STALL_ATTEMPTS = 6   # attempts on a lemma, without success, after which its plan is deprioritized


def merge_plans(p, plans):
    """Nodes of several plans for one goal. Plan A keeps its lemma ids, others are
    prefixed by their tag; a lemma two plans state identically is one shared node.
    The goal records one dependency list per plan (alternatives)."""
    nodes, by_statement, alternatives, records = [], {}, [], []
    for plan, tag in zip(plans, PLAN_TAGS):
        rename = {}
        for lemma in plan.lemmas:
            key = " ".join(lemma.statement.split()) + ("|cited" if lemma.cited_from else "") + f"|{lemma.method}"
            if key in by_statement:
                shared = by_statement[key]
                rename[lemma.id] = shared["id"]
                shared["plans"].append(tag)
                continue
            new_id = lemma.id if tag == "a" else f"lemma_{tag}_{lemma.id[len('lemma_'):]}"[:46].rstrip("_")
            while any(n["id"] == new_id for n in nodes):
                new_id = new_id[:43] + f"_{len(nodes)}"
            rename[lemma.id] = new_id
            node = new_node(new_id, lemma.title, lemma.statement, [rename[d] for d in lemma.depends_on],
                            survey.citation(p, lemma.cited_from))
            node["plans"] = [tag]
            if lemma.method == "certify":
                node.update(method="certify", claim=lemma.claim)
            nodes.append(node)
            by_statement[key] = node
        alternatives.append({"plan": tag, "depends_on": list(dict.fromkeys(rename[d] for d in plan.goal_dependencies))})
        records.append({"tag": tag, **plan.model_dump(), "lemma_ids": list(dict.fromkeys(rename[l.id] for l in plan.lemmas))})
    goal = new_node("goal", "목표 정리", plans[0].formal_statement, alternatives[0]["depends_on"])
    goal["plans"] = [r["tag"] for r in records]
    if len(plans) > 1:
        goal["alternatives"] = alternatives
    return nodes + [goal], records


def next_seat(seats, seat, fallback):
    """Who checks seat's work: the next seat, another family, when there is one."""
    return seats[(seats.index(seat) + 1) % len(seats)] if len(seats) > 1 else fallback


def live_seat(preferred, seats):
    """preferred unless it is out of credit or quota; then the first live seat (or preferred)."""
    if not quota_blocked(preferred.model_id):
        return preferred
    return next((s for s in seats if not quota_blocked(s.model_id)), preferred)


def usable_seats(clients, writer, names):
    """The writer first, then every other requested seat that has credit or quota."""
    return list(dict.fromkeys([writer] + [clients[w] for w in names if w in clients and not quota_blocked(w)]))


async def plan_phase(p, run, req, clients, writer, critic, context):
    required = p.get("formal_statement") or None
    direct, tried = [], []
    if required and req.direct_first:
        goal = new_node("goal", "목표 정리", required)
        goal.update(confirmed=True, status="unverified")   # the fixed statement itself, as given
        explored = cases(p)
        p["nodes"] = explored + [goal]
        if await direct_attempt(p, run, goal, writer, [], set(), use_local=req.local_prover):
            p["status"] = project_status(p)
            return
        tried = goal["attempts"]
        direct = [{"proof": (a.get("proof") or "")[-2000:], "lean": (a.get("log") or "")[-1500:]} for a in tried]
        p["nodes"] = explored
    # Perspective shift first: the planner sees the problem through other
    # fields before committing to a strategy in the problem's native one.
    # Views of the same problem do not change between runs: an interrupted or
    # timed-out run that is started again reuses them instead of paying again.
    if not p.get("reformulations"):
        p["reformulations"] = await reformulate(p, run, clients, context)
        checkpoint(p)
    prior = survey.plan_context(p)
    past = experience.plan_context(p["problem"])
    base = (brief(p)
            | ({"reformulations": p["reformulations"]} if p["reformulations"] else {})
            | ({"literature": prior} if prior else {})
            | landscape.context(p)
            | ({"experience": past} if past else {})
            | ({"required_formal_statement": required} if required else {})
            | ({"proved_results": proved} if (proved := proved_results(p)) else {})
            | ({"direct_attempts": direct} if direct else {}))
    if past:
        event(p, "experience", f"비슷한 문제의 이전 계획 {len(past)}개를 참고합니다.")
    findings = survey.checked_finding_ids(p)
    seats = usable_seats(clients, writer, req.search_writers)
    first = await structured_call(p, run, writer, "증명 전략·보조정리 설계", PLAN_SYSTEM,
                                  json.dumps(base, ensure_ascii=False), plan_parser(findings, required))
    formal = first.formal_statement
    plans, meta = [first], [{"lens": "", "model": writer.model_id}]
    if req.plans > 1:
        # Alternatives run at once, each through a different lens and, when several
        # seats are live, from a different model: different routes to one goal.
        lenses = list(dict.fromkeys([v["field"] for v in p["reformulations"]] + PLAN_LENSES))
        summary = {"strategies": first.strategies, "lemmas": [l.statement for l in first.lemmas]}
        picks = [(seats[(i + 1) % len(seats)], lenses[i % len(lenses)]) for i in range(req.plans - 1)]
        jobs = [structured_call(
            p, run, seat, f"대안 계획 {PLAN_TAGS[i + 1].upper()}", PLAN_SYSTEM,
            json.dumps(base | {"alternative_to": summary, "lens": lens, "required_formal_statement": formal},
                       ensure_ascii=False),
            plan_parser(findings, formal)) for i, (seat, lens) in enumerate(picks)]
        for outcome, (seat, lens) in zip(gathered(await asyncio.gather(*jobs, return_exceptions=True)), picks):
            if isinstance(outcome, BaseException):
                event(p, "plan_skipped", f"대안 계획 하나를 쓰지 못했습니다: {str(outcome)[:200]}")
            else:
                plans.append(outcome)
                meta.append({"lens": lens, "model": seat.model_id})
    if req.cross_critique and len(plans) > 1:
        plans, critiques = await cross_critique(p, run, clients, plans, meta, base, findings, formal)
        for m, c in zip(meta, critiques):
            m.update(c)
    nodes, p["plans"] = merge_plans(p, plans)
    reuse_proofs([n for n in p["nodes"] if n.get("status") in PROVED], nodes)
    # Exploration cases stay; a proved lemma of an earlier plan that the new plan reused
    # lives on as the new lemma, and an old one whose id the new plan took is renamed.
    reused = {n["reused_from"] for n in nodes if n.get("reused_from")}
    taken = {n["id"] for n in nodes}
    kept = [c for c in cases(p) if not (c.get("origin") == "plan" and c["id"] in reused)]
    p["nodes"] = [c | {"id": c["id"] + "_prev"} if c["id"] in taken else c for c in kept] + nodes
    nodes[-1]["attempts"] = tried   # the goal keeps its direct attempts, so they are not repeated
    for record, m in zip(p["plans"], meta):
        record.update(m)
    p["plan"] = p["plans"][0]
    event(p, "plan", f"계획 {len(plans)}개 · 명제 {len(p['nodes'])}개")
    remember_plans(p)
    checkpoint(p)
    goal = next(n for n in p["nodes"] if n["id"] == "goal")
    lemmas = [n for n in p["nodes"] if n["id"] != "goal"]
    # Independent back-translation: the critic reads the Lean statements with
    # no context, so a statement-problem mismatch cannot hide behind intent.
    # Started first so the CPU screens below run during its network wait.
    statements_only = json.dumps({"goal": goal["statement"], "lemmas": {n["id"]: n["statement"] for n in lemmas}},
                                 ensure_ascii=False)
    # The statement check must not die with one seat's credit: another live family takes it.
    critic = live_seat(critic, usable_seats(clients, writer, req.search_writers))
    backtranslation_task = asyncio.create_task(
        model_call(p, run, critic, "형식 명제 역번역", BACKTRANSLATE_SYSTEM, statements_only))
    # CPU counterexample search over the planners' own numeric restatements.
    # A violation is advisory evidence for the critic, never a verdict: the
    # restatement itself is unverified model output.
    # Each record names the statement it describes: if the user later edits
    # a statement, a record whose text no longer matches is stale evidence.
    numeric = {"goal": first.numeric}
    for plan, record in zip(plans, p["plans"]):
        for lemma, node_id in zip(plan.lemmas, record["lemma_ids"]):
            numeric.setdefault(node_id, lemma.numeric)
    targets = [(n["id"], n["statement"], numeric.get(n["id"])) for n in [goal] + lemmas]
    specs = [(target, statement, spec.model_dump()) for target, statement, spec in targets if spec]
    try:
        outcomes = await asyncio.gather(*(screen(p, target, spec) for target, _, spec in specs))
    except BaseException:
        backtranslation_task.cancel()
        raise
    p["numeric_screens"] = [{"target": target, "statement": statement, "spec": spec, "result": outcome}
                            for (target, statement, spec), outcome in zip(specs, outcomes)]
    screens = p["numeric_screens"]
    backtranslation = await backtranslation_task
    p["backtranslation"] = {"text": backtranslation,
                            "statements": {target: statement for target, statement, _ in targets}}
    cited = {n["id"]: n["citation"] for n in p["nodes"] if n.get("kind") == "cited"}
    # Each cited assumption is checked against its source: never stronger than the quote.
    sources_note = ('\n인용된 가정의 출처(원문 대조 통과):\n' + json.dumps(cited, ensure_ascii=False)) if cited else ''
    review_prompt = (context + sources_note + '\n제안된 계획:\n' + json.dumps(p["plans"], ensure_ascii=False)
                     + '\n\n형식 명제의 독립 역번역(원문 문제를 보지 않고 작성됨) — 원문과 다른 주장이면 지적하라:\n'
                     + backtranslation)
    if screens:
        review_prompt += '\n\n수치 선별 결과(참고 증거이며 증명이 아님):\n' + json.dumps(screens, ensure_ascii=False)
    review = await model_call(p, run, critic, "명제·전략 반론", CRITIC_SYSTEM, review_prompt)
    p["reviews"].append({"time": time.time(), "model": critic.model_id, "text": review})
    p["status"] = "awaiting_review"
    event(p, "review", "문제의 의미와 형식 명제가 일치하는지 확인한 뒤 명제를 고정하세요.")


async def cross_critique(p, run, clients, plans, meta, base, findings, formal):
    """Plans review each other, then each author revises: plan k is reviewed by the
    seat after its author's, sees that critique and the other plans, and returns an
    improved plan for the same goal. A failed review or revision keeps the plan as
    it was. Returns (plans, per-plan {"critique", "revised"})."""
    by_id = {c.model_id: c for c in clients.values()}
    seats = list(dict.fromkeys(by_id[m["model"]] for m in meta))
    authors = [by_id[m["model"]] for m in meta]
    reviewers = [next_seat(seats, a, a) for a in authors]

    def view(plan):
        return {"strategies": plan.strategies, "goal_dependencies": plan.goal_dependencies,
                "lemmas": [{"id": l.id, "statement": l.statement, "depends_on": l.depends_on} for l in plan.lemmas]}

    def parse_critique(output):
        return CrossCritique.model_validate(decode_json(output))
    reviews = await asyncio.gather(*(
        structured_call(p, run, reviewer, f"계획 {PLAN_TAGS[k].upper()} 교차 비판", CROSS_CRITIQUE_SYSTEM,
                        json.dumps({"problem": p["problem"], "formal_statement": formal, "plan": view(plan)},
                                   ensure_ascii=False), parse_critique)
        for k, (plan, reviewer) in enumerate(zip(plans, reviewers))), return_exceptions=True)
    gathered(reviews)
    jobs = {}
    for k, review in enumerate(reviews):
        if isinstance(review, BaseException):
            event(p, "critique_skipped", f"계획 {PLAN_TAGS[k].upper()} 비판 실패: {str(review)[:200]}")
            continue
        others = [view(q) for j, q in enumerate(plans) if j != k]
        jobs[k] = structured_call(
            p, run, authors[k], f"계획 {PLAN_TAGS[k].upper()} 수정", PLAN_SYSTEM,
            json.dumps(base | {"revise": True, "your_plan": plans[k].model_dump(), "critique": review.model_dump(),
                               "other_plans": others, "required_formal_statement": formal}, ensure_ascii=False),
            plan_parser(findings, formal))
    revised = dict(zip(jobs, gathered(await asyncio.gather(*jobs.values(), return_exceptions=True))))
    out, notes = [], []
    for k, plan in enumerate(plans):
        review, new = reviews[k], revised.get(k)
        if isinstance(new, BaseException):
            event(p, "plan_skipped", f"계획 {PLAN_TAGS[k].upper()} 수정 실패, 원래 계획을 씁니다: {str(new)[:200]}")
        ok = new is not None and not isinstance(new, BaseException)
        out.append(new if ok else plan)
        notes.append({"revised": ok} | ({} if isinstance(review, BaseException) else {
            "critique": review.model_dump() | {"by": reviewers[k].model_id}}))
    scores = ", ".join(f"{PLAN_TAGS[k].upper()} {n['critique']['score']}" for k, n in enumerate(notes) if "critique" in n)
    event(p, "critique", f"계획끼리 교차 비판 후 수정했습니다 · 비판 점수 {scores or '없음'}")
    return out, notes


def remember_plans(p):
    """Each plan's route and progress, for planners of similar problems later.
    Re-recorded as progress changes (one record per project and plan)."""
    health = plan_health(p)
    goal = goal_of(p)
    finished = dep_ids(p, goal) if goal and goal["status"] == "verified" else None
    for plan in p.get("plans") or []:
        h = health.get(plan["tag"], {})
        own = next((a["depends_on"] for a in (goal or {}).get("alternatives") or [] if a["plan"] == plan["tag"]),
                   (goal or {}).get("depends_on"))
        experience.record("plan", p["problem"][:2000], {
            "problem": p["problem"][:300], "lens": plan.get("lens", ""), "model": plan.get("model", ""),
            "strategies": [x[:300] for x in plan.get("strategies", [])][:3],
            "lemmas": len(plan.get("lemma_ids", [])), "progress": round(h.get("progress", 0), 2),
            "proved_goal": finished is not None and finished == own,
            "stalled": h.get("stalled", False), "refuted": h.get("refuted", False),
            "critique_score": (plan.get("critique") or {}).get("score")},
            project_id=p["id"], record_id=f"{p['id']}:{plan['tag']}")


def tried_directly(node):
    return any(a.get("direct") for a in node["attempts"])


async def local_attempt(p, node, attempted_keys):
    """The free local prover's candidates for the statement, each checked like any
    other proof. True when one verified."""
    try:
        candidates = await local_prover.sample(node["statement"])
    except Exception as exc:
        event(p, "local_prover", f"로컬 증명 모델을 쓸 수 없습니다: {str(exc)[:200]}")
        return False
    for proof in candidates:
        text = lean_runner.by_block(proof)
        if proof_key(text) in attempted_keys:
            continue
        attempted_keys.add(proof_key(text))
        result = await verify_attempt(p, node, text, model=f"local:{local_prover.name()}",
                                      search_context={"engine": "local"})
        node["attempts"][-1]["direct"] = True
        if result["status"] == "verified":
            event(p, "direct", f"{node['title']} · 로컬 증명 모델이 무료로 증명했습니다.")
            return True
    return False


async def direct_attempt(p, run, node, writer, diagnostics, attempted_keys, use_local=True):
    """The writer alone proves the fixed statement, with Lean's error fed back once.
    Hard problems decompose into mostly easy pieces; each easy piece should end
    here, at the cost of one or two calls, before any plan, review or sketch. A
    configured local prover goes first, for free."""
    if use_local and local_prover.available() and await local_attempt(p, node, attempted_keys):
        return True
    diagnostics = list(node["attempts"]) or diagnostics
    event(p, "direct", f"{node['title']} · 먼저 바로 증명해 봅니다.")
    before = len(node["attempts"])
    await repair_loop(p, run, node, writer, review="", diagnostics=diagnostics, attempted_keys=attempted_keys,
                      budget=DIRECT_TRIES)
    for attempt in node["attempts"][before:]:
        attempt["direct"] = True
    if node["status"] == "verified":
        event(p, "direct", f"{node['title']} · 바로 증명했습니다. 계획·검토·스케치를 건너뜁니다.")
    return node["status"] == "verified"


def ready_nodes(p, cases=False):
    """Confirmed, unproved nodes whose dependencies are settled. Exploration cases
    (kind "case") are searched only by exploration runs, and other nodes only by
    proof runs."""
    return [n for n in p["nodes"] if n["confirmed"] and n["status"] != "verified" and not hypothesis(n)
            and (n.get("kind") == "case") == cases and not n.get("refuted") and not n.get("searched")
            and dep_ids(p, n) is not None]


def plan_health(p):
    """Per plan: progress (share of its lemmas verified or cited), whether a numeric
    screen found a counterexample candidate to one of its current statements,
    whether one of its lemmas has resisted STALL_ATTEMPTS attempts, and the score
    another seat gave it in cross critique (5 when it was not reviewed)."""
    by_id = {n["id"]: n for n in p["nodes"]}
    flagged = {s["target"] for s in p.get("numeric_screens") or []
               if s["result"].get("status") == "counterexample_candidate"
               and by_id.get(s["target"], {}).get("statement") == s["statement"]}
    health = {}
    for plan in p.get("plans") or [{"tag": "a", "lemma_ids": [n["id"] for n in p["nodes"] if n["id"] != "goal"]}]:
        ids = [i for i in plan["lemma_ids"] if i in by_id]
        done = sum(settled(by_id[i]) for i in ids)
        health[plan["tag"]] = {
            "progress": done / len(ids) if ids else 1.0,
            "refuted": any(i in flagged for i in ids),
            "stalled": any(by_id[i]["status"] != "verified" and len(by_id[i]["attempts"]) >= STALL_ATTEMPTS
                           for i in ids),
            "score": (plan.get("critique") or {}).get("score", 5)}
    return health


def schedule(p, candidates):
    """Order ready nodes for the next free slots: the goal first; then nodes of
    plans that are furthest along, then those other seats rated higher in cross
    critique; lemmas several plans need before single-plan
    ones; fresh nodes before much-tried ones. Plans with a counterexample
    candidate or a stalled lemma go last, but are not dropped."""
    health = plan_health(p)

    def key(node):
        if node["id"] == "goal":
            return (0, 0, 0, 0)
        tags = [t for t in node.get("plans") or ["a"] if t in health] or list(health)[:1]
        weak = all(health[t]["refuted"] or health[t]["stalled"] for t in tags)
        best = max(health[t]["progress"] for t in tags)
        score = max(health[t]["score"] for t in tags)
        return (2 if weak else 1, -best, -score, -len(tags), len(node["attempts"]))
    return sorted(candidates, key=key)


def node_strategies(p, node):
    if node.get("kind") == "case":   # an exploration case is not part of any plan
        return []
    plans = p.get("plans") or ([p["plan"]] if p.get("plan") else [])
    tags = node.get("plans") or ["a"]
    if node.get("alternatives") and (ids := dep_ids(p, node)) is not None:
        tags = [a["plan"] for a in node["alternatives"] if a["depends_on"] == ids][:1] or tags
    return next((plan.get("strategies", []) for plan in plans if plan.get("tag", "a") in tags), [])


async def prove_node(p, run, req, node, writer, critic, seats, context):
    """Bounded search on one node. Its outcome is the node's own status."""
    if node.get("method") == "certify":
        await cert_track.certify_node(p, run, node, seats, critic)
        return
    # Keep the mathematical target immutable while the strategy changes. Retrieval
    # is advisory: even a stored proof of the same textual target is rechecked.
    strategies = node_strategies(p, node)
    diagnostics = list(node["attempts"])
    remaining = req.max_attempts
    retrieval = await asyncio.to_thread(theorem_retrieval.search, node["statement"], project_id=p["id"])
    run["retrieval_mode"] = retrieval["mode"]
    attempted_keys = {proof_key(a["proof"]) for a in node["attempts"] if a.get("proof")}
    reusable = next((hit for hit in retrieval["past_proofs"]
                     if hit["exact_statement"] and proof_key(hit["proof"]) not in attempted_keys), None)
    if reusable:
        search_context = {"action": "reverify_past_proof", "origin": {
            k: reusable[k] for k in ("project_id", "node_id", "project_version", "evidence")}}
        event(p, "retrieval", f"{node['title']} · 동일한 명제의 이전 증명을 현재 환경에서 다시 검증합니다.")
        result = await verify_attempt(p, node, reusable["proof"], model="verified_memory", search_context=search_context)
        remaining -= 1
        attempted_keys.add(proof_key(reusable["proof"]))
        diagnostics.append({"proof": reusable["proof"], **result})
        if result["status"] in ("verified", "unavailable"):
            return
    if not remaining:
        return
    if req.direct_first and not tried_directly(node):
        if await direct_attempt(p, run, node, writer, diagnostics, attempted_keys, use_local=req.local_prover):
            return
        diagnostics = list(node["attempts"])
    try:
        review = await model_call(p, run, critic, "반례·논리 공백 탐색", CRITIC_SYSTEM,
                                  context + '\n현재 명제:\n' + node["statement"])
        p["reviews"].append({"time": time.time(), "model": critic.model_id, "text": review, "target": node["id"]})
    except Exception as exc:
        # the search goes on without the critique rather than dropping the node
        review = ""
        event(p, "critique_skipped", f"{node['title']} · {critic.name} 비판 실패: {str(exc)[:200]}")
    checkpoint(p)
    whole = req.engine == "whole"
    if not whole:
        try:
            await sketch_engine.search(p, run, node, seats, req, review=review, strategies=strategies)
        except lean_repl.Unavailable:
            event(p, "search", "상주 Lean 작업자를 쓸 수 없어 증명 전체를 쓰는 방식으로 탐색합니다.")
            whole = True
    if not whole:
        return
    if req.chains > 1:
        await parallel_repair(p, run, node, seats, chains=req.chains, review=review, diagnostics=diagnostics,
                              attempted_keys=attempted_keys, budget=remaining, strategies=strategies)
    else:
        await repair_loop(p, run, node, writer, review=review, diagnostics=diagnostics,
                          attempted_keys=attempted_keys, budget=remaining, strategies=strategies)


async def proof_phase(p, run, req, clients, writer, critic, context, cases=False):
    """Every ready node at once, up to req.parallel_nodes, in schedule order; a
    node that becomes ready when its lemmas are verified starts in the same run.
    Each node is searched at most once per run, so a run always ends."""
    ready_check = await lean_runner.availability()
    if not ready_check["available"]:
        p["status"] = "blocked"
        event(p, "unavailable", ready_check["reason"])
        return
    seats = usable_seats(clients, writer, req.search_writers)
    attempted, active, stopped_for_quota = [], {}, False
    run["targets"] = attempted
    try:
        while True:
            free = max(1, req.parallel_nodes) - len(active)
            candidates = [n for n in ready_nodes(p, cases) if n["id"] not in attempted
                          and (not req.target or n["id"] == req.target)]
            # A seat that ran out of credit mid-run leaves the rotation; with none left,
            # no new node starts (each would only fail on the provider and be lost).
            live = [s for s in seats if not quota_blocked(s.model_id)]
            if candidates and not live and not stopped_for_quota:
                stopped_for_quota = True
                event(p, "budget", "모든 좌석의 크레딧·한도가 소진되어 새 명제를 시작하지 않습니다. "
                                   "크레딧을 충전한 뒤 다시 실행하세요.")
            for node in schedule(p, candidates)[:free] if live else []:
                # Seats take turns leading nodes (direct attempt, sketch, repair), so every
                # model family writes proofs; the critic is the next seat, another family.
                # Sketch holes still go to req.fill_model.
                k = len(attempted) % len(live)
                crew = live[k:] + live[:k]
                lead, node_critic = crew[0], (crew[1] if len(crew) > 1 else critic)
                attempted.append(node["id"])
                event(p, "node", f"{node['title']} · 탐색 시작 ({len(active) + 1}개 동시) · "
                                 f"작성 {lead.name}, 비판 {node_critic.name}")
                active[asyncio.create_task(prove_node(p, run, req, node, lead, node_critic, crew, context))] = node
            if not active:
                break
            done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                node = active.pop(task)
                if not task.cancelled() and task.exception() is not None:
                    if isinstance(task.exception(), FATAL):
                        raise task.exception()
                    event(p, "node_failed", f"{node['title']} · 탐색 중단: {str(task.exception())[:200]}")
            checkpoint(p)
    finally:
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
    if cases:
        return attempted
    if p.get("plans"):
        remember_plans(p)
    if not attempted:
        p["status"] = project_status(p)
        event(p, "waiting", "미검증 명제를 고정하거나 선행 보조정리를 먼저 검증하세요.")
        return
    status = project_status(p)
    by_id = {n["id"]: n for n in p["nodes"]}
    unfinished = [i for i in attempted if by_id[i]["status"] != "verified"]
    p["status"] = "blocked" if unfinished and status not in ("verified", "conditionally_verified") else status


async def research_body(p, run, req):
    clients, writer, critic, context = seats_and_context(p, req)
    if goal_of(p) is None:
        await plan_phase(p, run, req, clients, writer, critic, context)
    else:
        await proof_phase(p, run, req, clients, writer, critic, context)


async def execute(project_id, req, manual=None, kind="research"):
    p = storage.get_project(project_id)
    run = p["runs"][-1]
    try:
        async with asyncio.timeout(req.max_seconds):
            if kind in ("explore", "research") and req.survey_first and not p.get("literature"):
                # Every study starts from the literature: map what is known before planning
                # or picking cases. At most half the run's time, so the study itself still runs;
                # a failed survey is recorded, not retried by every later run.
                event(p, "survey", "아직 문헌 조사를 하지 않아 문헌 조사부터 시작합니다.")
                survey_req = SurveyRequest(model=req.writer, max_seconds=max(60, min(3600, req.max_seconds // 2)),
                                           reader_model=models.cheap_reader(req.writer))
                try:
                    async with asyncio.timeout(survey_req.max_seconds):
                        await survey.run_survey(p, run, survey_req)
                except Exception as exc:
                    if isinstance(exc, ValueError):
                        # nothing to read (no papers, unusable output): recorded so later runs
                        # do not pay again; a provider error (quota, network) is retried next run
                        p.setdefault("literature", {"status": "failed", "error": str(exc)[:300],
                                                    "created_at": time.time()})
                    event(p, "survey", f"문헌 조사를 마치지 못했습니다: {str(exc)[:200]} · 조사 없이 계속합니다.")
                checkpoint(p)
            if kind == "survey":
                await survey.run_survey(p, run, req)
                p["status"] = project_status(p)
            elif kind == "explore":
                await explore.run_round(p, run, req)
            elif kind == "explain":
                await proof_explainer.explain(p, run, req)
                p["status"] = project_status(p)
            elif manual:
                node = next(n for n in p["nodes"] if n["id"] == manual["target"])
                await verify_attempt(p, node, manual["proof"])
                p["status"] = project_status(p)
            else:
                await research_body(p, run, req)
        if kind in ("research", "manual"):
            # The goal passed Lean in this run: read the proof back for the researcher,
            # on its own time limit; it never changes the verdict.
            await proof_explainer.after_run(p, run, req)
        run["status"] = "completed"
    except asyncio.CancelledError:
        p["status"] = "interrupted"
        run["status"] = "interrupted"
        event(p, "interrupted", "실행을 중단했습니다. 완료된 작업은 보존됩니다.")
    except BudgetExhausted as exc:
        p["status"] = project_status(p)
        run["status"] = "budget"
        event(p, "budget", f"{exc} 완료된 작업은 보존되며, 한도를 올려 이어서 실행할 수 있습니다.")
    except TimeoutError:
        # an explanation run never touches the proofs, so it cannot block the project
        p["status"] = project_status(p) if kind == "explain" else "blocked"
        run["status"] = "timeout"
        event(p, "timeout", "실행 시간 예산을 소진했습니다. 저장된 실패 이력으로 재개할 수 있습니다.")
    except Exception as exc:
        p["status"] = project_status(p) if kind == "explain" else "blocked"
        run["status"] = "failed"
        event(p, "error", str(exc))
    finally:
        run["finished_at"] = time.time()
        run["elapsed_seconds"] = round(run["finished_at"] - run["started_at"], 2)
        run["reported_tokens"] = sum(c.get("used_tokens") or 0 for c in run["calls"])
        # List-price estimate (pricing.PRICES); None when any model used has no listed price.
        run["estimated_cost_usd"] = pricing.cost_of(run_usage(run))
        checkpoint(p)
        TASKS.pop(project_id, None)


def launch(p, req, manual=None, kind=None):
    """req is a RunRequest, a SurveyRequest with kind="survey", or an ExplainRequest
    with kind="explain"."""
    if p["id"] in TASKS or p["status"] == "running":
        raise ValueError("이미 실행 중인 프로젝트입니다.")
    kind = kind or ("manual" if manual else "research")
    p["status"] = "running"
    p["runs"].append({"id": uuid.uuid4().hex, "started_at": time.time(), "status": "running",
                      "config": req.model_dump(), "calls": [], "kind": kind})
    checkpoint(p)
    TASKS[p["id"]] = asyncio.create_task(execute(p["id"], req, manual, kind))
    return p
