import asyncio
import time
import uuid

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

import experience
import landscape
import lean_runner
import proof_explainer
import proof_orchestrator as research
import storage
from proof_types import (ExplainRequest, ExploreRequest, GuidanceRequest, LemmaAdd, LandscapeRequest, LiteratureRequest, ProjectCreate, ProofRequest, ReviewRequest, RunRequest,
                         SurveyRequest)

router = APIRouter(prefix="/api/research")


def project_or_404(project_id):
    p = storage.get_project(project_id)
    if p is None:
        raise HTTPException(404, "프로젝트를 찾을 수 없습니다.")
    return p


def editable(project_id, version=None):
    p = project_or_404(project_id)
    if p["status"] == "running" or project_id in research.TASKS:
        raise HTTPException(409, "실행 중에는 프로젝트를 수정할 수 없습니다. 먼저 중단하세요.")
    if version is not None and p["version"] != version:
        raise HTTPException(409, "다른 화면에서 프로젝트가 변경되었습니다. 새로고침하세요.")
    return p


def node_or_404(p, node_id):
    node = next((n for n in p["nodes"] if n["id"] == node_id), None)
    if not node:
        raise HTTPException(404, "명제를 찾을 수 없습니다.")
    return node


@router.get("/verifier")
async def verifier_status():
    return await lean_runner.availability()


@router.get("/projects")
def projects():
    return storage.list_projects()


@router.post("/projects", status_code=201)
def create_project(req: ProjectCreate):
    if not req.problem.strip():
        raise HTTPException(422, "문제를 입력하세요.")
    statement = req.formal_statement.strip()
    if statement:
        try:
            lean_runner.validate_fragment(statement)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    p = {"id": uuid.uuid4().hex, "title": req.title.strip() or req.problem.strip()[:60],
         "problem": req.problem.strip(), "assumptions": req.assumptions.strip(),
         "created_at": time.time(), "status": "awaiting_review" if statement else "draft",
         "plan": None, "nodes": [research.new_node("goal", "목표 정리", statement)] if statement else [],
         "reviews": [], "sources": [], "events": [], "runs": []}
    research.event(p, "created", "연구 프로젝트를 만들었습니다.")
    return storage.save_project(p, new=True)


@router.get("/projects/{project_id}")
def get_project(project_id: str):
    return project_or_404(project_id)


@router.post("/projects/{project_id}/nodes/{node_id}/review")
def review_statement(project_id: str, node_id: str, req: ReviewRequest):
    p = editable(project_id, req.version)
    node = node_or_404(p, node_id)
    if node["confirmed"]:
        raise HTTPException(409, "고정된 명제는 변경할 수 없습니다. 변경된 가정은 새 프로젝트로 연구하세요.")
    try:
        statement = lean_runner.validate_fragment(req.statement)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    node.update(statement=statement, confirmed=False, status="awaiting_review")
    if req.confirmed:
        research.confirm(node)
    p["status"] = research.project_status(p)
    research.event(p, "review", f"{node['title']} · {'명제 고정' if req.confirmed else '명제 수정'}")
    return storage.save_project(p)


@router.post("/projects/{project_id}/run", status_code=202)
async def run(project_id: str, req: RunRequest):
    p = editable(project_id)
    if req.target:
        node_or_404(p, req.target)
    return research.launch(p, req)


@router.post("/projects/{project_id}/stop")
async def stop(project_id: str):
    project_or_404(project_id)
    task = research.TASKS.get(project_id)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Cancellation before the task's first instruction skips its finally.
            p = project_or_404(project_id)
            if p["status"] == "running":
                p["status"] = "interrupted"
                p["runs"][-1].update(status="interrupted", finished_at=time.time())
                research.event(p, "interrupted", "시작 대기 중인 실행을 중단했습니다.")
                storage.save_project(p)
            research.TASKS.pop(project_id, None)
    return project_or_404(project_id)


