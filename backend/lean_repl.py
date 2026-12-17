"""Persistent Lean workers: each imports Mathlib once (~18s), then checks files in
well under a second, instead of ~7s per file for a fresh `lean` process.

A worker is the Lean REPL (leanprover-community/repl) in a container hardened
exactly like the one-shot verifier (no network, read-only, memory/pid limits,
unprivileged user). Every check starts from the pristine post-import
environment (env 0), so one file can never see another's declarations. The
REPL keeps every environment it creates, so a worker is retired after
MAX_USES checks to bound its memory; a timeout or crash kills and replaces it.

This module answers "what did Lean say about this file". It never decides
trust: lean_runner still confirms every success with the one-shot checker.
"""
import asyncio
import contextlib
import atexit
import json
import os
import subprocess
import uuid
import weakref

import lean_sandbox
from models import env_int

IMAGE = os.getenv("COUNCIL_LEAN_REPL_IMAGE", "council-lean-repl:4.19.0")
STARTUP_SECONDS = 180
_LIVE: set[str] = set()   # container names, removed at exit even if a loop died uncleanly


def enabled() -> bool:
    return os.getenv("COUNCIL_LEAN_REPL", "1") != "0"


def pool_size() -> int:
    return max(1, env_int("COUNCIL_LEAN_WORKERS", 2))


def max_uses() -> int:
    return max(1, env_int("COUNCIL_LEAN_WORKER_USES", 300))


class Unavailable(RuntimeError):
    """No worker could be started (image missing, Docker down): use the one-shot path."""


def to_text(response: dict, line_offset: int = 0) -> tuple[int, str]:
    """A REPL response as (exit code, output) in the `lean FILE` format that
    lean_runner.parse_result reads. line_offset maps lines back to the full file."""
    if "message" in response and "messages" not in response:  # the REPL rejected the input itself
        return 1, f"error: {response['message']}"
    # Exactly what `lean /tmp/Main.lean` prints: info messages bare, others with
    # position and severity; the REPL's own "Goals accomplished!" note omitted.
    lines, failed = [], False
    for m in response.get("messages") or []:
        pos, severity, data = m.get("pos") or {}, m.get("severity", "info"), m.get("data", "")
        failed |= severity == "error"
        if severity == "info":
            if data != "Goals accomplished!":
                lines.append(data)
        else:
            lines.append(f"/tmp/Main.lean:{pos.get('line', 0) + line_offset}:{pos.get('column', 0)}: {severity}: {data}")
    return int(failed), "\n".join(lines)


class Worker:
    def __init__(self):
        self.name = f"council-lean-repl-{uuid.uuid4().hex[:12]}"
        self.proc = None
        self.uses = 0

    async def start(self):
        _LIVE.add(self.name)
        self.proc = await asyncio.create_subprocess_exec(
            *lean_sandbox.docker_run(self.name, IMAGE, "exec /opt/repl/.lake/build/bin/repl", memory="3g"),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024)
        try:
            response = await asyncio.wait_for(self._ask({"cmd": "import Mathlib"}), STARTUP_SECONDS)
        except TimeoutError as exc:
            # Startup overrunning is the worker's failure, not the checked proof's.
            await self.kill()
            raise Unavailable("Lean REPL 작업자 시작 시간이 초과되었습니다.") from exc
        except BaseException:
            await self.kill()
            raise
        if response.get("env") != 0:
            await self.kill()
            raise Unavailable(f"Lean REPL가 Mathlib을 불러오지 못했습니다: {str(response)[:200]}")

    async def _ask(self, command: dict) -> dict:
        self.proc.stdin.write((json.dumps(command) + "\n\n").encode())
        await self.proc.stdin.drain()
        chunks = []
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise Unavailable("Lean REPL 작업자가 종료되었습니다.")
            if not line.strip():
                if chunks:
                    return json.loads(b"".join(chunks))
                continue
            chunks.append(line)

    async def check(self, body: str, timeout: float) -> dict:
        self.uses += 1
        return await asyncio.wait_for(self._ask({"cmd": body, "env": 0}), timeout)

    async def tactic(self, state: int, lines: list[str], timeout: float) -> dict:
        """Run flat tactic lines one after another from a `sorry`'s proof state (from
        check on this worker): milliseconds per tactic, no file re-elaborated.
        {"closed": no error, no sorry, no goal left; "messages": the last step's}."""
        self.uses += 0.1 * len(lines)   # proof states accumulate too, but lightly
        response = {}
        for line in lines:
            response = await asyncio.wait_for(self._ask({"tactic": line, "proofState": state}), timeout)
            messages = response.get("messages") or []
            if "proofState" not in response or any(m.get("severity") == "error" for m in messages):
                return {"closed": False, "messages": messages}
            state = response["proofState"]
        return {"closed": response.get("proofStatus") == "Completed", "messages": response.get("messages") or []}

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def kill(self):
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        try:
            remover = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", self.name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(remover.wait(), 30)
        except Exception:
            pass
        _LIVE.discard(self.name)


