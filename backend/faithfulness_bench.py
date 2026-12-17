"""Does a natural-language proof say what the Lean proof says? A side-by-side benchmark.

The Lean proof is the original and the natural-language text is its translation.
The Lean side is cut into units mechanically (hypotheses, conclusion conjuncts,
`have` steps, case splits, cited lemmas, numeric constants); the text is cut into
numbered sentences. Four measures follow:

  omission       Lean units the text never states                       (lower is better)
  meaning same   of the units it states, how many say the same          (higher is better)
  meaning wrong  of the units it states, how many say something else    (lower is better)
  constants      numeric constants of the Lean statements found in the text (no judge)

The text is read as a translation of the Lean proof, so claims the text adds are
not measured. Constants and the unit list need no model. Pairing units with
sentences and the meaning labels come from a judge model (one call per Lean
node); --calibration exports a random sample for people to label, and
--score-calibration reports how often the judge agrees with them.

  free, mechanical part only:   python faithfulness_bench.py --project ID --nl paper.pdf
  with the judge (SPENDS API):  python faithfulness_bench.py --project ID --nl paper.pdf --spend
  Council's own explanations:   python faithfulness_bench.py --project ID --nl explanations --spend
  a set of pairs:               python faithfulness_bench.py --pairs pairs.json --spend
  agreement with people:        python faithfulness_bench.py --score-calibration labeled.csv

pairs.json: [{"id", "title"?, "statement", "proof", "nl", "depends_on"?}]
"""
import argparse
import asyncio
import csv
import json
import random
import re
import sqlite3
import sys
import time
import unicodedata
from fractions import Fraction
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from llm_json import decode_json

RELATIONS = ("same", "minor", "wrong", "absent")
MAX_SENTENCE = 600
CONCURRENCY = 4
QUANTIFIERS = ("∀", "∃", "fun ", "λ")

# ---------------------------------------------------------------- Lean side


