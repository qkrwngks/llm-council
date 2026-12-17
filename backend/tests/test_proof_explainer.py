import json
from unittest.mock import AsyncMock, patch

import lean_repl
import lean_runner
import proof_explainer as px
import proof_orchestrator as research
import storage
from proof_types import ExplainRequest, RunRequest
from tests.test_survey import StorageCase

PROOF = "by\n  intro a b\n  nlinarith [sq_nonneg (a - b)]"
STATEMENT = "∀ a b : ℝ, a ^ 2 + b ^ 2 ≥ 2 * a * b"


def step(lean, text="설명"):
    return {"lean": lean, "text": text, "uses": []}


def explanation(*steps, **extra):
    return json.dumps({"statement_ko": "모든 실수 $a, b$에 대해 $a^2+b^2 \\ge 2ab$이다.",
                       "idea": "$(a-b)^2 \\ge 0$을 전개한다.", "steps": list(steps), **extra})


GOOD = explanation(step("intro a b", "임의의 실수 $a, b$를 잡는다."),
                   step("nlinarith [sq_nonneg (a - b)]", "$(a-b)^2 \\ge 0$을 전개하면 바로 나온다."))
FAITHFUL = json.dumps({"faithful": True, "statement_faithful": True, "issues": []})


def seat(model_id, handler, log):
    client = type('Client', (), {'is_mock': False, 'model_id': model_id, 'name': model_id.upper()})()

    async def complete(system, prompt):
        log.append((model_id, system, prompt))
        return handler(system, prompt)
    client.complete = complete
    return client


def verified_node(node_id="goal", statement=STATEMENT, proof=PROOF, deps=(), **extra):
    node = research.new_node(node_id, node_id, statement, list(deps))
    source = lean_runner.source_for(statement, proof, [])
    node.update(confirmed=True, status="verified", proof=proof, **extra)
    node["attempts"] = [{"id": "x", "status": "verified", "proof": proof, "source": source,
                         "source_sha256": "abc", "axioms": ["propext"], "toolchain": "lean4", "mathlib": "v4"}]
    return node


class AnchorTests(StorageCase):
    def test_quotes_are_matched_exactly_up_to_whitespace(self):
        steps, uncovered = px.anchor(PROOF, [step("intro  a\nb"), step("nlinarith [sq_nonneg (a - b)]")])
        self.assertEqual([s["anchored"] for s in steps], [True, True])
        self.assertEqual([s["lines"] for s in steps], [[2, 2], [3, 3]])   # line 1 is `by`
        self.assertEqual(uncovered, [])

    def test_a_quote_not_in_the_proof_is_flagged_and_its_line_listed(self):
        steps, uncovered = px.anchor(PROOF, [step("intro a b"), step("nlinarith [sq_nonneg (a + b)]")])
        self.assertEqual([s["anchored"] for s in steps], [True, False])
        self.assertEqual(uncovered, [{"line": 3, "text": "nlinarith [sq_nonneg (a - b)]"}])

    def test_a_partial_quote_leaves_the_rest_of_its_line_unexplained(self):
        _, uncovered = px.anchor(PROOF, [step("intro a b"), step("nlinarith")])
        self.assertEqual([u["line"] for u in uncovered], [3])

    def test_a_multi_line_quote_spans_its_lines_and_bullets_need_no_step(self):
        proof = "by\n  constructor\n  · norm_num\n  · norm_num"
        steps, uncovered = px.anchor(proof, [step("constructor\n  · norm_num"), step("norm_num")])
        self.assertEqual(steps[0]["lines"], [2, 3])
        self.assertEqual(steps[1]["lines"], [4, 4])   # the later occurrence, in order
        self.assertEqual(uncovered, [])


