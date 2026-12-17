"""Sketch-then-fill proof search.

A strong model writes the proof as mathematics first (an informal proof) and as
a Lean skeleton second: every hard step is a `have` whose proof is a hole, a
line containing only `sorry`. Lean checks that the skeleton is sound modulo its
holes and reports each hole's exact goal. Holes are then closed independently
and concurrently, cheapest first:

  1. automation   tactics that closed similar goals before (experience), then fixed
                  ones (simp, linarith, exact?, ...), sent straight to the hole's proof
                  state on a held REPL worker: milliseconds each, no model call
  2. local prover a free open prover on this machine (when configured), on the goal as a theorem
  3. fill model   a cheaper model writes tactics for that one goal, with Lean errors fed back
  4. split        the planner breaks a stubborn goal into a sub-sketch (recursively, MAX_DEPTH)

Several sketches run at once (the run's search width), each from a different
strategy and seat; the first one with every hole closed is assembled and sent
through the ordinary verification, and its success stops the others. A hole
that cannot be closed kills its sketch, so no budget is spent finishing a
skeleton that cannot be completed. Closers, dead ends and the node's outcome are
written to experience memory for later searches. Nothing here can mark a node verified: only
proof_orchestrator.verify_attempt on the fully assembled proof can.
"""
import asyncio
import json
import re
import textwrap
import uuid
from collections import Counter
from dataclasses import dataclass, field

import experience
import lean_repl
import lean_runner
import local_prover
import models
import proof_orchestrator as po
import theorem_retrieval
from llm_json import decode_json

AUTOMATION = ("rfl", "norm_num", "simp", "ring", "omega", "linarith", "positivity", "nlinarith",
              "simp_all", "field_simp", "aesop", "tauto", "decide", "exact?")
MAX_DEPTH = 2          # how many times a hole may be split into sub-holes
SKETCH_TRIES = 3       # sketch attempts per search path, Lean errors fed back
SPLIT_TRIES = 2
HOLE_CALLS = 12       # model calls one sketch may spend on its holes before it is given up
FILL_TRIES = 2        # fill calls per hole: holes of completed sketches closed within 2 (DSU2 log);
                      # a third try only ever fed skeletons that failed anyway
FALLBACK_EFFORT = "medium"   # other families filling a hole the fill model left open
CHECK_SECONDS = 120     # one sketch check on the worker (the final proof gets lean_runner.CHECK_SECONDS)
TACTIC_SECONDS = 20    # one automation tactic on a proof state (exact? is the slow one)
LEARNED = 4            # closers of similar goals tried before the fixed automation
TRY_THIS = re.compile(r"^Try this: (exact .+)$", re.S)

RULES = ("Lean 4.19.0 with Mathlib. One tactic per line, allowed tactics only: "
         + ", ".join(sorted(lean_runner.TACTICS)) + ". `t1 <;> t2` is allowed between allowed tactics. No comments, strings, other semicolons, @, #, backticks, "
         "tactic quotations, axioms, definitions or commands. calc steps: each `_ rel := by` with tactics on the "
         "following indented lines. Use only names that exist in Mathlib.")
SKETCH_SYSTEM = f'''You are a research mathematician planning a formal proof. First prove the statement
in mathematics, then write a Lean proof sketch that follows that proof.
Return ONLY JSON {{"informal":"complete rigorous proof in Korean, step by step",
"sketch":"by\\n  ..."}}. The sketch proves the EXACT fixed statement. Every step that is not
immediate is a `have name : claim := by` whose next line contains ONLY `sorry`, indented deeper:
that is a hole. Use 1 to 8 holes. Each hole must be true in its context and much easier than the
theorem. Everything outside the holes must be complete. `sorry` may appear nowhere else.
{RULES}
Follow the given strategy. Use the verified dependencies and cited assumptions given. Do not change the
statement. Do not claim an open problem solved.'''
FILL_SYSTEM = f'''You close ONE hole in a Lean proof sketch. You get the hole's exact goal (local context,
then ⊢ target), the sketch with the hole marked ⟪HOLE⟫, the informal proof, Mathlib declarations that may
help, and earlier failed attempts with Lean's errors. Return ONLY JSON
{{"tactics":"tactic lines that close exactly this goal, indentation relative to column 0",
"explanation":"brief Korean"}}. Never use sorry. Do not repeat a failed attempt.
{RULES}'''
SPLIT_SYSTEM = f'''A hole in a Lean proof sketch resisted direct proof. Break its goal into easier steps.
Return ONLY JSON {{"informal":"Korean: how the goal follows from the easier steps",
"tactics":"tactic lines (indentation relative to column 0) that close the goal, where each step that
is not immediate is `have name : claim := by` followed by a line containing ONLY `sorry`, indented
deeper; 1 to 5 holes"}}. Each new claim must be true in the goal's context and strictly easier.
{RULES}'''


