"""Fixed statements + restricted proof syntax in an offline, resource-limited container.

This intentionally accepts a small tactic subset, not arbitrary Lean programs.
It checks transitive axioms and never confuses unavailable infrastructure with failure.
"""
import asyncio
import hashlib
import os
import re
import shutil
import time
import uuid
import weakref

import lean_repl
import lean_sandbox

IMAGE = os.getenv("COUNCIL_LEAN_IMAGE", "council-lean:4.19.0")
# A proof over all degrees (general exponents, nested analysis) can take minutes to
# elaborate; 60 s rejected correct proofs as timeouts.
CHECK_SECONDS = int(os.getenv("COUNCIL_LEAN_SECONDS", "180"))
TOOLCHAIN, MATHLIB = "leanprover/lean4:v4.19.0", "v4.19.0"
# Every Lean file this project runs starts with exactly these lines.
HEADER = "import Mathlib\nset_option autoImplicit false\nset_option maxHeartbeats 400000\n"
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
TACTICS = {"intro", "intros", "exact", "apply", "refine", "rfl", "simp", "simpa",
           "simp_all", "rw", "rwa", "omega", "ring", "ring_nf", "norm_num", "linarith",
           "nlinarith", "positivity", "constructor", "left", "right", "cases", "rcases",
           "induction", "rename_i", "assumption", "contradiction", "decide", "trivial",
           "ext", "funext", "congr", "symm", "trans", "have", "show", "change",
           "suffices", "obtain", "subst", "exfalso", "by_cases", "by_contra", "push_neg",
           "use", "specialize", "clear", "revert", "classical", "aesop", "tauto", "case",
           # Inequality-chain support: calc steps plus the tactics that close them.
           "calc", "gcongr", "field_simp", "norm_cast", "push_cast", "exact_mod_cast",
           "dsimp", "unfold", "rintro", "rel"}
# Command keywords are banned as words, but not as a component of a dotted name
# (Polynomial.IsRoot.def, Polynomial.eval): after a '.' Lean parses a name, never
# a command. Escape hatches and metaprogramming namespaces are banned everywhere.
BANNED = re.compile(
    r"(?<!\.)\b(axiom|opaque|unsafe|partial|macro|elab|syntax|run_tac|run_elab|set_option|import|namespace|"
    r"section|end|theorem|def|example|instance|attribute|initialize|native_decide|implemented_by|where|"
    r"debug|eval|trace)\b"
    r"|\b(sorry|sorryAx|admit|Lean|IO|System|Elab|Meta)\b")


HOLE_LINE = re.compile(r"(?m)^([ \t]*)sorry[ \t]*$")
BRANCH = re.compile(r"\|\s*[A-Za-z_][A-Za-z0-9_]*(?:\s+[A-Za-z_][A-Za-z0-9_]*)*\s*=>")
_CLOSE = {")": "(", "]": "[", "}": "{", "⟩": "⟨"}
_OPEN = "".join(_CLOSE.values())


def _depth(text):
    """Net number of brackets text leaves open."""
    return sum(c in _OPEN for c in text) - sum(c in _CLOSE for c in text)


def _check_term_by(line):
    """A term-mode `(by ...)` closes on its own physical line: a multi-line tactic
    block cannot hide inside brackets, where only its first tactic is checked."""
    for m in re.finditer(r"\(\s*by\b", line):
        level = 0
        for c in line[m.start():]:
            level += (c in _OPEN) - (c in _CLOSE)
            if level == 0:
                break
        else:
            raise ValueError("괄호 안의 by는 같은 줄에서 닫아야 합니다: (by <허용 tactic>).")


def _logical_lines(text):
    """Physical lines joined while a bracket is open: a hint list or term that wraps
    onto the next line is part of its tactic, not a new tactic. An unclosed bracket
    at the end yields what was gathered, so it is still checked (and Lean rejects it)."""
    gathered, depth = [], 0
    for line in text.splitlines():
        gathered.append(line.strip())
        depth = max(0, depth + _depth(line))
        if depth == 0:
            yield " ".join(gathered)
            gathered = []
    if gathered:
        yield " ".join(gathered)