class SourceTests(StorageCase):
    def test_the_explained_nodes_are_read_off_the_checked_file(self):
        cited = research.new_node("lemma_c", "c", "∀ x : ℝ, x ^ 2 ≥ 0", citation={"finding_ids": ["F1"]})
        cited.update(confirmed=True)
        lemma = verified_node("lemma_l", "∀ x : ℝ, x ^ 2 + 1 > 0", "by\n  intro x\n  nlinarith [lemma_c x]",
                              deps=["lemma_c"])
        source = lean_runner.source_for("(2:ℝ) ^ 2 + 1 > 0", "by\n  exact lemma_l lemma_c 2",
                                        [cited, lemma])
        goal = verified_node("goal", "(2:ℝ) ^ 2 + 1 > 0", "by\n  exact lemma_l lemma_c 2", deps=["lemma_l"])
        goal["attempts"][0]["source"] = source
        p = {"nodes": [cited, lemma, goal]}
        self.assertEqual(px.source_ids(source), (["lemma_l"], ["lemma_c"]))
        nodes, hypotheses = px.proof_nodes(p, goal)
        self.assertEqual([n["id"] for n in nodes], ["lemma_l", "goal"])
        self.assertEqual([h["id"] for h in hypotheses], ["lemma_c"])

    def test_lean_goals_are_mapped_to_proof_lines(self):
        source = lean_runner.source_for(STATEMENT, PROOF, [])
        header = lean_repl.body_of(source).splitlines().index(
            next(l for l in lean_repl.body_of(source).splitlines() if l.startswith("theorem council_goal"))) + 1
        response = {"tactics": [
            {"tactic": "intro a b", "goals": "⊢ ∀ a b : ℝ, ...", "pos": {"line": header + 2, "column": 4}},
            {"tactic": "nlinarith [sq_nonneg (a - b)]", "goals": "a b : ℝ\n⊢ a ^ 2 + b ^ 2 ≥ 2 * a * b",
             "pos": {"line": header + 3, "column": 4}},
            {"tactic": "inner", "goals": "x", "pos": {"line": header + 3, "column": 20}},   # nested: dropped
            {"tactic": "lemma tactic", "goals": "y", "pos": {"line": 1, "column": 0}}]}    # another theorem
        trace = px.trace_of(source, response)
        self.assertEqual([(t["line"], t["tactic"]) for t in trace],
                         [(2, "intro a b"), (3, "nlinarith [sq_nonneg (a - b)]")])


