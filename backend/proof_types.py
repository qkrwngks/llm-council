"""Validated research documents. Model output can never set verification state."""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ConfigDict, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NumericSpec(StrictModel):
    """Optional real-variable restatement of an inequality, screened numerically."""
    variables: list[str] = Field(min_length=1, max_length=6)
    claim: str = Field(min_length=3, max_length=2000)
    assume: list[str] = Field(default_factory=list, max_length=8)
    domain: list[float] = Field(default=[-10, 10], min_length=2, max_length=2)


class Reformulation(StrictModel):
    """The problem restated in another field's language: a search direction, not a claim."""
    field: str = Field(min_length=1, max_length=80)
    restatement: str = Field(min_length=1, max_length=3000)
    key_tools: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=6)
    search_terms: list[Annotated[str, Field(max_length=60)]] = Field(default_factory=list, max_length=8)
    promise: str = Field(default="", max_length=1500)
    risk: str = Field(default="", max_length=1500)


class ReformulationSet(StrictModel):
    reformulations: list[Reformulation] = Field(min_length=1, max_length=4)


FindingId = Annotated[str, Field(pattern=r"^F\d{1,3}$")]


class LemmaProposal(StrictModel):
    id: str = Field(pattern=r"^lemma_[a-z0-9_]{1,40}$")
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=6000)
    depends_on: list[str] = Field(default_factory=list, max_length=12)
    numeric: NumericSpec | None = None
    # Non-empty: a published result taken as a hypothesis (cited assumption), never
    # proved here; the ids name the quote-checked survey findings it formalizes.
    cited_from: list[FindingId] = Field(default_factory=list, max_length=6)
    # "certify": a finite check over a bounded region, decided by interval arithmetic
    # (cert_track) instead of a Lean proof; claim states it precisely for the programs.
    method: Literal["lean", "certify"] = "lean"
    claim: str = Field(default="", max_length=3000)

    @model_validator(mode="after")
    def cited_has_no_dependencies(self):
        if self.cited_from and self.depends_on:
            raise ValueError("인용된 가정은 다른 보조정리에 의존할 수 없습니다.")
        if self.method == "certify" and (not self.claim.strip() or self.cited_from):
            raise ValueError("계산 인증 보조정리는 claim이 필요하고 인용된 가정일 수 없습니다.")
        return self


class Plan(StrictModel):
    interpretation: str = Field(min_length=1, max_length=6000)
    formal_statement: str = Field(min_length=1, max_length=6000)
    strategies: list[str] = Field(min_length=1, max_length=5)
    lemmas: list[LemmaProposal] = Field(default_factory=list, max_length=12)
    goal_dependencies: list[str] = Field(default_factory=list, max_length=12)
    gaps: list[str] = Field(default_factory=list, max_length=12)
    numeric: NumericSpec | None = None

    @model_validator(mode="after")
    def graph(self):
        seen = set()
        for lemma in self.lemmas:
            if lemma.id in seen or not set(lemma.depends_on) <= seen:
                raise ValueError("보조정리 ID는 유일해야 하며 의존하는 보조정리를 먼저 나열해야 합니다.")
            seen.add(lemma.id)
        if not set(self.goal_dependencies) <= seen:
            raise ValueError("목표 정리에 존재하지 않는 의존관계가 있습니다.")
        return self


class CrossCritique(StrictModel):
    """One planner's review of another's plan, used to revise it and to rank routes."""
    score: int = Field(ge=1, le=10)
    fatal_flaw: str = Field(default="", max_length=1500)
    suspect_lemmas: list[Annotated[str, Field(max_length=60)]] = Field(default_factory=list, max_length=12)
    missing_idea: str = Field(default="", max_length=1500)
    advice: str = Field(default="", max_length=1500)


class CaseProposal(StrictModel):
    """A special case, simplification or small instance of the problem: a rung of
    the exploration ladder, proved to expose a mechanism that might generalize."""
    id: str = Field(pattern=r"^case_[a-z0-9_]{1,40}$")
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=6000)
    why: str = Field(default="", max_length=1500)
    numeric: NumericSpec | None = None


class Ladder(StrictModel):
    cases: list[CaseProposal] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique(self):
        if len({c.id for c in self.cases}) != len(self.cases):
            raise ValueError("case id는 유일해야 합니다.")
        return self


