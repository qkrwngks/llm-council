import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import lean_runner
import literature
import proof_orchestrator as research
import research_api
import storage
import survey
from proof_types import ReviewRequest, RunRequest, SurveyRequest

ATOM = '''<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/1705.01704v2</id>
    <title>Casas-Alvero Conjecture
      is true</title>
    <summary>The article presents the proof.</summary>
    <published>2017-05-04T04:52:01Z</published>
    <arxiv:comment>Jacob Tsimerman found an irreparable error in the proof</arxiv:comment>
    <author><name>Edward Dobrowolski</name></author>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/math/0605090v1</id>
    <title>Old style id</title><summary>x</summary><published>2006-05-03T00:00:00Z</published>
  </entry>
</feed>'''
TEXT = ("1. Introduction\nThe conjecture is known to hold for polyno-\nmials of degree p^k, see [GLSW07]. "
        "We show that it holds in degree 2p^k for every prime p.\nOur method fails for degree 12.")
PAPER = {"key": "arxiv:0712.3456", "arxiv_id": "0712.3456", "doi": None, "title": "Degree 2p^k",
         "authors": ["A", "B"], "year": 2011, "abstract": "abs", "comment": "", "url": "u",
         "citations": 40, "providers": ["arXiv"], "hits": 2}


class LiteratureTests(unittest.TestCase):
    def test_arxiv_entries_keep_author_comment_and_versionless_ids(self):
        papers = literature.parse_arxiv(ATOM)
        self.assertEqual([p["arxiv_id"] for p in papers], ["1705.01704", "math/0605090"])
        self.assertEqual(papers[0]["title"], "Casas-Alvero Conjecture is true")
        self.assertIn("irreparable error", papers[0]["comment"])
        self.assertEqual(papers[0]["year"], 2017)

    def test_merge_joins_providers_and_counts_query_hits(self):
        a = {**PAPER, "providers": ["arXiv"], "citations": None}
        b = {**PAPER, "key": "arxiv:0712.3456", "providers": ["Semantic Scholar"], "citations": 40}
        c = {**PAPER, "key": "s2:zzz", "arxiv_id": None, "title": "Other paper", "providers": ["Semantic Scholar"]}
        merged = literature.rank(literature.merge([a, b, c]))
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["hits"], 2)
        self.assertEqual(merged[0]["citations"], 40)
        self.assertEqual(merged[0]["providers"], ["Semantic Scholar", "arXiv"])

    def test_quote_check_survives_pdf_line_breaks_but_not_invention(self):
        self.assertTrue(literature.quote_found("known to hold for polynomials of degree p^k", TEXT))
        self.assertTrue(literature.quote_found("We show that it holds in degree 2p^k for every prime p.", TEXT))
        self.assertFalse(literature.quote_found("We show that it holds in every degree.", TEXT))
        self.assertFalse(literature.quote_found("degree 12", TEXT))  # too short to ground anything

    def test_html_text_uses_math_alttext_and_drops_scripts(self):
        html = '<p>Degree <math alttext="2p^{k}"><mi>2</mi></math> holds.</p><script>evil()</script>'
        self.assertEqual(literature.html_text(html), "Degree 2p^{k} holds.")


class CitedSourceTests(unittest.TestCase):
    DEPS = [{"id": "lemma_a", "kind": "cited", "statement": "∀ n : ℕ, n + 0 = n", "depends_on": []},
            {"id": "lemma_c", "statement": "True", "depends_on": [], "proof": "by\n  trivial"},
            {"id": "lemma_b", "statement": "∀ n : ℕ, n + 0 + 0 = n", "depends_on": ["lemma_a", "lemma_c"],
             "proof": "by\n  intro n\n  exact (lemma_a (n + 0)).trans (lemma_a n)"}]

    def test_cited_assumptions_become_binders_of_every_theorem_resting_on_them(self):
        self.assertEqual(lean_runner.cited_requirements(self.DEPS),
                         {"lemma_a": ["lemma_a"], "lemma_c": [], "lemma_b": ["lemma_a"]})
        source = lean_runner.source_for("True", "by\n  trivial", self.DEPS)
        self.assertIn("theorem lemma_c : True", source)
        self.assertIn("theorem lemma_b (lemma_a : ∀ n : ℕ, n + 0 = n) : ∀ n : ℕ, n + 0 + 0 = n", source)
        self.assertIn("theorem council_goal (lemma_a : ∀ n : ℕ, n + 0 = n) : True", source)
        self.assertNotIn("theorem lemma_a", source)

    def test_unbalanced_cited_statement_cannot_smuggle_a_hypothesis(self):
        deps = [{"id": "lemma_x", "kind": "cited", "statement": "True) (h : False", "depends_on": []}]
        with self.assertRaises(ValueError):
            lean_runner.source_for("False", "by\n  exact h", deps)


