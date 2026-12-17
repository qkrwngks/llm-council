"""Experience memory: what earlier runs learned, offered to later ones.

Four kinds of record, all observations of real runs:

  closer    a goal and the tactic lines Lean accepted for it (automation or a model)
  dead_end  a goal no tier could close, with the last attempts and Lean's errors
  node      a statement's search outcome: strategy, verified or not, where it stuck
  plan      a plan's route (lens, strategies, seat) and how far it got, per project

A closer is the only record that is ever *executed*: as an extra automation
candidate on a similar goal, where Lean checks it like any other candidate.
Everything else is advisory context for the models. Nothing here can mark
anything verified.

Matching is by goal *shape*: local variable and hypothesis names are replaced,
so `x y : ℝ ⊢ 0 ≤ (x - y)^2` and `a b : ℝ ⊢ 0 ≤ (a - b)^2` match exactly.
"""
import json
import re
import threading
import time
import uuid

import storage

KINDS = ("closer", "dead_end", "node", "plan")
SCAN_LIMIT = 4000          # most recent records of a kind considered per lookup
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_'.₀-₉]*")
_WORD = re.compile(r"\w+")                    # identifiers, numbers, ℝ, words of any script
_SYMBOL = re.compile(r"[^\w\s(){}\[\],:.']")   # operators: ≤ ∑ ^ ∣ ...
_cache: dict[tuple[str, str], tuple[int, list]] = {}
_lock = threading.Lock()
_version = dict.fromkeys(KINDS, 0)   # per kind: a closer write keeps the plan cache


def _analyze(text: str):
    """(body with local names replaced by _v, the local names in a canonical order).
    For a goal (context lines, then ⊢ target) the hypotheses' types are kept, their
    names dropped. Canonical order: first occurrence in the body, then names that
    occur only as declarations (hypotheses), in context order."""
    lines = [l for l in text.strip().split("\n") if l.strip() and not l.startswith("case ")]
    local, heads, kept = set(), [], []
    for line in lines:
        head, sep, rest = line.partition(" : ")
        if sep and not line.lstrip().startswith("⊢") and all(_IDENT.fullmatch(n) for n in head.split()):
            local.update(head.split())
            heads += head.split()
            kept.append(": " + rest)
        else:
            kept.append(line)
    # Bound variables of ∀/∃/λ/fun binders are local too.
    for match in re.finditer(r"(?:∀|∃|λ|fun)\s+([^,:=]+?)\s*[,:]", text):
        local.update(n for n in re.split(r"[\s()]+", match.group(1)) if _IDENT.fullmatch(n or ""))
    body = "\n".join(kept)
    order = []
    for name in [m.group(0) for m in _IDENT.finditer(body)] + heads:
        if name in local and name not in order:
            order.append(name)
    return body, order


def shape(text: str) -> str:
    """A goal or statement with local names abstracted: `x y : ℝ ⊢ 0 ≤ (x - y)^2`
    and `a b : ℝ ⊢ 0 ≤ (a - b)^2` have the same shape."""
    body, order = _analyze(text)
    return _IDENT.sub(lambda m: "_v" if m.group(0) in order else m.group(0), body)


def _canonical(text: str):
    body, order = _analyze(text)
    return _IDENT.sub(lambda m: f"_v{order.index(m.group(0))}" if m.group(0) in order else m.group(0), body), order


_NAME = re.compile(r"(?<![\w.'])[A-Za-z_][A-Za-z0-9_'₀-₉]*")


def rename(lines: list[str], old_goal: str, new_goal: str, new=None) -> list[str]:
    """A closer recorded for old_goal, with its local names replaced by the matching
    names of new_goal when the two goals are the same up to renaming; else unchanged.
    new: _canonical(new_goal), when the caller already has it."""
    (old, old_names), (new, new_names) = _canonical(old_goal), new or _canonical(new_goal)
    if old != new or len(old_names) != len(new_names):
        return lines
    mapping = dict(zip(old_names, new_names))
    return [_NAME.sub(lambda m: mapping.get(m.group(0), m.group(0)), line) for line in lines]


