"""SQLite persistence for chat conversations, so users can leave a chat and
come back to it later (like the sidebar in ChatGPT/Claude)."""

import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

DB_PATH = os.getenv("COUNCIL_DB_PATH", os.path.join(os.path.dirname(__file__), "council.db"))
TITLE_MAX = 40


@contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL
                    REFERENCES conversations(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                chairman_name TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )


def create_conversation(first_question: str) -> str:
    conv_id = uuid.uuid4().hex
    title = first_question.strip().replace("\n", " ")
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX] + "…"
    now = time.time()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (conv_id, title, now, now),
        )
    return conv_id


def list_conversations() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, title, updated_at FROM conversations "
            "ORDER BY updated_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_turns(conv_id: str) -> list[dict] | None:
    with _connect() as conn:
        conv = conn.execute(
            "SELECT id FROM conversations WHERE id = ?", (conv_id,)
        ).fetchone()
        if conv is None:
            return None
        rows = conn.execute(
            "SELECT question, answer, chairman_name FROM turns "
            "WHERE conversation_id = ? ORDER BY id",
            (conv_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_conversation(conv_id: str) -> dict | None:
    turns = get_turns(conv_id)
    if turns is None:
        return None
    with _connect() as conn:
        conv = conn.execute(
            "SELECT id, title FROM conversations WHERE id = ?", (conv_id,)
        ).fetchone()
    return {**dict(conv), "turns": turns}


def add_turn(conv_id: str, question: str, answer: str, chairman_name: str) -> None:
    now = time.time()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO turns (conversation_id, question, answer, chairman_name, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (conv_id, question, answer, chairman_name, now),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id)
        )


def delete_conversation(conv_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
    return cur.rowcount > 0


# Research documents are versioned independently of the legacy chat tables.
# Every run checkpoints its complete state so a stopped server loses no finished work.
def init_research() -> None:
    with _connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS research_projects (
            id TEXT PRIMARY KEY, version INTEGER NOT NULL, document TEXT NOT NULL,
            updated_at REAL NOT NULL)""")
        # Observations of past runs (experience.py): closers, dead ends, node and plan outcomes.
        conn.execute("""CREATE TABLE IF NOT EXISTS experience (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, shape TEXT NOT NULL, data TEXT NOT NULL,
            project_id TEXT, created_at REAL NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS experience_kind ON experience(kind, created_at)")


def save_project(project: dict, *, new: bool = False) -> dict:
    import json
    project = {**project, "updated_at": time.time()}
    previous = project.get("version", 0)
    project["version"] = previous + 1
    with _connect() as conn:
        if new:
            conn.execute("INSERT INTO research_projects VALUES (?, ?, ?, ?)",
                         (project["id"], project["version"], json.dumps(project), project["updated_at"]))
        else:
            changed = conn.execute(
                "UPDATE research_projects SET version=?, document=?, updated_at=? WHERE id=? AND version=?",
                (project["version"], json.dumps(project), project["updated_at"], project["id"], previous),
            ).rowcount
            if not changed:
                raise ValueError("프로젝트가 변경되었습니다. 새로고침 후 다시 시도하세요.")
    return project


def get_project(project_id: str) -> dict | None:
    import json
    with _connect() as conn:
        row = conn.execute("SELECT document FROM research_projects WHERE id=?", (project_id,)).fetchone()
    return json.loads(row["document"]) if row else None


def list_projects() -> list[dict]:
    import json
    with _connect() as conn:
        rows = conn.execute("SELECT document FROM research_projects ORDER BY updated_at DESC").fetchall()
    docs = [json.loads(row["document"]) for row in rows]
    return [{k: p.get(k) for k in ("id", "title", "status", "updated_at", "version")} for p in docs]


_SERVER_LOCK = None


def acquire_server_lock() -> bool:
    """An exclusive lock beside the database, held for the server's lifetime (released
    by the OS when the process exits, even on a kill). False when another server holds it."""
    global _SERVER_LOCK
    import fcntl
    handle = open(DB_PATH + ".server.lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _SERVER_LOCK = handle
    return True


def release_server_lock() -> None:
    global _SERVER_LOCK
    if _SERVER_LOCK:
        _SERVER_LOCK.close()
        _SERVER_LOCK = None


def recover_projects() -> None:
    for summary in list_projects():
        project = get_project(summary["id"])
        if project["status"] == "running":
            project["status"] = "interrupted"
            if project.get("runs"):
                project["runs"][-1]["status"] = "interrupted"
                project["runs"][-1]["finished_at"] = time.time()
            for node in project["nodes"]:
                if node["status"] == "checking":
                    node["status"] = "unverified"
                for attempt in node["attempts"]:
                    if attempt["status"] == "checking":
                        attempt.update(status="interrupted", log="서버 재시작으로 검증이 중단되었습니다.")
            for run in project["runs"]:
                for call in run["calls"]:
                    if call["status"] == "running":
                        call["status"] = "interrupted"
            project["events"].append({"time": time.time(), "kind": "interrupted",
                                      "text": "서버가 재시작되었습니다. 저장된 지점부터 재개할 수 있습니다."})
            save_project(project)