class ExplainNodeTests(StorageCase):
    async def explain(self, writer_answers, audit=FAITHFUL, trace=None, node=None, project_id="t"):
        node = node or verified_node()
        p = self.project(id=project_id, nodes=[node], status="verified")
        self.log, answers = [], iter(writer_answers)
        writer = seat("claude", lambda s, _: next(answers), self.log)
        auditor = seat("gpt", lambda s, _: audit, self.log)
        response = trace or {"tactics": []}
        with patch("lean_repl.tactic_trace", AsyncMock(return_value=response)):
            result = await px.explain_node(p, {"calls": [], "config": {}}, node, writer, auditor)
        return p, node, result

    async def test_a_faithful_reading_is_stored_without_touching_the_verdict(self):
        p, node, result = await self.explain([GOOD])
        self.assertEqual(result["status"], "checked")
        self.assertEqual((node["status"], node["proof"]), ("verified", PROOF))
        self.assertEqual(result["audit"]["by"], "gpt")
        self.assertEqual(result["proof_sha256"], px.proof_sha(node))
        self.assertIn("검증 대상이 아닙니다", result["notice"])
        systems = [s for _, s, _ in self.log]
        self.assertEqual(systems, [px.EXPLAIN_SYSTEM, px.AUDIT_SYSTEM])
        self.assertEqual([m for m, _, _ in self.log], ["claude", "gpt"])   # audited by another family

    async def test_a_misquoted_step_is_sent_back_once_and_the_better_answer_kept(self):
        bad = explanation(step("intro a b"), step("nlinarith [sq_nonneg (a + b)]"))
        p, node, result = await self.explain([bad, GOOD])
        self.assertTrue(all(s["anchored"] for s in result["steps"]))
        retry = json.loads(self.log[1][2])
        self.assertEqual(retry["quote_check"]["quotes_not_found"], [1])
        self.assertEqual(len([1 for _, s, _ in self.log if s == px.EXPLAIN_SYSTEM]), 2)

    async def test_an_uncorrected_misquote_or_an_unfaithful_audit_is_shown_as_an_issue(self):
        bad = explanation(step("intro a b"), step("nlinarith [sq_nonneg (a + b)]"))
        _, _, result = await self.explain([bad, bad])
        self.assertEqual(result["status"], "issues")
        self.assertFalse(result["steps"][1]["anchored"])
        self.assertEqual(result["uncovered_lines"][0]["line"], 3)
        unfaithful = json.dumps({"faithful": False, "statement_faithful": True,
                                 "issues": [{"step": 1, "problem": "nlinarith의 근거가 틀렸습니다."}]})
        p, node, result = await self.explain([GOOD], audit=unfaithful, project_id="t2")
        self.assertEqual(result["status"], "issues")
        self.assertEqual(node["status"], "verified")

    async def test_lean_goals_reach_the_writer_and_the_auditor(self):
        source = lean_runner.source_for(STATEMENT, PROOF, [])
        lines = lean_repl.body_of(source).splitlines()
        header = next(i for i, l in enumerate(lines) if l.startswith("theorem council_goal")) + 1
        trace = {"tactics": [{"tactic": "intro a b", "goals": "⊢ ∀ (a b : ℝ), a ^ 2 + b ^ 2 ≥ 2 * a * b",
                              "pos": {"line": header + 2, "column": 2}}]}
        _, _, result = await self.explain([GOOD], trace=trace)
        self.assertEqual(result["lean_goals"][0]["line"], 2)
        for _, _, prompt in self.log:
            self.assertEqual(json.loads(prompt)["lean_goals"][0]["tactic"], "intro a b")

    async def test_without_a_lean_worker_the_reading_still_comes_with_a_note(self):
        node = verified_node()
        p = self.project(nodes=[node], status="verified")
        log = []
        writer, auditor = seat("claude", lambda s, _: GOOD, log), seat("gpt", lambda s, _: FAITHFUL, log)
        with patch("lean_repl.tactic_trace", AsyncMock(side_effect=lean_repl.Unavailable("no image"))):
            result = await px.explain_node(p, {"calls": [], "config": {}}, node, writer, auditor)
        self.assertEqual(result["lean_goals"], [])
        self.assertIn("중간 목표", result["lean_goals_note"])

    async def test_a_failed_audit_leaves_the_reading_marked_unaudited(self):
        _, _, result = await self.explain([GOOD], audit="not json")
        self.assertIsNone(result["audit"])
        self.assertEqual(result["status"], "unaudited")