class Idea(StrictModel):
    """A pattern read off the explored cases. A conjecture may carry a Lean
    statement (it becomes a case of the next round) and a numeric restatement
    (screened for counterexamples)."""
    kind: Literal["conjecture", "technique", "obstacle"]
    text: str = Field(min_length=1, max_length=2000)
    evidence: list[Annotated[str, Field(max_length=60)]] = Field(default_factory=list, max_length=8)
    statement: str | None = Field(default=None, max_length=6000)
    numeric: NumericSpec | None = None


class IdeaSet(StrictModel):
    ideas: list[Idea] = Field(min_length=1, max_length=8)


class IdeaVerdict(StrictModel):
    index: int = Field(ge=0, le=7)
    verdict: Literal["promising", "doubtful", "trivial", "false"]
    reason: str = Field(default="", max_length=800)


class IdeaReview(StrictModel):
    verdicts: list[IdeaVerdict] = Field(default_factory=list, max_length=8)


class ProjectCreate(StrictModel):
    title: str = Field(default="", max_length=200)
    problem: str = Field(min_length=1, max_length=12000)
    assumptions: str = Field(default="", max_length=6000)
    formal_statement: str = Field(default="", max_length=6000)


class ReviewRequest(StrictModel):
    statement: str = Field(min_length=1, max_length=6000)
    confirmed: bool
    version: int


class RunRequest(StrictModel):
    writer: str = "claude"
    critic: str = "gpt"
    max_attempts: int = Field(default=3, ge=1, le=5)
    # High-effort reasoning calls can take many minutes each, so long runs are allowed.
    max_seconds: int = Field(default=300, ge=30, le=7200)
    target: str | None = None
    # Wider search: independent repair chains per lemma (max_attempts each), with
    # extra seats rotated across chains. 1 keeps the single sequential loop.
    chains: int = Field(default=1, ge=1, le=12)
    search_writers: list[str] = Field(default_factory=list, max_length=4)
    # "sketch": informal proof + Lean skeleton with holes, holes closed by automation,
    # a cheaper fill model, then splitting. "whole": write and repair whole proofs.
    engine: Literal["sketch", "whole"] = "sketch"
    # Planning: alternative plans (different routes to the same goal) written at once.
    plans: int = Field(default=3, ge=1, le=4)
    # Proving: ready nodes searched at the same time; newly ready ones join the run.
    parallel_nodes: int = Field(default=3, ge=1, le=8)
    fill_model: str = Field(default="gemini-4-argon", max_length=80, pattern=r"^$|^(claude|gemini|gpt)-[a-z0-9.\-]+$")
    fill_effort: Literal["low", "medium", "high"] = "high"
    # Several plans: each is reviewed by another seat, then revised by its author.
    cross_critique: bool = True
    # Try a plain proof (writer alone, Lean errors fed back) before the heavy machinery:
    # easy goals and lemmas end there, cheaply.
    direct_first: bool = True
    # The free local prover (local_prover.py), when a server is configured: tried before
    # the paid direct attempt and before the paid fill model on sketch holes.
    local_prover: bool = True
    # Stop the run once its list-price cost estimate reaches this (finished work is kept).
    max_cost_usd: float | None = Field(default=None, gt=0, le=1000)
    # Read the literature first when the project has never been surveyed.
    survey_first: bool = True
    # Once Lean accepts the goal, explain the verified proof in natural language for the
    # researcher (proof_explainer). Never part of the verdict.
    explain_proof: bool = True


class LandscapeRequest(StrictModel):
    tool: str = Field(min_length=1, max_length=40)
    params: dict = Field(default_factory=dict)


class CertProgram(StrictModel):
    code: str = Field(min_length=1, max_length=60000)
    explanation: str = Field(default="", max_length=2000)


class CertReview(StrictModel):
    faithful: bool
    issues: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=12)


class ProofRequest(StrictModel):
    proof: str = Field(min_length=1, max_length=16000)
    version: int


class LiteratureRequest(StrictModel):
    query: str = Field(min_length=2, max_length=500)


class LemmaAdd(StrictModel):
    id: str = Field(pattern=r"^lemma_[a-z0-9_]{1,60}$")
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=6000)
    parent: str = Field(min_length=1, max_length=80)
    uses: list[str] = Field(default_factory=list, max_length=20)   # existing lemmas the new one may cite


class GuidanceRequest(StrictModel):
    text: str = Field(max_length=40000)


