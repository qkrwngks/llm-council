"""Confirm that Mathlib declaration names exist, via a fixed `import Mathlib` + `#check`.

The source index (premise_hints) is incomplete: auto-generated and macro-made
declarations such as `abs_sub` are absent. A name the index calls "missing" is
checked here before anyone treats it as nonexistent.

Only strictly validated identifiers reach Lean, and only as `#check @<name>`
lines in a file whose header is fixed; no other source is ever run. The same
sandbox as proof verification is used (lean_runner.run_lean: a persistent worker or a fresh container). A
successful #check confirms a name and its type, never that it proves a goal.
"""
import asyncio
import re

import lean_runner

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
MAX_NAMES = 24
MAX_NAME_CHARS = 160
# Words that parse as syntax rather than as a declaration reference.
KEYWORDS = {"by", "fun", "sorry", "admit", "theorem", "lemma", "def", "have", "show", "let",
            "in", "do", "then", "else", "if", "match", "with", "at", "from", "open", "import",
            "set_option", "axiom", "instance", "example", "where", "Type", "Sort", "Prop"}
HEADER = "import Mathlib\n"
_cache: dict[tuple[str, str], dict] = {}
_inflight: dict[tuple[str, str], "asyncio.Future"] = {}


def valid_name(name) -> bool:
    return (isinstance(name, str) and len(name) <= MAX_NAME_CHARS and bool(NAME.fullmatch(name))
            and not any(part in KEYWORDS for part in name.split(".")))


async def check_names(names):
    """{name: {"status": exists|unknown|invalid|unavailable, "type"?: str}}.

    exists: Lean resolved the name in Mathlib v4.19.0 and printed its type.
    unknown: Lean reported the name as an unknown identifier/constant.
    unavailable: the checker could not run; says nothing about the name.
    Concurrent callers (parallel search chains) asking for the same name share
    one container run instead of each starting their own.
    """
    names = list(dict.fromkeys(names))
    if len(names) > MAX_NAMES:
        raise ValueError(f"At most {MAX_NAMES} names per check")
    results = {n: {"status": "invalid"} for n in names if not valid_name(n)}
    key = lambda n: (lean_runner.IMAGE, n)  # noqa: E731
    todo = [n for n in names if n not in results and key(n) not in _cache]
    waiting = {n: _inflight[key(n)] for n in todo if key(n) in _inflight}
    mine = [n for n in todo if n not in waiting]
    loop = asyncio.get_running_loop()
    for n in mine:
        _inflight[key(n)] = loop.create_future()
    try:
        if mine:
            for name, entry in (await _run_checks(mine)).items():
                if entry["status"] != "unavailable":
                    _cache[key(name)] = entry
                results[name] = entry
    finally:
        for n in mine:
            future = _inflight.pop(key(n))
            future.set_result(results.get(n, {"status": "unavailable"}))
    for n, future in waiting.items():
        results[n] = await asyncio.shield(future)
    for n in names:
        if n not in results:
            results[n] = _cache[key(n)]
    return results


async def _run_checks(pending):
    source = HEADER + "".join(f"#check @{n}\n" for n in pending)
    try:
        _, log = await lean_runner.run_lean(source, timeout=120)
    except Exception as exc:  # docker missing, timeout: no claim about any name
        log = str(exc)
    errors = {int(line): text for line, text in re.findall(r"Main\.lean:(\d+):\d+: error: (.*)", log)}
    out = {}
    for line_number, name in enumerate(pending, start=2):
        found = re.search(rf"^@{re.escape(name)} :(.*?)(?=^\S|\Z)", log, re.M | re.S)
        if found:
            out[name] = {"status": "exists", "type": " ".join(found.group(1).split())[:1500]}
        elif "unknown" in errors.get(line_number, ""):
            out[name] = {"status": "unknown"}
        else:
            out[name] = {"status": "unavailable", "log": log[-500:]}
    return out