@dataclass(eq=False)
class Hole:
    indent: int
    depth: int
    parent: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    goal: str = ""
    fill: list | None = None   # tactic lines that close it
    sub: list | None = None    # a sub-sketch template that replaced it
    status: str = "open"       # open | closed | split | failed
    by: str = ""
    tries: int = 0


def parse(text, depth=0, parent=None):
    """A sketch as a template: its lines, with each hole line replaced by a Hole."""
    template = []
    for line in text.split("\n"):
        if lean_runner.HOLE_LINE.fullmatch(line):
            template.append(Hole(len(line) - len(line.lstrip()), depth, parent))
        elif re.search(r"\bsorry\b", line):
            raise ValueError("sorry는 그 줄에 단독으로 쓰는 빈칸으로만 허용됩니다.")
        else:
            template.append(line.rstrip())
    return template


def render(template, extra=0, override=None):
    """(lines, open holes in source order). override maps a hole to ("fill", lines)
    or ("sub", template) for a candidate, without touching the shared template."""
    lines, open_ = [], []
    for item in template:
        if isinstance(item, str):
            lines.append(" " * extra + item if item.strip() else "")
            continue
        pad = extra + item.indent
        kind, value = (override or {}).get(item, (None, None))
        if kind == "fill" or (kind is None and item.fill is not None):
            lines += [" " * pad + l if l.strip() else "" for l in (value if kind else item.fill)]
        elif kind == "sub" or (kind is None and item.sub is not None):
            sub_lines, sub_open = render(value if kind else item.sub, pad, override)
            lines += sub_lines
            open_ += sub_open
        else:
            lines.append(" " * pad + "sorry")
            open_.append(item)
    return lines, open_


def all_holes(template):
    out = []
    for item in template:
        if isinstance(item, Hole):
            out.append(item)
            if item.sub is not None:
                out += all_holes(item.sub)
    return out


def block(text):
    """Model-written tactic lines, dedented; validated as a tactic block."""
    lines = [l.rstrip() for l in textwrap.dedent(text.strip("\n")).split("\n")]
    if not any(l.strip() for l in lines):
        raise ValueError("빈 tactic 블록입니다.")
    return lines


def check_block(lines, holes=False):
    lean_runner.validate_fragment(lean_runner.by_block(lines), proof=True, holes=holes)


def parse_sketch(output):
    data = decode_json(output)
    if not isinstance(data, dict) or not isinstance(data.get("sketch"), str):
        raise ValueError('Return {"informal": ..., "sketch": "by\\n  ..."}')
    sketch = data["sketch"].strip()
    lean_runner.validate_fragment(sketch, proof=True, holes=True)
    parse(sketch)
    return str(data.get("informal", "")), sketch


def parse_tactics(holes):
    def parse_(output):
        data = decode_json(output)
        if not isinstance(data, dict) or not isinstance(data.get("tactics"), str):
            raise ValueError('Return {"tactics": "...", ...}')
        lines = block(data["tactics"])
        check_block(lines, holes=holes)
        if not holes:
            parse("\n".join(lines))
        return lines, str(data.get("informal") or data.get("explanation") or "")
    return parse_