class RunIntegrationTests(StorageCase):
    async def run_goal(self, handler, **req):
        goal = research.new_node("goal", "목표 정리", STATEMENT)
        goal.update(confirmed=True, status="unverified")
        p = self.project(nodes=[goal], status="ready")
        self.log = []
        claude, gpt = seat("claude", handler, self.log), seat("gpt", handler, self.log)
        verify = AsyncMock(return_value={"status": "verified", "log": "ok", "axioms": [],
                                         "source": lean_runner.source_for(STATEMENT, PROOF, []),
                                         "source_sha256": "abc"})
        with patch("proof_orchestrator.get_clients", return_value={"claude": claude, "gpt": gpt}), \
             patch("lean_runner.availability", AsyncMock(return_value={"available": True})), \
             patch("lean_runner.verify", verify), \
             patch("lean_repl.tactic_trace", AsyncMock(return_value={"tactics": []})), \
             patch("theorem_retrieval.search", return_value={"mode": "t", "past_proofs": [], "theorems": []}):
            research.launch(p, RunRequest(survey_first=False, local_prover=False, **req))
            await research.TASKS["t"]
        return storage.get_project("t")

    @staticmethod
    def answers(system, prompt):
        if system == research.PROOF_SYSTEM:
            return json.dumps({"proof": PROOF})
        if system == px.EXPLAIN_SYSTEM:
            return GOOD
        if system == px.AUDIT_SYSTEM:
            return FAITHFUL
        return "검토"

    async def test_a_verified_goal_is_read_back_at_the_end_of_the_run(self):
        p = await self.run_goal(self.answers)
        self.assertEqual((p["status"], p["runs"][-1]["status"]), ("verified", "completed"))
        goal = p["nodes"][0]
        self.assertEqual(goal["explanation"]["status"], "checked")
        self.assertEqual(p["proof_report"]["order"], ["goal"])
        self.assertEqual(p["proof_report"]["status"], "checked")
        self.assertTrue(px.report_current(p))
        roles = [c["role"] for c in p["runs"][-1]["calls"]]
        self.assertTrue(any(r.startswith("자연어 증명 · ") for r in roles))
        markdown = px.markdown(p)
        for text in ("사람이 읽는 증명", "검증 대상이 아닙니다", "nlinarith [sq_nonneg (a - b)]", "교차 검토"):
            self.assertIn(text, markdown)

    async def test_a_failed_reading_never_changes_the_runs_result(self):
        def handler(system, prompt):
            if system == px.EXPLAIN_SYSTEM:
                raise RuntimeError("provider down")
            return self.answers(system, prompt)
        p = await self.run_goal(handler)
        self.assertEqual((p["status"], p["runs"][-1]["status"]), ("verified", "completed"))
        self.assertNotIn("explanation", p["nodes"][0])
        self.assertTrue(any(e["kind"] == "explain" and "검증 결과는 그대로" in e["text"] for e in p["events"]))

    async def test_the_reading_can_be_turned_off(self):
        p = await self.run_goal(self.answers, explain_proof=False)
        self.assertEqual(p["status"], "verified")
        self.assertNotIn(px.EXPLAIN_SYSTEM, [s for _, s, _ in self.log])

    async def test_an_explain_run_on_one_lemma_reuses_nothing_it_need_not_and_keeps_status(self):
        lemma = verified_node("lemma_x")
        goal = research.new_node("goal", "목표", "True", ["lemma_x"])
        goal.update(confirmed=True, status="unverified")
        p = self.project(nodes=[lemma, goal], status="ready")
        self.log = []
        claude, gpt = seat("claude", self.answers, self.log), seat("gpt", self.answers, self.log)
        with patch("proof_orchestrator.get_clients", return_value={"claude": claude, "gpt": gpt}), \
             patch("lean_repl.tactic_trace", AsyncMock(return_value={"tactics": []})):
            research.launch(p, ExplainRequest(target="lemma_x"), kind="explain")
            await research.TASKS["t"]
        p = storage.get_project("t")
        self.assertEqual((p["status"], p["runs"][-1]["status"]), ("ready", "completed"))
        self.assertEqual(p["nodes"][0]["explanation"]["status"], "checked")
        self.assertNotIn("proof_report", p)   # a lemma alone is no report of the goal


class ApiTests(StorageCase):
    def test_only_verified_nodes_are_explained_and_the_report_downloads(self):
        from fastapi.testclient import TestClient
        from main import app
        client = TestClient(app)
        goal = research.new_node("goal", "목표", "True")
        goal.update(confirmed=True, status="unverified")
        self.project(nodes=[goal])
        response = client.post("/api/research/projects/t/explain", json={})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(client.get("/api/research/projects/t/proof-report.md").status_code, 404)
        p = storage.get_project("t")
        node = verified_node()
        node["explanation"] = {"statement_ko": "뜻", "idea": "생각", "steps": [
            {"lean": "intro a b", "text": "잡는다", "uses": [], "anchored": True, "lines": [2, 2]}],
            "uncovered_lines": [], "status": "unaudited", "by": "claude", "audit": None}
        p["nodes"] = [node]
        storage.save_project(p)
        response = client.get("/api/research/projects/t/proof-report.md")
        self.assertEqual(response.status_code, 200)
        self.assertIn("잡는다", response.text)