class Pool:
    """At most pool_size() workers per event loop, started on demand."""

    def __init__(self):
        self.idle: asyncio.Queue[Worker] = asyncio.Queue()
        self.slots = asyncio.Semaphore(pool_size())

    async def _acquire(self) -> Worker:
        await self.slots.acquire()
        try:
            worker = self.idle.get_nowait() if not self.idle.empty() else None
            if worker is None or not worker.alive or worker.uses >= max_uses():
                if worker is not None:
                    await worker.kill()
                worker = Worker()
                await worker.start()
            return worker
        except BaseException:
            self.slots.release()
            raise

    def _release(self, worker: Worker | None):
        if worker is not None and worker.alive:
            self.idle.put_nowait(worker)
        self.slots.release()

    async def run(self, source: str, timeout: float) -> dict:
        """The REPL's response for a full Lean file that begins with `import Mathlib`
        (messages, and the goal and proofState of every remaining `sorry`)."""
        body = body_of(source)
        async with self.session() as worker:
            return await worker.check(body, timeout)

    @contextlib.asynccontextmanager
    async def session(self):
        """One worker held exclusively, so proof states from a check can be used
        by tactic calls afterwards. Any failure inside (a timeout leaves the REPL
        busy on that command) retires the worker."""
        worker = await self._acquire()
        try:
            yield worker
        except BaseException:
            # The slot comes back even if the kill itself is cancelled (a sibling sketch
            # cancelled mid-cleanup): a leaked slot would leave every later check waiting.
            try:
                await worker.kill()
            finally:
                self._release(None)
            raise
        self._release(worker)

    async def close(self):
        while not self.idle.empty():
            await self.idle.get_nowait().kill()

    async def warm(self):
        """Start one worker ahead of the first check (best effort)."""
        worker = await self._acquire()
        self._release(worker)


def body_of(source: str) -> str:
    head, _, body = source.partition("\n")
    if head.strip() != "import Mathlib":
        raise ValueError("REPL 작업자는 import Mathlib로 시작하는 파일만 검사합니다.")
    return body


_POOLS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Pool]" = weakref.WeakKeyDictionary()


def pool() -> Pool:
    return _POOLS.setdefault(asyncio.get_running_loop(), Pool())


async def respond(source: str, timeout: float) -> dict:
    """The raw REPL response for a Lean file, from a persistent worker. Raises
    Unavailable when no worker can start, TimeoutError when the check overruns."""
    try:
        return await pool().run(source, timeout)
    except (OSError, json.JSONDecodeError) as exc:
        raise Unavailable(str(exc)) from exc


@contextlib.asynccontextmanager
async def session():
    """A held worker (see Pool.session). Raises Unavailable when none can start."""
    try:
        async with pool().session() as worker:
            yield worker
    except (OSError, json.JSONDecodeError) as exc:
        raise Unavailable(str(exc)) from exc


async def tactic_trace(source: str, timeout: float) -> dict:
    """The REPL's response for a Lean file with every tactic reported (`allTactics`):
    `tactics` lists each tactic's text, position and the goals Lean saw before it.
    Read-only evidence for explaining a proof; it never decides trust."""
    body = body_of(source)
    try:
        async with pool().session() as worker:
            worker.uses += 1
            return await asyncio.wait_for(worker._ask({"cmd": body, "env": 0, "allTactics": True}), timeout)
    except (OSError, json.JSONDecodeError) as exc:
        raise Unavailable(str(exc)) from exc


async def run(source: str, timeout: float) -> tuple[int, str]:
    """(exit code, output) for a Lean file, formatted as `lean FILE` prints it."""
    return to_text(await respond(source, timeout), line_offset=1)


@atexit.register
def _remove_workers():
    for name in list(_LIVE):
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