def _check_tactic(segment):
    first = re.match(r"[A-Za-z_]+", segment)
    if not first or first.group() not in TACTICS:
        raise ValueError("지원하지 않는 tactic입니다. 기본 tactic을 한 줄에 하나씩(또는 <;>로 이어) 사용하세요.")


def _check_nested_by(segment):
    """Every nested `by` is either a line-final block header (tactics indented on
    following lines) or an inline ':= by <allowed tactic>' as used in calc/have
    steps, or a parenthesized term '(by <allowed tactic> ...)' as an argument.
    Nothing else can hide code behind by."""
    for m in re.finditer(r"\bby\b", segment):
        after = segment[m.end():]
        if not after.strip():
            continue
        inline = re.match(r"\s+([A-Za-z_]+)", after)
        before = segment[:m.start()].rstrip()
        if before.endswith((':=', '(')) and inline and inline.group(1) in TACTICS:
            continue
        raise ValueError("중첩 by는 줄 끝에 두거나 ':= by <허용 tactic>', '(by <허용 tactic> ...)' 형식만 가능합니다.")


def by_block(proof: str) -> str:
    """Tactic lines (or a multi-line string of them) as a `by` block indented under it."""
    lines = proof if isinstance(proof, list) else proof.split("\n")
    return "by\n" + "\n".join("  " + l for l in lines)


def validate_fragment(text: str, *, proof: bool = False, holes: bool = False) -> str:
    """holes=True (proof sketches only): a line that is exactly `sorry` is an open
    hole and is checked as if it were `trivial`; sorry anywhere else stays banned.
    A sketch is never verified; only a proof with every hole filled can be."""
    text = text.strip()
    if holes:
        validate_fragment(HOLE_LINE.sub(r"\1trivial", text), proof=proof)
        return text
    if not text or len(text) > 16000:
        raise ValueError("빈 코드이거나 코드 길이 제한을 초과했습니다.")
    # No comments/strings/quotations/commands: prevents hiding declarations or
    # forging the axiom report. Unicode mathematical notation remains supported.
    # In proofs the combinator `t1 <;> t2` (t2 on every goal t1 leaves) is the one
    # allowed use of ';': each chained tactic is checked against TACTICS below.
    if any(x in (text.replace("<;>", " ") if proof else text) for x in ('--', '/-', '-/', '"', '`', '#', '«', '»', '\\', '@', ';')):
        raise ValueError("주석·문자열·메타프로그래밍·명령 삽입은 지원하지 않습니다.")
    if any(ord(c) < 32 and c not in '\n\t\r' for c in text) or '\u202e' in text:
        raise ValueError("제어 문자를 사용할 수 없습니다.")
    if BANNED.search(text):
        raise ValueError("미완성 증명 또는 허용하지 않는 Lean 명령입니다.")
    if proof:
        if not text.startswith("by\n") and not text.startswith("by "):
            raise ValueError("증명은 by로 시작하는 tactic 블록이어야 합니다.")
        for line in text.splitlines():
            _check_term_by(line)
        for line in _logical_lines(text[2:]):
            # A line is one tactic, or several joined by `<;>`; every one of them gets
            # the allowlist and nested-by rules. Branch and calc lines are first-only forms.
            head, *chained = [t.strip() for t in line.strip().lstrip('·').strip().split("<;>")]
            calc = head.startswith('_')
            if head.startswith('|'):
                # `| ctor vars =>`, optionally followed by the branch's tactic on the same line
                branch = BRANCH.match(head)
                if not branch:
                    raise ValueError("분기 헤더는 | constructor variables => [tactic] 형식으로 작성하세요.")
                head = head[branch.end():].strip()
            elif calc and ':=' not in head:
                # calc continuation step: _ <relation> := by <tactic> | := <term>
                raise ValueError("calc 단계는 '_ <관계식> := by <tactic>' 형식으로 작성하세요.")
            for tactic in (chained if calc else [head, *chained]):
                if tactic:
                    _check_tactic(tactic)
            for segment in [head, *chained]:
                _check_nested_by(segment)
    elif re.search(r"\b(by|let|match|do)\b|:=", text) or '\n' in text:
        raise ValueError("명제는 한 줄의 Lean 타입이어야 합니다. 코드 블록을 넣을 수 없습니다.")
    return text