async def _gather_holes(*coroutines):
    """Keep child holes owned until completion, including on error/cancellation."""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Sketch:
    """One search path: a sketch and the work of closing its holes."""

    def __init__(self, search, index, writer, strategy):
        self.s, self.index, self.writer, self.strategy = search, index, writer, strategy
        self.template, self.informal = None, ""
        self.dead = asyncio.Event()
        self.calls = 0    # model calls spent on holes (fills and splits)
        self.hints = {}   # hole id -> Mathlib hints for its goal (the goal never changes)
        self.record = {"id": uuid.uuid4().hex[:8], "model": writer.model_id, "strategy": strategy,
                       "informal": "", "sketch": "", "status": "sketching", "holes": []}
        search.node.setdefault("sketches", []).append(self.record)

    @property
    def halted(self):
        return self.s.stop.is_set() or self.dead.is_set()

    def save(self):
        if self.template is not None:
            self.record["holes"] = [{"id": h.id, "parent": h.parent, "depth": h.depth, "goal": h.goal,
                                     "status": h.status, "by": h.by, "tries": h.tries,
                                     "fill": "\n".join(h.fill) if h.fill else None} for h in all_holes(self.template)]
            self.record["current"] = "\n".join(render(self.template)[0])
        po.checkpoint(self.s.p)

    async def compile(self, override=None, worker=None):
        """Lean's verdict on the current sketch (with a candidate applied): errors,
        the REPL response, and the holes still open, in the order of its sorries.
        On a held worker when given (its proof states stay usable afterwards)."""
        lines, open_ = render(self.template, 0, override)
        source = lean_runner.source_for(self.s.node["statement"], "\n".join(lines), self.s.deps, holes=True)
        if worker is not None:
            response = await worker.check(lean_repl.body_of(source), CHECK_SECONDS)
        else:
            response = await lean_repl.respond(source, CHECK_SECONDS)
        errors = [m for m in response.get("messages") or [] if m.get("severity") == "error"]
        sound = not errors and len(response.get("sorries") or []) == len(open_)
        return sound, response, open_

    def adopt_goals(self, response, open_):
        for hole, sorry in zip(open_, response.get("sorries") or []):
            hole.goal = sorry.get("goal", "")

    @staticmethod
    def lean_text(response):
        return lean_repl.to_text(response, line_offset=1)[1][-4000:]

    async def write(self):
        """The planner's informal proof and a sketch that Lean accepts modulo holes."""
        payload = {**po.brief(self.s.p, ("problem", "assumptions")),
                   "fixed_statement": self.s.node["statement"], "strategy": self.strategy,
                   "review": self.s.review, **self.s.context,
                   "reformulations": [{k: v[k] for k in ("field", "restatement", "key_tools")}
                                      for v in self.s.p.get("reformulations") or []]}
        past = experience.statement_context(self.s.node["statement"])
        if past:
            payload["experience_on_similar_statements"] = past
        feedback = []
        for _ in range(SKETCH_TRIES):
            if self.halted:
                return False
            prompt = json.dumps(payload | ({"rejected_sketches": feedback} if feedback else {}), ensure_ascii=False)
            try:
                self.informal, sketch = await po.structured_call(self.s.p, self.s.run, self.writer,
                                                                 "증명 스케치", SKETCH_SYSTEM, prompt, parse_sketch)
            except Exception as exc:
                # An empty or unreadable answer, or a provider error, is one failed try
                # of this path, never the end of the node (budget and cancel still are).
                feedback.append({"sketch": "", "lean": f"응답 오류: {str(exc)[:300]}"})
                continue
            self.template = parse(sketch)
            self.record.update(informal=self.informal, sketch=sketch)
            try:
                sound, response, open_ = await self.compile()
            except TimeoutError:
                feedback.append({"sketch": sketch, "lean": "Lean 검사 시간 초과"})
                continue
            if sound:
                self.adopt_goals(response, open_)
                po.event(self.s.p, "sketch", f"{self.s.node['title']} · 스케치 {self.index + 1} · 빈칸 {len(open_)}개")
                return True
            feedback.append({"sketch": sketch, "lean": self.lean_text(response)})
        self.record["status"] = "invalid"
        return False

    async def try_candidate(self, hole, override, worker=None):
        try:
            return await self.compile(override=override, worker=worker)
        except TimeoutError:
            if worker is not None:
                raise  # the held worker is retired; the caller moves on
            return False, {"messages": [{"severity": "error", "data": "Lean 검사 시간 초과"}]}, []
        except ValueError as exc:  # the assembled text broke the fragment policy
            return False, {"messages": [{"severity": "error", "data": str(exc)}]}, []

    def candidates(self, hole):
        """Automation for this goal: tactic blocks that closed similar goals (learned
        from experience, still checked by Lean here), then the fixed tactics, the
        ones that most often closed similar goals first; exact? (slow) always last."""
        found = [lines for _, lines in experience.closers(hole.goal, limit=40)]
        learned = []
        for lines in found[:LEARNED * 2]:
            if lines not in learned and not (len(lines) == 1 and lines[0] in AUTOMATION):
                try:
                    check_block(lines)
                except ValueError:
                    continue
                learned.append(lines)
        wins = Counter(lines[0] for lines in found if len(lines) == 1)
        fixed = sorted((t for t in AUTOMATION if t != "exact?"), key=lambda t: -wins[t])
        return learned[:LEARNED] + [[t] for t in fixed] + ([["exact?"]] if "exact?" in AUTOMATION else [])

    @staticmethod
    def answer(lines, messages):
        """What to put in the hole once these lines closed it: exact? leaves its answer."""
        if lines != ["exact?"]:
            return lines
        found = next((m for m in (TRY_THIS.match(x.get("data", "")) for x in messages) if m), None)
        return [found.group(1)] if found else None

    async def automate(self, hole):
        """Try each candidate on the hole's proof state (milliseconds each, on one held
        worker), then confirm the winner by compiling the sketch with it filled in on
        that same worker. A tactic that times out retires the worker: the rest go on
        in a fresh one. Only when no proof state can be had (no workers, or a REPL
        that reports none) is each candidate compiled instead."""
        queue = self.candidates(hole)
        while queue and not self.halted:
            try:
                async with lean_repl.session() as worker:
                    sound, response, open_ = await self.compile(worker=worker)
                    if not sound or hole not in open_:
                        return None   # nothing a candidate could fix
                    state = response["sorries"][open_.index(hole)].get("proofState")
                    if state is None:
                        break
                    while queue:
                        if self.halted:
                            return None
                        lines = queue.pop(0)
                        if any(l[:1].isspace() for l in lines):  # nested block: not runnable line by line
                            if (await self.try_candidate(hole, {hole: ("fill", lines)}, worker))[0]:
                                return lines
                            continue
                        result = await worker.tactic(state, lines, TACTIC_SECONDS)
                        final = self.answer(lines, result["messages"]) if result["closed"] else None
                        if final and (await self.try_candidate(hole, {hole: ("fill", final)}, worker))[0]:
                            return final
                    return None
            except TimeoutError:
                continue
            except lean_repl.Unavailable:
                break
        return await self.automate_by_compiling(hole, queue)

    async def automate_by_compiling(self, hole, queue):
        for lines in queue:
            if self.halted:
                return None
            sound, response, _ = await self.try_candidate(hole, {hole: ("fill", lines)})
            final = self.answer(lines, response.get("messages") or []) if sound else None
            if final == lines:
                return lines
            if final and (await self.try_candidate(hole, {hole: ("fill", final)}))[0]:
                return final
        return None

    async def local(self, hole):
        """The local prover proves the hole's goal as a closed statement; its proof
        fills the hole after `revert`, which turns the hole's context back into that
        statement. Each candidate is checked like any other."""
        parsed = local_prover.parse_goal(hole.goal) if hole.goal else None
        if parsed is None or not self.s.req.local_prover or not local_prover.available() or self.halted:
            return None
        statement, names = parsed
        try:
            candidates = await local_prover.sample(statement)
        except Exception as exc:
            po.event(self.s.p, "local_prover", f"로컬 증명 모델을 쓸 수 없습니다: {str(exc)[:200]}")
            return None
        for proof in candidates:
            lines = ([f"revert {' '.join(names)}"] if names else []) + proof.split("\n")
            try:
                check_block(lines)
            except ValueError:
                continue   # outside Council's fragment policy
            if self.halted:
                return None
            if (await self.try_candidate(hole, {hole: ("fill", lines)}))[0]:
                return lines
        return None

    async def hole_payload(self, hole, history):
        if hole.id not in self.hints:
            found = await asyncio.to_thread(theorem_retrieval.search, hole.goal, limit=8, include_projects=False)
            self.hints[hole.id] = {
                "mathlib_hints": [{"name": h["name"], "declaration": h["declaration"][:300]} for h in found["theorems"]],
                **experience.hole_context(hole.goal)}
        marked = "\n".join(render(self.template, 0, {hole: ("fill", ["⟪HOLE⟫"])})[0])
        return {"goal": hole.goal, "sketch": marked, "informal_proof": self.informal,
                "fixed_statement": self.s.node["statement"], **self.s.context,
                **self.hints[hole.id], "failed_attempts": history[-4:]}

    async def attempt(self, hole, history, tries, role, system, parser, client_for, override_for):
        """Ask models for a candidate up to `tries` times; the first one Lean accepts
        wins. Returns (client, accepted candidate) or None; failures feed history."""
        for i in range(tries):
            if self.halted:
                return None
            if self.calls >= HOLE_CALLS:
                # Repeated failure on the same skeleton: give it up and leave the budget
                # to other skeletons, other cases and the pattern reading.
                po.event(self.s.p, "sketch", f"{self.s.node['title']} · 스케치 {self.record['id']}: 빈칸에 모델 호출 "
                                             f"{HOLE_CALLS}번을 써서 이 뼈대를 접습니다.")
                self.dead.set()
                return None
            self.calls += 1
            client = client_for(i)
            try:
                lines, _ = await po.structured_call(
                    self.s.p, self.s.run, client, f"{role} · {hole.id}", system,
                    json.dumps(await self.hole_payload(hole, history), ensure_ascii=False), parser)
            except Exception as exc:
                history.append({"tactics": "", "lean": f"응답 오류: {str(exc)[:300]}"})
                continue
            override = override_for(lines)
            sound, response, open_ = await self.try_candidate(hole, override)
            if sound:
                self.adopt_goals(response, open_)
                return client, override[hole][1]
            history.append({"tactics": "\n".join(lines), "lean": self.lean_text(response)})
        return None

    async def fill(self, hole, history):
        def client_for(i):
            hole.tries += 1
            return self.s.fillers[(i + self.index) % len(self.s.fillers)]
        return await self.attempt(hole, history, min(FILL_TRIES, self.s.req.max_attempts), "빈칸 채우기", FILL_SYSTEM, parse_tactics(False),
                                  client_for, lambda lines: {hole: ("fill", lines)})

    async def split(self, hole, history):
        return await self.attempt(hole, history, SPLIT_TRIES, "빈칸 분해", SPLIT_SYSTEM, parse_tactics(True),
                                  lambda _: self.writer,
                                  lambda lines: {hole: ("sub", parse("\n".join(lines), hole.depth + 1, hole.id))})

    def close(self, hole, lines, by, source):
        hole.fill, hole.status, hole.by = lines, "closed", by
        self.learn(hole, source)
        self.save()
        return True

    async def solve(self, hole):
        """Close one hole: automation, the local prover, the fill model, then a split."""
        if lines := await self.automate(hole):
            return self.close(hole, lines, f"automation:{lines[0]}", "automation")
        if lines := await self.local(hole):
            return self.close(hole, lines, f"local:{local_prover.name()}", "local")
        history = []
        if found := await self.fill(hole, history):
            return self.close(hole, found[1], f"model:{found[0].name}", found[0].model_id)
        if hole.depth < MAX_DEPTH and not self.halted:
            found = await self.split(hole, history)
            if found:
                sub = found[1]
                hole.sub, hole.status, hole.by = sub, "split", f"split:{found[0].name}"
                self.save()
                children = [h for h in sub if isinstance(h, Hole)]
                if all(await _gather_holes(*(self.solve(c) for c in children))):
                    hole.status = "closed"
                    self.save()
                    return True
                return False
        hole.status = "failed"
        if hole.goal and history and not self.halted:
            experience.record("dead_end", hole.goal, {"goal": hole.goal, "attempts": history[-3:]},
                              project_id=self.s.p["id"])
        self.dead.set()  # this skeleton cannot be completed; stop its other holes
        self.save()
        return False

    def learn(self, hole, source):
        if hole.goal:
            experience.record("closer", hole.goal, {"goal": hole.goal, "tactics": hole.fill, "by": source},
                              project_id=self.s.p["id"])

    async def run(self):
        try:
            if not await self.write():
                return
            self.record["status"] = "filling"
            self.save()
            holes = render(self.template)[1]
            if holes and not all(await _gather_holes(*(self.solve(h) for h in holes))):
                self.record["status"] = "stopped" if self.s.stop.is_set() else "failed"
                return
            if self.s.stop.is_set():
                self.record["status"] = "stopped"
                return
            proof = "\n".join(render(self.template)[0])
            self.record.update(status="assembled", proof=proof)
            result = await po.verify_attempt(self.s.p, self.s.node, proof, model=self.writer.model_id,
                                             explanation=self.informal,
                                             search_context={"engine": "sketch", "sketch": self.record["id"]})
            self.record["status"] = "complete" if result["status"] == "verified" else "failed"
            if result["status"] == "verified":
                self.s.stop.set()
        except asyncio.CancelledError:
            self.record["status"] = "stopped"
            raise
        except Exception:
            self.record["status"] = "failed"
            raise
        finally:
            self.save()