class SurveyRequest(StrictModel):
    model: str = "claude"   # the planner seat: maps the frontier (one call)
    # Bulk reading (queries, selection, abstracts, full papers) on a cheaper model;
    # empty means the planner seat reads too.
    reader_model: str = Field(default="claude-opus-5-5", max_length=80, pattern=r"^$|^(claude|gemini|gpt)-[a-z0-9.\-]+$")
    reader_effort: Literal["low", "medium", "high"] = "low"
    # Papers read in full; every other shortlisted candidate is still skimmed by abstract.
    max_papers: int = Field(default=10, ge=1, le=30)
    max_seconds: int = Field(default=3600, ge=60, le=7200)


class SurveyQueries(StrictModel):
    queries: list[Annotated[str, Field(min_length=2, max_length=120)]] = Field(min_length=1, max_length=8)


class PaperChoice(StrictModel):
    key: str = Field(min_length=1, max_length=200)
    why: str = Field(default="", max_length=600)


class PaperSelection(StrictModel):
    selected: list[PaperChoice] = Field(min_length=1, max_length=30)


class Finding(StrictModel):
    kind: Literal["result", "technique", "barrier", "open_question"]
    statement: str = Field(min_length=1, max_length=1500)
    conditions: str = Field(default="", max_length=1000)
    quote: str = Field(min_length=1, max_length=800)
    location: str = Field(default="", max_length=120)


class PaperFindings(StrictModel):
    findings: list[Finding] = Field(default_factory=list, max_length=12)


class SkimFinding(Finding):
    paper: str = Field(min_length=1, max_length=200)


class SkimFindings(StrictModel):
    findings: list[SkimFinding] = Field(default_factory=list, max_length=60)


class FrontierItem(StrictModel):
    statement: str = Field(min_length=1, max_length=1500)
    finding_ids: list[FindingId] = Field(min_length=1, max_length=8)


class Frontier(StrictModel):
    known_results: list[FrontierItem] = Field(default_factory=list, max_length=15)
    barriers: list[FrontierItem] = Field(default_factory=list, max_length=10)
    open_problems: list[FrontierItem] = Field(default_factory=list, max_length=10)
    starting_point: str = Field(min_length=1, max_length=3000)

    def cited_ids(self):
        return {i for group in (self.known_results, self.barriers, self.open_problems)
                for item in group for i in item.finding_ids}


class ExplanationStep(StrictModel):
    """One step of a verified proof read back in words, quoting the Lean it explains."""
    lean: str = Field(min_length=1, max_length=4000)
    text: str = Field(min_length=1, max_length=3000)
    uses: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=8)


class ProofExplanation(StrictModel):
    """A natural-language reading of a Lean-verified proof. Model output: a translation
    for a human checker, never evidence of correctness (Lean already decided that)."""
    statement_ko: str = Field(min_length=1, max_length=3000)
    idea: str = Field(min_length=1, max_length=3000)
    steps: list[ExplanationStep] = Field(min_length=1, max_length=60)
    roadmap: str = Field(default="", max_length=4000)
    reader_checks: list[Annotated[str, Field(max_length=600)]] = Field(default_factory=list, max_length=10)


class AuditIssue(StrictModel):
    step: int = Field(ge=-1, le=59)   # -1: the explanation as a whole, or the statement
    problem: str = Field(min_length=1, max_length=1000)


class ExplanationAudit(StrictModel):
    faithful: bool
    statement_faithful: bool
    issues: list[AuditIssue] = Field(default_factory=list, max_length=20)


class ExplainRequest(StrictModel):
    """Explain verified proofs for a human reader: the goal and every lemma its proof
    uses (target None), or one verified node."""
    writer: str = "claude"
    critic: str = "gpt"
    target: str | None = Field(default=None, max_length=80)
    force: bool = False   # write again even when a current explanation exists
    max_seconds: int = Field(default=900, ge=60, le=3600)
    max_cost_usd: float | None = Field(default=None, gt=0, le=1000)


class ExploreRequest(RunRequest):
    """One exploration round: a ladder of special cases, proved; patterns read off
    them; ideas reviewed by another seat and screened numerically."""
    cases: int = Field(default=4, ge=1, le=8)
    max_attempts: int = Field(default=2, ge=1, le=5)
    max_seconds: int = Field(default=1800, ge=60, le=7200)