def fake_client(handler):
    c = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'CLAUDE'})()
    c.complete = AsyncMock(side_effect=handler)
    return c


class StorageCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def project(self, **extra):
        return storage.save_project({**dict(id='t', title='t', problem='Casas-Alvero conjecture', assumptions='',
                                            nodes=[], plan=None, sources=[], reviews=[], runs=[],
                                            events=[], status='draft'), **extra}, new=True)


FINDINGS = {"findings": [
    {"kind": "result", "statement": "p^k 차수에서 성립", "conditions": "char 0",
     "quote": "The conjecture is known to hold for polynomials of degree p^k"},
    {"kind": "result", "statement": "모든 차수에서 성립", "quote": "We prove the conjecture in every degree."},
    {"kind": "barrier", "statement": "12차에서 방법 실패", "quote": "We show that it holds in degree 2p^k for every prime p. Our method fails for degree 12."}]}


class SurveyRunTests(StorageCase):
    async def run_survey(self, handler, req=SurveyRequest(max_papers=1, reader_model=""), candidates=(PAPER,),
                         reader=None):
        p = self.project()
        writer = fake_client(handler)
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer}), \
             patch('models.reader_client', return_value=reader) as make_reader, \
             patch('literature.search', AsyncMock(return_value=([dict(c) for c in candidates], ['HTTPStatusError']))), \
             patch('literature.fetch_text', AsyncMock(return_value=(TEXT, 'full_text'))):
            research.launch(p, req, kind='survey')
            await research.TASKS['t']
        self.make_reader = make_reader
        return storage.get_project('t'), writer

    async def test_cheap_reader_reads_and_planner_only_maps_the_frontier(self):
        def reading(system, prompt):
            if system == survey.QUERY_SYSTEM:
                return json.dumps({"queries": ["q1"]})
            if system == survey.SELECT_SYSTEM:
                return json.dumps({"selected": [{"key": PAPER['key']}]})
            if system == survey.EXTRACT_SYSTEM:
                return json.dumps(FINDINGS)
            raise AssertionError("the reader must not map the frontier")

        def planning(system, prompt):
            self.assertEqual(system, survey.FRONTIER_SYSTEM)
            return json.dumps({"known_results": [{"statement": "p^k", "finding_ids": ["F1"]}], "starting_point": "s"})
        reader = fake_client(reading)
        reader.name = 'Claude (claude-sonnet-5-5)'
        p, planner = await self.run_survey(planning, req=SurveyRequest(max_papers=1), reader=reader)
        self.make_reader.assert_called_once_with('claude-opus-5-5', 'low')
        self.assertEqual(reader.complete.call_count, 3)
        self.assertEqual(planner.complete.call_count, 1)
        self.assertEqual(p['literature']['reader'], 'Claude (claude-sonnet-5-5)')
        self.assertIsNotNone(p['literature']['frontier'])

    async def test_survey_keeps_only_quote_checked_findings_in_the_frontier(self):
        calls = {'select': 0, 'frontier': 0}

        def handler(system, prompt):
            if system == survey.QUERY_SYSTEM:
                return json.dumps({"queries": ["Casas-Alvero conjecture", "polynomial common root derivatives"]})
            if system == survey.SELECT_SYSTEM:
                calls['select'] += 1
                key = 'arxiv:9999.0000' if calls['select'] == 1 else PAPER['key']  # first answer invents a key
                return json.dumps({"selected": [{"key": key, "why": "핵심"}]})
            if system == survey.EXTRACT_SYSTEM:
                self.assertIn(TEXT, json.loads(prompt)['text'])
                return json.dumps(FINDINGS)
            calls['frontier'] += 1
            ids = ["F2"] if calls['frontier'] == 1 else ["F1"]  # F2's quote is fabricated: must be refused
            return json.dumps({"known_results": [{"statement": "p^k", "finding_ids": ids}],
                               "barriers": [{"statement": "12차", "finding_ids": ["F3"]}],
                               "open_problems": [], "starting_point": "p^k 결과에서 출발"})

        p, writer = await self.run_survey(handler)
        lit = p['literature']
        self.assertEqual(p['status'], 'draft')
        self.assertEqual(p['runs'][-1]['kind'], 'survey')
        self.assertEqual([f['quote_verified'] for f in lit['findings']], [True, False, True])
        self.assertEqual(lit['frontier']['known_results'][0]['finding_ids'], ['F1'])
        self.assertEqual(lit['papers'][0]['text_scope'], 'full_text')
        self.assertEqual(lit['status'], 'complete')
        self.assertEqual(lit['search_errors'], ['HTTPStatusError'])
        self.assertEqual(sum(e['kind'] == 'format_retry' for e in p['events']), 2)
        self.assertEqual(survey.checked_finding_ids(p), {'F1', 'F3'})
        planner_view = survey.plan_context(p)
        self.assertEqual([f['id'] for f in planner_view['findings']], ['F1', 'F3'])

    async def test_no_checked_findings_means_no_frontier(self):
        def handler(system, prompt):
            if system == survey.QUERY_SYSTEM:
                return json.dumps({"queries": ["q1"]})
            if system == survey.SELECT_SYSTEM:
                return json.dumps({"selected": [{"key": PAPER['key']}]})
            return json.dumps({"findings": [FINDINGS['findings'][1]]})
        p, writer = await self.run_survey(handler)
        self.assertIsNone(p['literature']['frontier'])
        self.assertIsNone(survey.plan_context(p))
        self.assertEqual(writer.complete.call_count, 3)  # no frontier call

    async def test_candidates_not_read_in_full_are_skimmed_by_abstract(self):
        other = {**PAPER, "key": "arxiv:1111.2222", "arxiv_id": "1111.2222", "title": "Degree 5p^k",
                 "abstract": "We show the conjecture holds for polynomials of degree 5p^k except for some primes.",
                 "comment": "withdrawn: contains a crucial error"}

        def handler(system, prompt):
            if system == survey.QUERY_SYSTEM:
                return json.dumps({"queries": ["q1"]})
            if system == survey.SELECT_SYSTEM:
                return json.dumps({"selected": [{"key": PAPER['key']}]})
            if system == survey.SKIM_SYSTEM:
                self.assertEqual([x['key'] for x in json.loads(prompt)['papers']], [other['key']])
                return json.dumps({"findings": [
                    {"paper": other['key'], "kind": "barrier", "statement": "철회됨", "quote": "withdrawn: contains a crucial error"},
                    {"paper": other['key'], "kind": "result", "statement": "지어냄", "quote": "holds for all degrees without exception"}]})
            if system == survey.EXTRACT_SYSTEM:
                return json.dumps({"findings": [FINDINGS['findings'][0]]})
            return json.dumps({"known_results": [{"statement": "p^k", "finding_ids": ["F1"]}],
                               "starting_point": "s"})
        p, _ = await self.run_survey(handler, candidates=(PAPER, other))
        lit = p['literature']
        self.assertEqual([x['key'] for x in lit['skimmed']], [other['key']])
        by_paper = {(f['paper'], f['statement']): f['quote_verified'] for f in lit['findings']}
        self.assertTrue(by_paper[(other['key'], '철회됨')])   # checked against abstract + comment
        self.assertFalse(by_paper[(other['key'], '지어냄')])
        self.assertTrue(by_paper[(PAPER['key'], 'p^k 차수에서 성립')])
        self.assertIn('Degree 5p^k', survey.plan_context(p)['findings'][0]['paper'] + survey.plan_context(p)['findings'][1]['paper'])

    async def test_papers_already_read_survive_a_timeout(self):
        def handler(system, prompt):
            if system == survey.QUERY_SYSTEM:
                return json.dumps({"queries": ["q1"]})
            if system == survey.SELECT_SYSTEM:
                return json.dumps({"selected": [{"key": PAPER['key']}]})
            if system == survey.EXTRACT_SYSTEM:
                return json.dumps(FINDINGS)
            raise TimeoutError  # the budget runs out while mapping the frontier
        p, _ = await self.run_survey(handler)
        self.assertEqual(p['runs'][-1]['status'], 'timeout')
        self.assertEqual(p['literature']['status'], 'reading')
        self.assertEqual(len(p['literature']['findings']), 3)