def summary(records):
    """A node's search, as later readers need it: the best sketch (complete, else the
    one with most holes closed), its strategy and informal proof, and the goals it
    stuck on. None when no sketch was written."""
    records = [r for r in records if r.get("sketch")]
    best = next((r for r in records if r["status"] == "complete"), None) \
        or max(records, key=lambda r: sum(h["status"] == "closed" for h in r["holes"]), default=None)
    if best is None:
        return None
    return {"strategy": best.get("strategy") or "", "informal": (best.get("informal") or "")[:1500],
            "stuck_on": [h["goal"][-400:] for h in best["holes"] if h["status"] == "failed"][:3]}


def remember(p, node, sketches):
    """The node's search outcome, for sketches of similar statements later."""
    found = summary([k.record for k in sketches])
    if found:
        experience.record("node", node["statement"], {"statement": node["statement"],
                                                      "verified": node["status"] == "verified", **found},
                          project_id=p["id"])


class Search:
    def __init__(self, p, run, node, fillers, review, req):
        self.p, self.run, self.node, self.review, self.req, self.fillers = p, run, node, review, req, fillers
        self.deps = po.dependencies(p, node)
        self.context = po.dependency_context(p, node)
        self.stop = asyncio.Event()


def fill_clients(req, writers):
    """The fill model first, then each other family once: a hole one family keeps
    failing goes to another, which errs differently. A fallback family fills at
    FALLBACK_EFFORT, not at its seat's proof-writing effort (a high-effort GPT fill
    cost 3.6x a Gemini one for the same short tactic block)."""
    configured = models.reader_client(req.fill_model, req.fill_effort) if req.fill_model else None
    fillers = [configured] if configured and not configured.is_mock else []
    for w in writers:
        if any(f.model_id == w.model_id for f in fillers):
            continue
        real = isinstance(w, models.ModelClient) and not w.is_mock
        fillers.append(models.ModelClient(w.model_id, api_model=w.api_model(), effort=FALLBACK_EFFORT) if real else w)
    return fillers


async def search(p, run, node, writers, req, *, review, strategies):
    """Sketch-then-fill over req.chains parallel sketches. Raises lean_repl.Unavailable
    when no persistent worker can run (the caller then uses whole-proof search)."""
    fillers = fill_clients(req, writers)
    s = Search(p, run, node, fillers, review, req)
    paths = max(1, req.chains)
    po.event(p, "search", f"{node['title']} · 스케치 후 채우기 · 경로 {paths}개 · 채우기 모델 "
                          + ", ".join(dict.fromkeys(f.name for f in fillers)))
    sketches = [Sketch(s, i, writers[i % len(writers)], strategies[i % len(strategies)] if strategies else None)
                for i in range(paths)]
    outcomes = po.gathered(await asyncio.gather(*(k.run() for k in sketches), return_exceptions=True))
    # No worker means no search, unless another path already finished the node.
    if node["status"] != "verified":
        for outcome in outcomes:
            if isinstance(outcome, lean_repl.Unavailable):
                raise outcome
    remember(p, node, sketches)
    po.settle_paths(p, node, outcomes, "스케치 경로")