def _balanced(text: str) -> bool:
    stack = []
    for c in text:
        if c in _OPEN:
            stack.append(c)
        elif c in _CLOSE and (not stack or stack.pop() != _CLOSE[c]):
            return False
    return not stack


# Statements taken as hypotheses of the checked theorem, never proved in Lean: a cited
# published result, or a lemma certified by interval arithmetic (cert_track).
HYPOTHESES = ("cited", "certified")


def cited_requirements(dependencies: list[dict]) -> dict[str, list[str]]:
    """For each dependency (topologically ordered, as proof_orchestrator.dependencies
    returns them), the cited assumptions it rests on, in a fixed order. A cited
    assumption is a published result taken as a hypothesis, never proved here."""
    cited = [d["id"] for d in dependencies if d.get("kind") in HYPOTHESES]
    needs: dict[str, set] = {}
    for dep in dependencies:
        needs[dep["id"]] = ({dep["id"]} if dep.get("kind") in HYPOTHESES
                            else set().union(*(needs.get(x, set()) for x in dep.get("depends_on", []))))
    return {key: [c for c in cited if c in value] for key, value in needs.items()}


def source_for(statement: str, proof: str, dependencies: list[dict], *, holes: bool = False) -> str:
    """Cited assumptions become explicit hypotheses (binders) of every theorem that
    rests on them, so the checked theorem is the honest conditional "cited results
    imply this" with no new axiom. Statements must be balanced so a binder cannot be
    closed early to smuggle in another hypothesis."""
    statement = validate_fragment(statement)
    proof = validate_fragment(proof, proof=True, holes=holes)
    parts = HEADER.splitlines()
    statements = {}
    for dep in dependencies:
        if not re.fullmatch(r"lemma_[a-z0-9_]{1,40}", dep["id"]):
            raise ValueError("잘못된 보조정리 식별자입니다.")
        statements[dep["id"]] = validate_fragment(dep["statement"])
        if not _balanced(statements[dep["id"]]):
            raise ValueError("괄호 짝이 맞지 않는 명제입니다.")
    needs = cited_requirements(dependencies)
    binders = lambda ids: "".join(f" ({c} : {statements[c]})" for c in ids)
    for dep in dependencies:
        if dep.get("kind") in HYPOTHESES:
            continue
        p = validate_fragment(dep["proof"], proof=True)
        parts.append(f"theorem {dep['id']}{binders(needs[dep['id']])} : {statements[dep['id']]} :=\n"
                     + '\n'.join('  ' + l for l in p.splitlines()))
    goal_needs = [d["id"] for d in dependencies if d.get("kind") in HYPOTHESES]
    parts.append(f"theorem council_goal{binders(goal_needs)} : {statement} :=\n"
                 + '\n'.join('  ' + l for l in proof.splitlines()))
    parts.append("#print axioms council_goal")
    return '\n\n'.join(parts) + '\n'


async def _command(*args, timeout=15, input_text=None):
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE if input_text is not None else None, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        data, _ = await asyncio.wait_for(proc.communicate(input_text.encode() if input_text is not None else None), timeout)
        return proc.returncode, data.decode(errors="replace")[-40000:]
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise


_SLOTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _slots() -> asyncio.Semaphore:
    """Bound concurrent Lean containers (each may take 2 GB) across all callers,
    e.g. parallel search chains. COUNCIL_LEAN_CONCURRENCY, default 3."""
    return _SLOTS.setdefault(asyncio.get_running_loop(),
                             asyncio.Semaphore(max(1, int(os.getenv("COUNCIL_LEAN_CONCURRENCY", "3")))))


async def run_in_container(text: str, *, timeout: float) -> tuple[int, str]:
    """Run one Lean file in the hardened, network-less, read-only container.
    The single definition of the sandbox for every caller (interactive
    verification, batch verification, name checks). Raises TimeoutError.
    The time limit covers Lean itself, not the wait for a free slot; cleanup
    runs after the slot is released."""
    name = "council-lean-" + uuid.uuid4().hex
    try:
        async with _slots():
            return await _command(*lean_sandbox.docker_run(name, IMAGE, "cat > /tmp/Main.lean && lean /tmp/Main.lean",
                                                            memory="2g"),
                                  timeout=timeout, input_text=text)
    finally:
        # --rm misses containers killed by the daemon (exit 137) and ones a timeout
        # left running. Best-effort, so a slow daemon cannot mask the real result.
        try:
            await _command("docker", "rm", "-f", name, timeout=30)
        except Exception:
            pass