@router.post("/projects/{project_id}/nodes/{node_id}/verify", status_code=202)
async def verify_proof(project_id: str, node_id: str, req: ProofRequest):
    p = editable(project_id, req.version)
    node = node_or_404(p, node_id)
    if not node["confirmed"]:
        raise HTTPException(409, "원래 문제와 형식 명제의 의미를 확인하고 명제를 먼저 고정하세요.")
    if node["status"] == "verified":
        raise HTTPException(409, "이미 검증된 명제입니다.")
    if research.hypothesis(node):
        raise HTTPException(409, "인용된 가정은 출처의 결과를 가설로 쓰는 명제이며 여기서 증명하지 않습니다.")
    try:
        research.dependencies(p, node)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return research.launch(p, RunRequest(max_seconds=120), {"target": node_id, "proof": req.proof})


@router.post("/projects/{project_id}/survey", status_code=202)
async def survey(project_id: str, req: SurveyRequest):
    """Prior-work survey as a background run: papers, checked findings, frontier."""
    return research.launch(editable(project_id), req, kind="survey")


@router.post("/projects/{project_id}/explore", status_code=202)
async def explore_round(project_id: str, req: ExploreRequest):
    """One exploration round as a background run: special cases, proofs, ideas."""
    return research.launch(editable(project_id), req, kind="explore")


@router.post("/projects/{project_id}/explain", status_code=202)
async def explain(project_id: str, req: ExplainRequest):
    """Natural-language reading of a verified proof, for a human checker: the goal and
    the lemmas its proof uses (or one verified node). Never changes a verdict."""
    p = editable(project_id)
    node = node_or_404(p, req.target or "goal")
    if node["status"] != "verified" or not node.get("proof"):
        raise HTTPException(409, "Lean 검증을 통과한 명제만 자연어로 설명합니다.")
    return research.launch(p, req, kind="explain")