LITERATURE = {"papers": [{**PAPER}], "frontier": {"known_results": [], "barriers": [], "open_problems": [],
                                                 "starting_point": "x"},
              "findings": [{"id": "F1", "paper": PAPER['key'], "kind": "result", "statement": "p^k 차수에서 성립",
                            "conditions": "", "quote": "known to hold for polynomials of degree p^k",
                            "location": "Thm 1", "quote_verified": True},
                           {"id": "F2", "paper": PAPER['key'], "kind": "result", "statement": "invented",
                            "conditions": "", "quote": "x", "location": "", "quote_verified": False}]}
PLAN = {"interpretation": "x", "formal_statement": "∀ n : ℕ, n + 0 + 0 = n", "strategies": ["s"],
        "lemmas": [{"id": "lemma_known", "title": "알려진 결과", "statement": "∀ n : ℕ, n + 0 = n",
                    "cited_from": ["F1"]}],
        "goal_dependencies": ["lemma_known"]}


class CitedPlanTests(StorageCase):
    async def test_planner_builds_on_checked_findings_as_cited_assumptions(self):
        p = self.project(literature=LITERATURE)
        bad = {**PLAN, "lemmas": [{**PLAN["lemmas"][0], "cited_from": ["F2"]}]}  # unchecked finding
        writer = fake_client([json.dumps({"reformulations": [{"field": "f", "restatement": "r"}]}),
                              json.dumps(bad), json.dumps(PLAN), '역번역', '반론'])
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(critic='claude', plans=1))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertEqual(p['status'], 'awaiting_review')
        plan_prompt = writer.complete.call_args_list[1].args[1]
        self.assertIn('"literature"', plan_prompt)
        self.assertNotIn('invented', plan_prompt)  # unchecked findings never reach the planner
        self.assertIn('F2', writer.complete.call_args_list[2].args[1])  # the retry names the bad id
        known = p['nodes'][0]
        self.assertEqual(known['kind'], 'cited')
        self.assertEqual(known['citation'][0]['quote'], 'known to hold for polynomials of degree p^k')
        self.assertEqual(known['citation'][0]['paper']['title'], 'Degree 2p^k')
        critic_prompt = writer.complete.call_args_list[4].args[1]
        self.assertIn('인용된 가정의 출처', critic_prompt)

    def cited_project(self):
        nodes = [research.new_node('lemma_known', '알려진 결과', '∀ n : ℕ, n + 0 = n', [],
                                   [{"finding": "F1", "quote": "q"}]),
                 research.new_node('goal', '목표', '∀ n : ℕ, n + 0 + 0 = n', ['lemma_known'])]
        return self.project(nodes=nodes, literature=LITERATURE)

    async def test_review_confirms_cited_node_as_cited_not_unverified(self):
        p = self.cited_project()
        p = research_api.review_statement('t', 'lemma_known', ReviewRequest(
            statement='∀ n : ℕ, n + 0 = n', confirmed=True, version=p['version']))
        self.assertEqual(p['nodes'][0]['status'], 'cited')
        with self.assertRaises(HTTPException) as ctx:
            await research_api.verify_proof('t', 'lemma_known', research_api.ProofRequest(proof='by\n  simp', version=p['version']))
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_goal_resting_on_cited_assumption_is_only_conditionally_verified(self):
        p = self.cited_project()
        for node in p['nodes']:
            node['confirmed'] = True
            node['status'] = research.confirmed_status(node)
        goal = p['nodes'][1]
        context = research.dependency_context(p, goal)
        self.assertEqual(context['verified_dependencies'], [])
        self.assertEqual(context['cited_assumptions']['hypotheses'][0]['id'], 'lemma_known')
        verified = AsyncMock(return_value={'status': 'verified', 'log': 'ok', 'axioms': []})
        with patch('lean_runner.verify', verified):
            await research.verify_attempt(p, goal, 'by\n  intro n\n  exact (lemma_known (n + 0)).trans (lemma_known n)')
        self.assertEqual(verified.call_args.args[2][0]['kind'], 'cited')
        self.assertEqual(goal['conditional_on'], ['lemma_known'])
        self.assertEqual(research.project_status(p), 'conditionally_verified')


if __name__ == '__main__':
    unittest.main()


class ReaderClientTests(unittest.TestCase):
    def test_reader_overrides_model_and_effort_for_that_client_only(self):
        import models
        reader = models.reader_client('claude-sonnet-5-5', 'low')
        self.assertEqual((reader.model_id, reader.api_model(), reader._effort), ('claude', 'claude-sonnet-5-5', 'low'))
        self.assertEqual(models.reader_client('gemini-3.8-flash').model_id, 'gemini')
        with patch.dict(os.environ, {'CLAUDE_MODEL': 'claude-fable-5-2'}):
            self.assertEqual(models.ModelClient('claude').api_model(), 'claude-fable-5-2')
        with self.assertRaises(ValueError):
            models.reader_client('llama-3')