async def availability():
    if not shutil.which("docker"):
        return {"available": False, "reason": "Docker가 설치되어 있지 않습니다.", "image": IMAGE}
    try:
        code, image_id = await _command("docker", "image", "inspect", "--format", "{{.Id}}", IMAGE, timeout=5)
        if code:
            return {"available": False, "reason": "Docker를 실행하고 Lean 검증 이미지를 빌드하세요. README의 설치 절차를 참고하세요.", "image": IMAGE}
        return {"available": True, "reason": "Lean 4.19.0 · mathlib · 격리 실행", "image": IMAGE,
                "image_id": image_id.strip()}
    except (OSError, TimeoutError):
        return {"available": False, "reason": "Docker 검증 환경에 연결할 수 없습니다.", "image": IMAGE}


def parse_result(code: int, output: str) -> dict:
    if code:
        return {"status": "failed", "log": output, "axioms": []}
    no_axioms = "'council_goal' does not depend on any axioms" in output
    matches = re.findall(r"'council_goal' depends on axioms:\s*\[([^\]]*)\]", output, re.S)
    if not no_axioms and len(matches) != 1:
        return {"status": "failed", "log": output + "\n공리 검사 결과를 확인할 수 없습니다.", "axioms": []}
    axioms = [a.strip() for a in matches[0].split(',') if a.strip()] if matches else []
    if not set(axioms) <= ALLOWED_AXIOMS or re.search(r"\b(error|sorry)\b", output):
        return {"status": "rejected", "log": output + "\n허용되지 않은 공리 또는 미완성 증명입니다.", "axioms": axioms}
    return {"status": "verified", "log": output, "axioms": axioms}


async def run_lean(text: str, *, timeout: float) -> tuple[int, str]:
    """For advisory checks (name lookups): a persistent worker when one is
    available, else a fresh container. Both are sandboxed identically."""
    if lean_repl.enabled():
        try:
            return await lean_repl.run(text, timeout)
        except lean_repl.Unavailable:
            pass
    return await run_in_container(text, timeout=timeout)


async def verify(statement: str, proof: str, dependencies=None):
    """A persistent worker answers most checks fast; most candidates fail, and
    its failure verdict stands. A success is only ever reported after the
    one-shot checker (fresh `lean` process, same sandbox) agrees, so the trust
    in "verified" is exactly what it was without workers."""
    start = time.monotonic()
    try:
        source = source_for(statement, proof, dependencies or [])
    except ValueError as exc:
        return {"status": "rejected", "log": str(exc), "axioms": [], "elapsed_seconds": 0}
    metadata = {"source": source, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "image": IMAGE, "toolchain": TOOLCHAIN, "mathlib": MATHLIB}
    ready = await availability()
    if not ready["available"]:
        return {**metadata, "status": "unavailable", "log": ready["reason"], "axioms": [], "elapsed_seconds": 0}
    try:
        metadata["image_id"] = ready.get("image_id", "")
        precheck = None
        if lean_repl.enabled():
            try:
                precheck = parse_result(*await lean_repl.run(source, CHECK_SECONDS))
            except lean_repl.Unavailable:
                pass  # fall back to the one-shot checker alone
        if precheck is not None and precheck["status"] != "verified":
            result = {**precheck, "checker": "repl"}
        else:
            code, output = await run_in_container(source, timeout=CHECK_SECONDS)
            result = ({"status": "unavailable", "log": output, "axioms": []}
                      if code in (125, 126, 127) else parse_result(code, output))
            result["checker"] = "lean"
            if precheck is not None:
                result["prechecked"] = precheck["status"]
    except TimeoutError:
        result = {"status": "timeout", "log": f"Lean 검증 시간 제한({CHECK_SECONDS}초)을 초과했습니다.", "axioms": []}
    return {**metadata, **result, "elapsed_seconds": round(time.monotonic() - start, 2)}