@router.get("/projects/{project_id}/proof-report.md", response_class=PlainTextResponse)
def proof_report(project_id: str):
    """The researcher's reading copy of the verified proof, as Markdown."""
    p = project_or_404(project_id)
    if not p.get("proof_report") and not any(n.get("explanation") for n in p["nodes"]):
        raise HTTPException(404, "아직 자연어로 설명한 증명이 없습니다.")
    return PlainTextResponse(proof_explainer.markdown(p), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="proof-{project_id[:8]}.md"'})


_LANDSCAPE = asyncio.Lock()   # one CPU sweep at a time: each uses every core


@router.post("/projects/{project_id}/landscape")
async def numeric_landscape(project_id: str, req: LandscapeRequest):
    """A free CPU search of the problem's numeric landscape; planner, ladder and
    pattern reader read its summary. Evidence only, never a proof."""
    editable(project_id)
    if _LANDSCAPE.locked():
        raise HTTPException(409, "다른 수치 지형 탐색이 CPU를 쓰고 있습니다. 끝난 뒤 다시 시도하세요.")
    async with _LANDSCAPE:
        try:
            result = await asyncio.to_thread(landscape.run, req.tool, req.params)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    p = editable(project_id)   # reread: the project may have changed while the CPU worked
    p["landscape"] = result
    research.event(p, "landscape", f"수치 지형 탐색 ({req.tool}, {result['seconds']}초)"
                                   + (f" · {result['summary']}" if result.get("summary") else ""))
    return storage.save_project(p)


@router.get("/experience")
def experience_stats():
    """How much the council has observed: closers, dead ends, node and plan outcomes."""
    return experience.stats()


@router.get("/projects/{project_id}/export")
def export_project(project_id: str):
    # Contains all candidates and failures, not only the last answer.
    return project_or_404(project_id)


@router.get("/projects/{project_id}/nodes/{node_id}/source", response_class=PlainTextResponse)
def export_source(project_id: str, node_id: str):
    p = project_or_404(project_id)
    node = node_or_404(p, node_id)
    source = next((a.get("source") for a in reversed(node["attempts"]) if a.get("source")), None)
    if not source:
        raise HTTPException(404, "내보낼 Lean 검증 파일이 없습니다.")
    return PlainTextResponse(source, headers={"Content-Disposition": f'attachment; filename="{node_id}.lean"'})


@router.post("/projects/{project_id}/nodes", status_code=201)
def add_lemma(project_id: str, req: LemmaAdd):
    """Split a hard lemma: a new sub-lemma (awaiting review) that the parent may use.
    The parent keeps its statement; it only gains a dependency, so its proof can cite it."""
    p = editable(project_id)
    if any(n["id"] == req.id for n in p["nodes"]):
        raise HTTPException(409, "같은 id의 명제가 이미 있습니다.")
    parent = node_or_404(p, req.parent)
    if parent["status"] == "verified":
        raise HTTPException(409, "이미 검증된 명제에는 보조정리를 더할 필요가 없습니다.")
    try:
        statement = lean_runner.validate_fragment(req.statement)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    node = research.new_node(req.id, req.title, statement)
    for used in req.uses:   # an existing lemma cannot depend on a brand-new one, so no cycle can form
        if used == req.parent or not used.startswith("lemma_"):
            raise HTTPException(422, f"{used}는 새 보조정리가 인용할 수 없습니다.")
        node_or_404(p, used)
    node["depends_on"] = list(dict.fromkeys(req.uses))
    p["nodes"].insert(p["nodes"].index(parent), node)
    parent["depends_on"] = list(dict.fromkeys(parent.get("depends_on", []) + [req.id]))
    for alternative in parent.get("alternatives") or []:   # every route to the goal may use it
        alternative["depends_on"] = list(dict.fromkeys(alternative["depends_on"] + [req.id]))
    p["status"] = research.project_status(p)
    research.event(p, "review", f"{parent['title']} · 보조정리 추가: {req.title} (명제 확인 필요)")
    return storage.save_project(p)


@router.put("/projects/{project_id}/guidance")
def guidance(project_id: str, req: GuidanceRequest):
    """The researcher's own hints: every planner, prover and reviewer prompt carries them."""
    p = editable(project_id)
    p["guidance"] = req.text.strip()
    research.event(p, "guidance", "연구자 힌트를 " + ("등록했습니다." if p["guidance"] else "지웠습니다."))
    return storage.save_project(p)


@router.post("/projects/{project_id}/replan")
def replan(project_id: str):
    """A new plan for the same goal; what the old plan proved is kept and offered for reuse."""
    p = editable(project_id)
    research.replan(p)
    research.event(p, "replan", "계획을 다시 세웁니다. 증명된 결과는 보존되고 새 계획이 재사용할 수 있습니다.")
    return storage.save_project(p)


@router.post("/projects/{project_id}/literature")
async def literature(project_id: str, req: LiteratureRequest):
    editable(project_id)
    # Metadata only. Retrieved titles/DOIs are not evidence of theorem applicability.
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get("https://api.crossref.org/works", params={
                "query.bibliographic": req.query, "rows": 5,
                "select": "DOI,title,author,published,URL"}, headers={"User-Agent": "CouncilMathResearch/1.0"})
            response.raise_for_status()
            items = response.json()["message"]["items"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(502, f"문헌 메타데이터 검색에 실패했습니다: {type(exc).__name__}")
    p = editable(project_id)
    existing = {s["doi"] for s in p["sources"]}
    for item in items:
        if not item.get("DOI") or item["DOI"] in existing:
            continue
        p["sources"].append({"doi": item["DOI"], "title": (item.get("title") or ["제목 없음"])[0],
                             "url": "https://doi.org/" + item["DOI"], "provider": "Crossref",
                             "status": "metadata_only", "query": req.query, "retrieved_at": time.time()})
        existing.add(item["DOI"])
    research.event(p, "literature", f"문헌 검색: {req.query} · 본문과 정리 적용 조건은 미검토")
    return storage.save_project(p)