def tokens(text: str) -> set[str]:
    return set(_WORD.findall(text)) | set(_SYMBOL.findall(text))


def record(kind: str, text: str, data: dict, *, project_id: str | None = None, record_id: str | None = None):
    """Store one observation; record_id replaces an earlier record (a plan's progress)."""
    if kind not in KINDS:
        raise ValueError(kind)
    with storage._connect() as conn:
        conn.execute("INSERT OR REPLACE INTO experience VALUES (?, ?, ?, ?, ?, ?)",
                     (record_id or uuid.uuid4().hex, kind, shape(text) if kind != "plan" else text,
                      json.dumps(data, ensure_ascii=False), project_id, time.time()))
    with _lock:
        _version[kind] += 1


def _rows(kind: str):
    key = (storage.DB_PATH, kind)
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] == _version[kind]:
            return cached[1]
    with storage._connect() as conn:
        rows = conn.execute("SELECT shape, data, project_id FROM experience WHERE kind=? "
                            "ORDER BY created_at DESC LIMIT ?", (kind, SCAN_LIMIT)).fetchall()
    rows = [(r["shape"], tokens(r["shape"]), json.loads(r["data"]), r["project_id"]) for r in rows]
    with _lock:
        _cache[key] = (_version[kind], rows)
    return rows


def similar(kind: str, text: str, *, limit: int = 3, min_score: float = 0.35, exclude_project: str | None = None):
    """The most similar records of a kind, best first: [(score, data)]."""
    query = shape(text) if kind != "plan" else text
    q = tokens(query)
    scored = []
    for key, toks, data, project in _rows(kind):
        if exclude_project and project == exclude_project:
            continue
        score = 1.0 if key == query else (len(q & toks) / len(q | toks) if q and toks else 0.0)
        if score >= min_score:
            scored.append((score, data))
    scored.sort(key=lambda x: -x[0])
    return scored[:limit]


def closers(goal: str, *, limit: int = 4):
    """Distinct tactic blocks that closed goals shaped like this one, best first,
    with local names renamed to this goal's when the goals match up to renaming."""
    seen, out, canonical = set(), [], _canonical(goal)
    for score, data in similar("closer", goal, limit=40, min_score=0.5):
        tactics = rename(data["tactics"], data["goal"], goal, canonical)
        key = "\n".join(tactics)
        if key not in seen:
            seen.add(key)
            out.append((score, tactics))
    return out[:limit]


def hole_context(goal: str) -> dict:
    """For a fill/split prompt: how similar goals were closed, and where they stuck."""
    solved = [{"goal": d["goal"][-600:], "tactics": "\n".join(d["tactics"])}
              for _, d in similar("closer", goal, limit=3, min_score=0.45)]
    stuck = [{"goal": d["goal"][-600:], "failed": d["attempts"][-2:]}
             for _, d in similar("dead_end", goal, limit=2, min_score=0.6)]
    return {k: v for k, v in (("solved_similar_goals", solved), ("dead_ends_on_similar_goals", stuck)) if v}


def statement_context(statement: str, *, exclude_project: str | None = None) -> list[dict]:
    """For a sketch prompt: earlier searches on similar statements."""
    return [{k: d[k] for k in ("statement", "verified", "strategy", "informal", "stuck_on") if d.get(k)}
            for _, d in similar("node", statement, limit=3, min_score=0.5, exclude_project=exclude_project)]


def plan_context(problem: str) -> list[dict]:
    """For the planner: which routes earlier plans on similar problems took, and how far they got."""
    return [d for _, d in similar("plan", problem, limit=5, min_score=0.2)]


def stats() -> dict:
    with storage._connect() as conn:
        rows = conn.execute("SELECT kind, COUNT(*) AS n FROM experience GROUP BY kind").fetchall()
    return {k: 0 for k in KINDS} | {r["kind"]: r["n"] for r in rows}
