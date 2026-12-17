import asyncio
import json
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from models import MODEL_NAMES, get_clients, get_rate_limits, quota_blocked
from orchestrator import run_council
import storage

storage.init_db()
storage.init_research()

from research_api import router as research_router
from proof_orchestrator import TASKS
import lean_repl

@asynccontextmanager
async def lifespan(app):
    # One server per database: a second one (say, started while the first still runs)
    # must not "recover" runs the first is executing. It stops here, before touching state.
    if not storage.acquire_server_lock():
        raise RuntimeError("다른 Council 서버가 이미 이 데이터베이스를 쓰고 있습니다. 먼저 그 서버를 끄세요.")
    storage.recover_projects()
    # Import Mathlib in one Lean worker now (~18s) instead of on the first check.
    warming = asyncio.create_task(_warm_lean()) if lean_repl.enabled() else None
    yield
    tasks = list(TASKS.values()) + ([warming] if warming else [])
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await lean_repl.pool().close()
    storage.release_server_lock()


async def _warm_lean():
    try:
        await lean_repl.pool().warm()
    except Exception:  # no image or Docker down: checks fall back to one-shot containers
        pass

app = FastAPI(title="Council · Mathematics Research", lifespan=lifespan)
app.include_router(research_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:5174"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class CouncilRequest(BaseModel):
    question: str
    chairman: str = "claude"
    # None starts a new conversation; the response returns its id.
    conversation_id: str | None = None


@app.get("/api/status")
def status():
    clients = get_clients()
    chairman = os.getenv("CHAIRMAN", "claude")
    if chairman not in clients:
        chairman = next(iter(clients))
    return {
        "models": [
            {"id": mid, "name": MODEL_NAMES[mid], "mock": c.is_mock, "model": c.api_model(),
             "blocked": quota_blocked(mid)}
            for mid, c in clients.items()
        ],
        "default_chairman": chairman,
        "limits": get_rate_limits(),
    }


@app.get("/api/limits")
def limits():
    return get_rate_limits()


@app.get("/api/conversations")
def list_conversations():
    return storage.list_conversations()


@app.get("/api/conversations/{conv_id}")
def get_conversation(conv_id: str):
    conv = storage.get_conversation(conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: str):
    if not storage.delete_conversation(conv_id):
        raise HTTPException(status_code=404, detail="conversation not found")
    return {"ok": True}


def _prepare(req: CouncilRequest) -> tuple[str, list[dict]]:
    """Validated question and prior turns, shared by both council endpoints."""
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="question is empty")
    if not req.conversation_id:
        return question, []
    history = storage.get_turns(req.conversation_id)
    if history is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return question, history


def _save(req: CouncilRequest, question: str, result: dict) -> dict:
    # Create the conversation only once a question has been answered, so an
    # abandoned first request doesn't leave an empty chat in the sidebar.
    conv_id = req.conversation_id or storage.create_conversation(question)
    storage.add_turn(
        conv_id, question, result["final"]["answer"], result["final"]["chairman_name"]
    )
    result["conversation_id"] = conv_id
    result["limits"] = get_rate_limits()
    return result


@app.post("/api/council")
async def council(req: CouncilRequest):
    question, history = _prepare(req)
    result = await run_council(question, chairman_id=req.chairman, history=history)
    return _save(req, question, result)


@app.post("/api/council/stream")
async def council_stream(req: CouncilRequest):
    """Same as /api/council but streams progress as NDJSON lines, since a
    high-effort math run can take many minutes. The last line has type=result."""
    question, history = _prepare(req)
    queue: asyncio.Queue = asyncio.Queue()

    async def progress(event: dict) -> None:
        await queue.put({"type": "progress", **event})

    async def work() -> None:
        try:
            result = await run_council(question, chairman_id=req.chairman,
                                       history=history, progress=progress)
            await queue.put({"type": "result", **_save(req, question, result)})
        except Exception as exc:
            await queue.put({"type": "error", "message": f"{type(exc).__name__}: {exc}"})

    async def lines():
        task = asyncio.create_task(work())
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] in ("result", "error"):
                    break
        finally:
            # Client disconnected or finished: don't keep paying for model calls.
            if not task.done():
                task.cancel()

    return StreamingResponse(lines(), media_type="application/x-ndjson")
