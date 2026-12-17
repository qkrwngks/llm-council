import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import explore
import proof_orchestrator as research
import storage
from proof_types import ExploreRequest

LADDER = {"cases": [
    {"id": "case_deg_two", "title": "2차", "statement": "∀ x : ℝ, 0 ≤ x ^ 2", "why": "가장 쉬운 경우"},
    {"id": "case_false", "title": "틀린 경우", "statement": "∀ x : ℝ, x ^ 2 ≤ 0", "why": "w",
     "numeric": {"variables": ["x"], "claim": "x**2 <= 0 and False"}},
    {"id": "case_hard", "title": "어려운 경우", "statement": "∀ x : ℝ, 0 ≤ x ^ 4", "why": "w"}]}
IDEAS = {"ideas": [
    {"kind": "technique", "text": "제곱으로 묶기", "evidence": ["case_deg_two"]},
    {"kind": "conjecture", "text": "짝수 차수는 모두 된다", "evidence": ["case_deg_two"],
     "statement": "∀ x : ℝ, 0 ≤ x ^ 6"},
    {"kind": "conjecture", "text": "틀린 추측", "evidence": [], "statement": "∀ x : ℝ, x ≤ 0"}]}
REVIEW = {"verdicts": [{"index": 0, "verdict": "trivial", "reason": "r"},
                       {"index": 1, "verdict": "promising", "reason": "r"},
                       {"index": 2, "verdict": "false", "reason": "x = 1"}]}


class ExploreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()
        storage.save_project(dict(id='t', title='t', problem='짝수 거듭제곱은 음이 아니다', assumptions='',
                                  nodes=[], plan=None, sources=[], reviews=[], runs=[], events=[],
                                  status='draft'), new=True)

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    async def round(self, proved):
        self.prompts, self.searched = {}, []

        def handler(system, prompt):
            self.prompts.setdefault(system, []).append(json.loads(prompt))
            return json.dumps({explore.LADDER_SYSTEM: LADDER, explore.PATTERN_SYSTEM: IDEAS,
                               explore.IDEA_REVIEW_SYSTEM: REVIEW}.get(system, {}))

        async def fake_prove(p, run, req, node, *args):
            self.searched.append(node["id"])
            if node["id"] in proved:
                node.update(status="verified", proof="by\n  positivity")
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=handler)

        def screen(spec):
            bad = "False" in spec["claim"]
            return {"status": "counterexample_candidate", "margin": -1.0} if bad else {"status": "no_violation_found"}
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('numeric_screen.screen', side_effect=screen), \
             patch('proof_orchestrator.prove_node', fake_prove):
            research.launch(storage.get_project('t'), ExploreRequest(critic='claude', survey_first=False), kind='explore')
            await research.TASKS['t']
        return storage.get_project('t')

    async def test_a_round_proves_cases_records_reviewed_ideas_and_queues_conjectures(self):
        p = await self.round(proved={"case_deg_two"})
        self.assertEqual(p['runs'][-1]['status'], 'completed', p['events'][-3:])
        by_id = {n['id']: n for n in p['nodes']}
        self.assertIn('margin', by_id['case_false']['refuted'])            # screened out, never searched
        self.assertEqual(sorted(self.searched), ['case_deg_two', 'case_hard'])
        self.assertEqual(by_id['case_deg_two']['status'], 'verified')
        statuses = [(i['kind'], i['status'], i['review']['verdict']) for i in p['ideas']]
        self.assertEqual(statuses, [('technique', 'open', 'trivial'), ('conjecture', 'open', 'promising'),
                                    ('conjecture', 'disputed', 'false')])
        queued = by_id[p['ideas'][1]['node_id']]                            # the promising conjecture
        self.assertEqual((queued['kind'], queued['round'], queued.get('searched')), ('case', 2, None))
        self.assertNotIn('node_id', p['ideas'][2])                           # the disputed one is not
        pattern = self.prompts[explore.PATTERN_SYSTEM][0]
        proved = next(c for c in pattern['cases'] if c['id'] == 'case_deg_two')
        self.assertEqual((proved['result'], proved['lean_proof']), ('proved', 'by\n  positivity'))
        self.assertEqual(p['status'], 'draft')                               # cases are no plan, no verdict

    async def test_the_next_round_searches_only_new_cases_and_sees_the_ledger(self):
        await self.round(proved={"case_deg_two"})
        LADDER2 = {"cases": [{"id": "case_deg_two", "title": "중복 id", "statement": "∀ x : ℝ, 0 ≤ x ^ 8"}]}
        with patch.dict(LADDER, LADDER2):
            p = await self.round(proved={"case_i2"})
        self.assertEqual(sorted(self.searched), ['case_deg_two_2', 'case_i2'])   # old cases are not retried
        ladder_prompt = self.prompts[explore.LADDER_SYSTEM][0]
        self.assertEqual([i['status'] for i in ladder_prompt['ideas']], ['open', 'open', 'disputed'])
        self.assertEqual(next(i for i in p['ideas'] if i['id'] == 'I2')['status'], 'proved')
        self.assertEqual(p['explore_round'], 2)

    async def test_planning_after_exploration_keeps_the_cases(self):
        await self.round(proved=set())
        p = storage.get_project('t')
        plan = {"interpretation": "x", "formal_statement": "∀ x : ℝ, 0 ≤ x ^ 2", "strategies": ["s"],
                "lemmas": [], "goal_dependencies": []}
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=lambda s, _: json.dumps(plan) if s == research.PLAN_SYSTEM else "검토")
        from proof_types import RunRequest
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(critic='claude', survey_first=False, plans=1))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual(sum(n.get('kind') == 'case' for n in p['nodes']), 4)   # 3 rungs + 1 queued conjecture
        self.assertEqual(p['nodes'][-1]['id'], 'goal')


    async def test_every_seat_plans_at_once_and_reviews_cross_families(self):
        def seat(name, ladder, ideas):
            def handler(system, prompt):
                return json.dumps({explore.LADDER_SYSTEM: ladder, explore.PATTERN_SYSTEM: ideas,
                                   explore.IDEA_REVIEW_SYSTEM: {"verdicts": [{"index": 0, "verdict": "promising",
                                                                              "reason": name}]}}.get(system, {}))
            c = type('Client', (), {'is_mock': False, 'model_id': name, 'name': name.upper()})()
            c.complete = AsyncMock(side_effect=handler)
            return c
        rung = lambda i, st: {"id": f"case_{i}", "title": i, "statement": st, "why": "w"}
        claude = seat('claude', {"cases": [rung("a", "∀ x : ℝ, 0 ≤ x ^ 2"), rung("b", "∀ x : ℝ, 0 ≤ x ^ 4")]},
                      {"ideas": [{"kind": "technique", "text": "claude 생각", "evidence": []}]})
        gpt = seat('gpt', {"cases": [rung("c", "∀ x : ℝ, 0 ≤ x ^ 2"), rung("d", "∀ x : ℝ, 0 ≤ x ^ 6")]},
                   {"ideas": [{"kind": "obstacle", "text": "gpt 생각", "evidence": []}]})

        async def fake_prove(p, run, req, node, *args):
            pass
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude, 'gpt': gpt}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('proof_orchestrator.quota_blocked', lambda w: None), \
             patch('proof_orchestrator.prove_node', fake_prove):
            research.launch(storage.get_project('t'), ExploreRequest(critic='gpt', search_writers=['gpt'], cases=3,
                                                                     survey_first=False), kind='explore')
            await research.TASKS['t']
        p = storage.get_project('t')
        rungs = [(n['statement'], n['by']) for n in p['nodes'] if n.get('round') == 1]
        self.assertEqual(rungs, [("∀ x : ℝ, 0 ≤ x ^ 2", 'claude'), ("∀ x : ℝ, 0 ≤ x ^ 4", 'claude'),
                                 ("∀ x : ℝ, 0 ≤ x ^ 6", 'gpt')])     # in turns, the duplicate x^2 once
        self.assertEqual([(i['by'], i['review']['by'], i['review']['reason']) for i in p['ideas']],
                         [('claude', 'gpt', 'gpt'), ('gpt', 'claude', 'claude')])


    async def test_a_round_that_spends_its_proof_budget_still_reads_patterns(self):
        async def costly_prove(p, run, req, node, *args):
            if not any(c.get('role') == 'spent' for c in run['calls']):   # $40 once: over 80% of $50
                run['calls'].append({'role': 'spent', 'usage': [{'model': 'claude-fable-5-2', 'input_tokens': 0,
                                                                 'output_tokens': 10 ** 6}]})
            await research.model_call(p, run, args[0], 'x', 'x', 'x')   # refused: over the proof phase's cap
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=lambda system, prompt: json.dumps(
            {explore.LADDER_SYSTEM: LADDER, explore.PATTERN_SYSTEM: IDEAS, explore.IDEA_REVIEW_SYSTEM: REVIEW}.get(system, {})))
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}), \
             patch('proof_orchestrator.prove_node', costly_prove):
            research.launch(storage.get_project('t'), ExploreRequest(critic='claude', survey_first=False,
                                                                     max_cost_usd=50), kind='explore')
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertTrue(any('패턴 읽기로 넘어갑니다' in e['text'] for e in p['events']), [e['text'][:120] for e in p['events'][-6:]])
        self.assertEqual(len(p['ideas']), 3, [(e['kind'], e['text'][:150]) for e in p['events'][-5:]])
        self.assertEqual(p['runs'][-1]['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