def _scan(text):
    """Yield (index, char, depth) with depth counting (), [], {}, ⟨⟩."""
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{⟨":
            depth += 1
        elif ch in ")]}⟩":
            depth -= 1
        yield i, ch, depth


def split_top(text, sep):
    """Split at depth-0 occurrences of sep."""
    parts, start = [], 0
    for i, ch, depth in _scan(text):
        if depth == 0 and text.startswith(sep, i) and i >= start:
            parts.append(text[start:i])
            start = i + len(sep)
    parts.append(text[start:])
    return [p.strip() for p in parts]


def _top_comma(text):
    for i, ch, depth in _scan(text):
        if depth == 0 and ch == ",":
            return i
    return -1


def strip_parens(text):
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth_zero_inside = any(d == 0 for i, ch, d in _scan(text) if 0 < i < len(text) - 1)
        if depth_zero_inside:
            break
        text = text[1:-1].strip()
    return text


def statement_parts(statement):
    """(hypotheses, conclusion conjuncts) of `∀ binders, H₁ → … → C₁ ∧ C₂`.
    A part that opens its own quantifier ends the splitting: the rest belongs to it."""
    body = " ".join(statement.split())
    while body.startswith("∀"):
        comma = _top_comma(body)
        if comma < 0:
            break
        body = body[comma + 1:].strip()
    segments = split_top(body, "→")
    hyps, rest = [], segments
    for k, seg in enumerate(segments[:-1]):
        if seg.startswith(QUANTIFIERS) or _top_comma(seg) >= 0:
            rest = segments[k:]
            break
        hyps.append(strip_parens(seg))
    else:
        rest = segments[-1:]
    conclusion = " → ".join(rest)
    conjuncts = []
    for part in split_top(conclusion, "∧"):
        if conjuncts and (conjuncts[-1].startswith(QUANTIFIERS)):
            conjuncts[-1] += " ∧ " + part
        else:
            conjuncts.append(part)
    return hyps, [strip_parens(c) for c in conjuncts if c]


HAVE = re.compile(r"^\s*(?:·\s*)?(have|obtain)\b(.*)$")
CASES = re.compile(r"^\s*(?:·\s*)?(by_cases|rcases|cases|induction|interval_cases|match|obtain)\b(.*)$")


def _have_type(rest):
    """The type in `have name (binders) : TYPE := …`; None for `have := …` or `have name := …`."""
    colon = None
    for i, ch, depth in _scan(rest):
        if depth == 0 and ch == ":" and not rest.startswith(":=", i):
            colon = i
            break
        if depth == 0 and rest.startswith(":=", i):
            return None
    if colon is None:
        return None
    tail = rest[colon + 1:]
    end = len(tail)
    for i, ch, depth in _scan(tail):
        if depth == 0 and tail.startswith(":=", i):
            end = i
            break
    typ = tail[:end].strip()
    return typ or None


def _is_split(kind, rest):
    if kind in ("by_cases", "induction", "interval_cases", "match"):
        return True
    if kind == "cases":
        return True
    # rcases/obtain only split when the pattern has a top-level alternative
    pattern = rest.split(" with ", 1)[1] if " with " in rest else (rest.split(":=", 1)[0] if kind == "obtain" else "")
    return any(ch == "|" and depth <= 1 for i, ch, depth in _scan(pattern))


def lean_units(node):
    """The units a faithful translation must carry, in proof order."""
    hyps, concl = statement_parts(node["statement"])
    units = [{"kind": "hypothesis", "lean": h, "line": 0} for h in hyps]
    units += [{"kind": "conclusion", "lean": c, "line": 0} for c in concl]
    proof = node.get("proof") or ""
    for n, line in enumerate(proof.splitlines(), 1):
        m = CASES.match(line)
        if m and _is_split(m.group(1), m.group(2)):
            units.append({"kind": "case", "lean": line.strip(), "line": n})
            continue
        m = HAVE.match(line)
        if m:
            typ = _have_type(m.group(2))
            if typ:
                units.append({"kind": "have", "lean": typ, "line": n})
    deps = node.get("depends_on") or []
    cited = [d for d in deps if re.search(rf"\b{re.escape(d)}\b", proof)] or (deps if proof else [])
    first = {d: next((n for n, l in enumerate(proof.splitlines(), 1) if d in l), 0) for d in cited}
    units += [{"kind": "cites", "lean": d, "line": first[d]} for d in cited]
    units.sort(key=lambda u: (u["line"], 0 if u["kind"] in ("hypothesis", "conclusion") else 1))
    for k, u in enumerate(units, 1):
        u["id"] = f"U{k}"
    return units


# A number ends before a letter or digit, or before a dot only when a digit follows
# (a decimal); a sentence's closing dot does not glue to it.
FRACTION = re.compile(r"(?<![\w.])(\d+)\s*/\s*(\d+)(?!\w|\.\d)")
DECIMAL = re.compile(r"(?<![\w.])(\d+\.\d+)(?!\w|\.\d)")
INTEGER = re.compile(r"(?<![\w.])(\d+)(?!\w|\.\d)")


def numbers(text):
    """[(value, as written)]: fractions a/b, decimals, integers. In `x ^ 4 / 24` or
    `2 * 3 / 4` the digits before the slash belong to a power or product, so that
    pair is not read as a fraction (its numbers still count as integers)."""
    out, taken = [], []
    for m in FRACTION.finditer(text):
        before = text[:m.start()].rstrip()[-1:]
        after = text[m.end():].lstrip()[:1]
        if before in ("^", "*", "/", "·") or after == "^" or not int(m.group(2)):
            continue
        out.append((Fraction(int(m.group(1)), int(m.group(2))), f"{m.group(1)}/{m.group(2)}"))
        taken.append((m.start(), m.end()))
    rest = list(text)
    for a, b in taken:
        rest[a:b] = " " * (b - a)
    rest = "".join(rest)
    for m in DECIMAL.finditer(rest):
        out.append((Fraction(m.group(1)), m.group(1)))
    rest = DECIMAL.sub(lambda m: " " * len(m.group(0)), rest)
    out += [(Fraction(int(x)), x) for x in INTEGER.findall(rest)]
    return out


def lean_constants(node, units=None):
    """{"statement": {...}, "proof": {...}}: numeric constants of the theorem and of
    the proof's `have` steps and case conditions (fractions, decimals, integers of 3
    or more; 0, 1, 2 are everywhere). A statement constant the text lacks is a
    meaning problem; a proof constant it lacks may only mean the text took another
    numeric route to the same step."""
    units = units if units is not None else lean_units(node)
    found = {"statement": {}, "proof": {}}
    for u in units:
        if u["kind"] == "cites":
            continue
        where = "statement" if u["kind"] in ("hypothesis", "conclusion") else "proof"
        for value, shown in numbers(u["lean"]):
            if value.denominator != 1 or value >= 3:
                found[where].setdefault(value, shown)
    for value in found["statement"]:
        found["proof"].pop(value, None)
    return found


# ---------------------------------------------------------------- text side


def normalize(text):
    """NFKC turns PDF math italics (𝑞, 𝛿) into plain letters; LaTeX fractions become a/b."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\\[dt]?frac\s*\{\s*(\d+)\s*\}\s*\{\s*(\d+)\s*\}", r"\1/\2", text)
    return text


def text_numbers(text):
    return {value for value, _ in numbers(normalize(text))}


def read_text(path):
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    return path.read_text()


SENTENCE_END = re.compile(r"(?<=[.!?。])\s+(?=\S)|\n\s*\n|\n(?=\s*(?:[-*•]|#{1,6}\s|\d+\.\s))")


def sentences(text):
    """Numbered sentences. PDF line breaks inside a sentence are joined first."""
    text = normalize(text).replace("\r", "")
    out = []
    for block in SENTENCE_END.split(text):
        block = " ".join(block.split())
        while len(block) > MAX_SENTENCE:
            cut = block.rfind(" ", 0, MAX_SENTENCE)
            cut = cut if cut > MAX_SENTENCE // 2 else MAX_SENTENCE
            out.append(block[:cut])
            block = block[cut:].strip()
        if len(block) > 1:
            out.append(block)
    return out


# ---------------------------------------------------------------- judge

UNIT_SYSTEM = """You compare a natural-language proof with the Lean 4 proof it claims to explain.
The Lean side is listed as numbered units: hypotheses and conclusion parts of the theorem,
intermediate `have` claims, case splits, and lemmas the proof cites. The text is given as
numbered sentences; it may cover many theorems, so first find the part about this one.

For every unit decide:
- sentences: the numbers of the sentences that state it (empty if none)
- relation:
    same   the text states it with the same mathematical meaning
    minor  stated, but with a difference that does not change what is proved
           (e.g. ≥ for >, a side condition left implicit, a looser constant still sufficient)
    wrong  stated, but the meaning differs in a way that matters (wrong direction, missing
           hypothesis that is needed, wrong constant, wrong quantifier, wrong case condition)
    absent the text never states it
- technical: true when the unit is Lean bookkeeping a human proof would not state
  (casts, nonzero side conditions for division, rewriting the same quantity, membership
  in a range); such a unit counts separately, so do not mark it absent for that reason alone
- note: one short sentence for minor, wrong or absent, else empty

A sentence states a unit only if a reader could check the unit from it. Mentioning the
same symbols is not enough. Return JSON only:
{"units":[{"id":"U1","sentences":[3],"relation":"same","technical":false,"note":""}]}"""

class UnitJudgment(BaseModel):
    id: str
    sentences: list[int] = Field(default_factory=list)
    relation: str
    technical: bool = False
    note: str = ""


class UnitVerdict(BaseModel):
    units: list[UnitJudgment]


def numbered(sents):
    return "\n".join(f"[{k}] {s}" for k, s in enumerate(sents, 1))


def parse_units(units, n_sentences):
    ids = {u["id"] for u in units}

    def parse(output):
        try:
            verdict = UnitVerdict.model_validate(decode_json(output))
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        got = {j.id for j in verdict.units}
        if got != ids:
            raise ValueError(f"judge every unit exactly once; missing {sorted(ids - got)}, unknown {sorted(got - ids)}")
        for j in verdict.units:
            if j.relation not in RELATIONS:
                raise ValueError(f"{j.id}: relation must be one of {RELATIONS}")
            if any(not 1 <= s <= n_sentences for s in j.sentences):
                raise ValueError(f"{j.id}: sentence numbers must be 1..{n_sentences}")
            if j.relation != "absent" and not j.sentences:
                raise ValueError(f"{j.id}: a stated unit needs the sentences that state it")
            if j.relation == "absent":
                j.sentences = []
        return verdict
    return parse


class Spend:
    """Usage of the judge calls, with an optional cap at list prices."""

    def __init__(self, cap=None):
        self.cap, self.usage, self.calls = cap, [], 0

    def cost(self):
        import pricing
        return pricing.cost_of(self.usage)

    def check(self):
        import pricing
        if self.cap is not None and pricing.budget_cost(self.usage) >= self.cap:
            raise RuntimeError(f"비용 한도 US$ {self.cap:.2f}에 도달했습니다.")


async def ask(client, system, prompt, parse, spend):
    """One judge call; a malformed answer goes back once with the error."""
    from models import track_usage

    async def call(text):
        spend.check()
        spend.calls += 1
        with track_usage() as usage:
            try:
                return await client.complete(system, text)
            finally:
                spend.usage.extend(dict(u) for u in usage)

    output = await call(prompt)
    try:
        return parse(output)
    except ValueError as exc:
        retry = (f"{prompt}\n\nYour previous answer:\n{output}\n\nIt was rejected:\n{str(exc)[:2000]}\n"
                 "Return the corrected JSON object only.")
        return parse(await call(retry))


def unit_prompt(node, units, sents):
    listing = "\n".join(f"{u['id']} [{u['kind']}] {u['lean']}" for u in units)
    return (f"Theorem `{node['id']}` — {node.get('title') or ''}\n\nLean statement:\n{node['statement']}\n\n"
            f"Lean proof:\n{node.get('proof') or '(none)'}\n\nUnits to find:\n{listing}\n\n"
            f"Natural-language text:\n{numbered(sents)}")


# ---------------------------------------------------------------- measures


def rate(num, den):
    return None if not den else num / den


def node_measures(units, judgments):
    """Counts and rates for one node. Technical units are reported apart: omitting a
    cast lemma is not omitting a step of the mathematics."""
    by_id = {j["id"]: j for j in judgments}
    core = [u for u in units if not by_id[u["id"]]["technical"]]
    rel = lambda us, r: sum(by_id[u["id"]]["relation"] == r for u in us)  # noqa: E731
    stated = [u for u in core if by_id[u["id"]]["relation"] != "absent"]
    return {
        "units": len(units), "technical": len(units) - len(core), "core": len(core),
        "absent": rel(core, "absent"), "same": rel(core, "same"), "minor": rel(core, "minor"),
        "wrong": rel(core, "wrong"),
        "omission_rate": rate(rel(core, "absent"), len(core)),
        "meaning_same_rate": rate(rel(core, "same"), len(stated)),
        "meaning_wrong_rate": rate(rel(core, "wrong"), len(stated)),
    }


def constants_measure(constants, text):
    present = text_numbers(text)
    out = {}
    for where in ("statement",):
        found = constants[where]
        missing = [shown for value, shown in found.items() if value not in present]
        out.update({f"{where}_constants": len(found), f"{where}_constants_found": len(found) - len(missing),
                    f"{where}_constants_missing": missing})
    return out


def summarize(results):
    keys = ("units", "technical", "core", "absent", "same", "minor", "wrong",
            "statement_constants", "statement_constants_found")
    total = {k: sum(r["measures"].get(k) or 0 for r in results) for k in keys}
    stated = total["core"] - total["absent"]
    return {
        "nodes": len(results), **total,
        "omission_rate": rate(total["absent"], total["core"]),
        "meaning_same_rate": rate(total["same"], stated),
        "meaning_minor_rate": rate(total["minor"], stated),
        "meaning_wrong_rate": rate(total["wrong"], stated),
        "statement_constants_rate": rate(total["statement_constants_found"], total["statement_constants"]),
    }


# ---------------------------------------------------------------- run


def documents_from_project(project, nl, only=None):
    """[(document id, text, nodes)]: one shared document for a file, or each verified
    node's stored explanation as its own document."""
    scope = None if only == {"*"} else (only if only is not None else goal_scope(project))
    nodes = [n for n in project["nodes"] if n.get("status") == "verified" and n.get("proof")
             and (scope is None or n["id"] in scope)]
    if nl == "explanations":
        return [(n["id"], explanation_text(n["explanation"]), [n]) for n in nodes if n.get("explanation")]
    return [(Path(nl).name, read_text(nl), nodes)]


def goal_scope(project):
    """Ids the goal depends on, directly or through other nodes (verified or not):
    the part of the project a proof of the goal speaks about. None if there is no goal."""
    by_id = {n["id"]: n for n in project["nodes"]}
    goal = by_id.get("goal") or next((n for n in project["nodes"] if n.get("kind") == "goal"), None)
    if goal is None:
        return None
    seen, todo = set(), [goal["id"]]
    while todo:
        i = todo.pop()
        if i in seen or i not in by_id:
            continue
        seen.add(i)
        todo += by_id[i].get("depends_on") or []
    return seen


def explanation_text(e):
    """The natural-language part of a stored explanation, without its Lean quotes:
    the judge must find the Lean units in the prose, not in copied code."""
    parts = [e.get("statement_ko", ""), e.get("idea", "")]
    parts += [f"{k}. {s.get('text', '')}" for k, s in enumerate(e.get("steps") or [], 1)]
    parts += [e.get("roadmap", "")] + list(e.get("reader_checks") or [])
    return "\n\n".join(x for x in parts if x)


def documents_from_pairs(pairs):
    return [(p["id"], p["nl"], [{"id": p["id"], "title": p.get("title", ""), "statement": p["statement"],
                                 "proof": p["proof"], "depends_on": p.get("depends_on", [])}]) for p in pairs]


def load_project(project_id, db_path=None):
    import storage
    path = db_path or storage.DB_PATH
    with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute("select document from research_projects where id = ?", (project_id,)).fetchone()
    if not row:
        raise SystemExit(f"프로젝트를 찾을 수 없습니다: {project_id}")
    return json.loads(row[0])


async def evaluate(documents, judge=None, spend=None):
    """Mechanical measures always; with a judge client also the judged ones."""
    spend = spend or Spend()
    sem = asyncio.Semaphore(CONCURRENCY)
    results = []

    async def judge_node(doc_id, node, units, sents):
        async with sem:
            verdict = await ask(judge, UNIT_SYSTEM, unit_prompt(node, units, sents),
                                parse_units(units, len(sents)), spend)
        return [j.model_dump() for j in verdict.units]

    jobs = []
    for doc_id, text, nodes in documents:
        sents = sentences(text)
        for node in nodes:
            units = lean_units(node)
            result = {"document": doc_id, "node": node["id"], "title": node.get("title", ""),
                      "units": units, "sentence_count": len(sents),
                      "measures": constants_measure(lean_constants(node, units), text)}
            results.append(result)
            if judge is not None and units:
                jobs.append((result, judge_node(doc_id, node, units, sents)))
    outcomes = await asyncio.gather(*(j for _, j in jobs), return_exceptions=True)
    errors = []
    for (result, _), outcome in zip(jobs, outcomes):
        if isinstance(outcome, BaseException):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            errors.append(f"{result['node']}: {outcome}")
        else:
            result["judgments"] = outcome
            result["measures"].update(node_measures(result["units"], outcome))
    judged = [r for r in results if "judgments" in r]
    return {"created_at": time.time(), "judge": getattr(judge, "model_id", None),
            "summary": summarize(judged) if judge is not None else None,
            "mechanical": {"nodes": len(results), "units": sum(len(r["units"]) for r in results),
                           **{k: sum(r["measures"][k] for r in results)
                              for k in ("statement_constants", "statement_constants_found")}},
            "results": results, "errors": errors,
            "calls": spend.calls, "cost_usd": spend.cost() if spend.usage else 0.0}


# ---------------------------------------------------------------- report


def pct(x):
    return "—" if x is None else f"{100 * x:.1f}%"


def markdown(report):
    lines = ["# 자연어 증명–Lean 대조 벤치마크", ""]
    mech = report["mechanical"]
    lines.append(f"Lean 노드 {mech['nodes']}개, 대조 단위 {mech['units']}개. "
                 f"본문에 있는 명제 상수 {mech['statement_constants_found']}/{mech['statement_constants']} (판정 모델 없이 계산).")
    s = report.get("summary")
    if s:
        lines += ["", f"판정 모델: `{report['judge']}` · 호출 {report['calls']}회 · "
                      f"비용 {'알 수 없음' if report['cost_usd'] is None else f'US$ {report['cost_usd']:.2f}'}", "",
                  "| 지표 | 값 | 근거 |", "|---|---|---|",
                  f"| 누락률 | {pct(s['omission_rate'])} | 실질 단위 {s['core']}개 중 {s['absent']}개 없음 (기술적 단위 {s['technical']}개 제외) |",
                  f"| 의미 일치율 | {pct(s['meaning_same_rate'])} | 같음 {s['same']} · 사소한 차이 {s['minor']} · 다름 {s['wrong']} |",
                  f"| 의미 오류율 | {pct(s['meaning_wrong_rate'])} | 본문에 있는 단위 중 뜻이 다른 것 |",
                  f"| 명제 상수 일치율 | {pct(s['statement_constants_rate'])} | {s['statement_constants_found']}/{s['statement_constants']} (기계 대조) |"]
    lines += ["", "## 노드별", "", "| 노드 | 단위(실질) | 누락 | 같음/사소/다름 | 명제 상수 |",
              "|---|---|---|---|---|"]
    for r in report["results"]:
        m = r["measures"]
        judged = "judgments" in r
        lines.append(f"| `{r['node']}` | {len(r['units'])}({m.get('core', '—')}) | "
                     f"{m['absent'] if judged else '—'} | "
                     f"{f'{m['same']}/{m['minor']}/{m['wrong']}' if judged else '—'} | "
                     f"{m['statement_constants_found']}/{m['statement_constants']} |")
    flagged = [(r, j) for r in report["results"] for j in r.get("judgments", [])
               if j["relation"] in ("wrong", "minor") or (j["relation"] == "absent" and not j["technical"])]
    if flagged:
        lines += ["", "## 차이 목록", ""]
        units = {(r["node"], u["id"]): u for r in report["results"] for u in r["units"]}
        for r, j in flagged:
            u = units[(r["node"], j["id"])]
            lines.append(f"- **{j['relation']}** `{r['node']}` {j['id']} [{u['kind']}] `{u['lean'][:160]}`"
                         + (f" — {j['note']}" if j["note"] else ""))
    missing = [(r["node"], c) for r in report["results"] for c in r["measures"]["statement_constants_missing"]]
    if missing:
        lines += ["", "## 본문에서 찾지 못한 명제 상수 (의미 문제 후보)", ""] + [f"- `{n}`: {c}" for n, c in missing]
    if report["errors"]:
        lines += ["", "## 판정 실패", ""] + [f"- {e}" for e in report["errors"]]
    lines += ["", "판정 모델의 라벨은 사람 판정과의 일치도(--calibration, --score-calibration)와 함께 보고해야 합니다."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- calibration

CALIBRATION_FIELDS = ["node", "unit", "kind", "lean", "sentences", "judge_relation", "judge_technical",
                      "human_relation", "human_technical"]


def calibration_rows(report, k, seed=0):
    rows = []
    for r in report["results"]:
        units = {u["id"]: u for u in r["units"]}
        for j in r.get("judgments", []):
            u = units[j["id"]]
            rows.append({"node": r["node"], "unit": j["id"], "kind": u["kind"], "lean": u["lean"],
                         "sentences": " ".join(map(str, j["sentences"])),
                         "judge_relation": j["relation"], "judge_technical": str(j["technical"]).lower(),
                         "human_relation": "", "human_technical": ""})
    random.Random(seed).shuffle(rows)
    return rows[:k]


def cohen_kappa(a, b):
    labels = sorted(set(a) | set(b))
    n = len(a)
    if not n:
        return None
    observed = sum(x == y for x, y in zip(a, b)) / n
    expected = sum((a.count(l) / n) * (b.count(l) / n) for l in labels)
    return 1.0 if expected == 1 else (observed - expected) / (1 - expected)


def score_calibration(path):
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("human_relation", "").strip()]
    judge = [r["judge_relation"].strip() for r in rows]
    human = [r["human_relation"].strip() for r in rows]
    bad = sorted({h for h in human if h not in RELATIONS})
    if bad:
        raise SystemExit(f"human_relation must be one of {RELATIONS}; got {bad}")
    agree = sum(x == y for x, y in zip(judge, human))
    # the binary question a reader cares about: is this unit faithfully stated?
    ok = lambda r: "ok" if r == "same" or r == "minor" else "not"  # noqa: E731
    return {"labeled": len(rows), "agreement": rate(agree, len(rows)), "kappa": cohen_kappa(judge, human),
            "faithful_agreement": rate(sum(ok(x) == ok(y) for x, y in zip(judge, human)), len(rows)),
            "faithful_kappa": cohen_kappa([ok(x) for x in judge], [ok(y) for y in human]),
            "confusion": {f"{x}->{y}": sum(1 for a, b in zip(judge, human) if (a, b) == (x, y))
                          for x in RELATIONS for y in RELATIONS
                          if any((a, b) == (x, y) for a, b in zip(judge, human))}}


# ---------------------------------------------------------------- CLI


def resolve_judge(name):
    from pathlib import Path as _P
    from dotenv import load_dotenv
    load_dotenv(_P(__file__).with_name(".env"))
    import models
    clients = models.get_clients()
    client = clients.get(name)
    if client is None or client.is_mock:
        raise SystemExit(f"판정 모델 '{name}'의 API 키가 없습니다. 사용 가능: {sorted(k for k, c in clients.items() if not c.is_mock)}")
    return client


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--project", help="Council 프로젝트 id (검증된 노드를 Lean 쪽으로 사용)")
    src.add_argument("--pairs", help="[{id, statement, proof, nl}] JSON 파일")
    ap.add_argument("--nl", help="자연어 파일(.pdf/.md/.txt) 또는 'explanations'")
    ap.add_argument("--nodes", help="쉼표로 구분한 노드 id, 또는 all (기본: 목표 정리가 의존하는 검증된 노드)")
    ap.add_argument("--db", help="council.db 경로 (읽기 전용으로 엶)")
    ap.add_argument("--judge", default="gpt", help="판정 모델 좌석 (기본 gpt)")
    ap.add_argument("--spend", action="store_true", help="판정 모델을 실제로 호출함 (API 비용 발생)")
    ap.add_argument("--max-cost", type=float, default=5.0, help="판정 비용 상한 US$ (기본 5)")
    ap.add_argument("--out", default="faithfulness_report", help="출력 경로 접두어 (.json, .md, .calibration.csv)")
    ap.add_argument("--calibration", type=int, default=50, help="사람 판정용 표본 수 (기본 50)")
    ap.add_argument("--score-calibration", help="사람이 채운 CSV의 일치도 계산")
    args = ap.parse_args(argv)

    if args.score_calibration:
        print(json.dumps(score_calibration(args.score_calibration), ensure_ascii=False, indent=2))
        return
    if args.project:
        if not args.nl:
            ap.error("--project에는 --nl이 필요합니다")
        only = None if not args.nodes else ({"*"} if args.nodes == "all" else set(args.nodes.split(",")))
        documents = documents_from_project(load_project(args.project, args.db), args.nl, only)
    elif args.pairs:
        documents = documents_from_pairs(json.loads(Path(args.pairs).read_text()))
    else:
        ap.error("--project 또는 --pairs가 필요합니다")
    if not documents or not any(nodes for _, _, nodes in documents):
        raise SystemExit("대조할 검증된 노드나 문서가 없습니다.")

    calls = sum(len(nodes) for _, _, nodes in documents)
    judge = resolve_judge(args.judge) if args.spend else None
    if not args.spend:
        print(f"판정 모델 없이 기계적 지표만 계산합니다. --spend로 판정하면 약 {calls}회 호출합니다.", file=sys.stderr)
    report = asyncio.run(evaluate(documents, judge, Spend(args.max_cost)))
    out = Path(args.out)
    out.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    out.with_suffix(".md").write_text(markdown(report))
    if report["summary"]:
        rows = calibration_rows(report, args.calibration)
        with open(out.with_suffix(".calibration.csv"), "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CALIBRATION_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
    print(markdown(report))


if __name__ == "__main__":
    main()
