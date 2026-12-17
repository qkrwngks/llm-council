import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import proof_orchestrator as research
import storage
from proof_types import ReformulationSet, RunRequest

VIEWS = {'reformulations': [
    {'field': '선형대수', 'restatement': '두 벡터의 내적은 노름의 곱 이하', 'key_tools': ['Cauchy-Schwarz'],
     'search_terms': ['inner_mul_le_norm_mul_norm'], 'promise': '한 줄', 'risk': '없음'},
    {'field': '확률', 'restatement': '분산은 0 이상', 'key_tools': ['Jensen'], 'search_terms': ['variance']}]}
PLAN = {'interpretation': 'x', 'formal_statement': '∀ x y : ℝ, 2 * x * y ≤ x ^ 2 + y ^ 2',
        'strategies': ['선형대수: 내적'], 'lemmas': []}


def client(model_id, outputs):
    c = type('Client', (), {'is_mock': False, 'model_id': model_id, 'name': model_id.upper()})()
    c.complete = AsyncMock(side_effect=outputs)
    return c


class ReformulationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def project(self):
        return storage.save_project(dict(id='t', title='t', problem='2xy ≤ x²+y²', assumptions='',
                                         nodes=[], plan=None, sources=[], reviews=[], runs=[],
                                         events=[], status='ready'), new=True)

    def test_schema_bounds(self):
        ReformulationSet.model_validate(VIEWS)
        with self.assertRaises(ValueError):
            ReformulationSet.model_validate({'reformulations': []})
        with self.assertRaises(ValueError):
            ReformulationSet.model_validate({'reformulations': [{'field': 'x', 'restatement': 'y', 'proof': 'z'}]})

    async def run_plan(self, writer, critic, **extra):
        p = self.project()
        if extra:
            p = storage.save_project(p | extra)
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': critic}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(plans=1, survey_first=False))
            await research.TASKS['t']
        return storage.get_project('t')

    async def test_views_are_pooled_and_reach_the_planner(self):
        writer = client('claude', [json.dumps(VIEWS), json.dumps(PLAN)])
        critic = client('gpt', [json.dumps({'reformulations': [VIEWS['reformulations'][1]]}), '역번역', '반론'])
        p = await self.run_plan(writer, critic)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual([v['model'] for v in p['reformulations']], ['claude', 'claude', 'gpt'])
        plan_prompt = writer.complete.call_args_list[1].args[1]
        self.assertIn('inner_mul_le_norm_mul_norm', plan_prompt)
        self.assertEqual(p['runs'][0]['calls'][0]['role'], '관점 전환')

    async def test_a_rerun_reuses_the_views_it_already_has(self):
        kept = [{**VIEWS['reformulations'][0], 'model': 'claude'}]
        writer = client('claude', [json.dumps(PLAN)])
        critic = client('gpt', ['역번역', '반론'])
        p = await self.run_plan(writer, critic, reformulations=kept)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual(p['reformulations'], kept)
        self.assertNotIn('관점 전환', [c['role'] for c in p['runs'][0]['calls']])
        self.assertIn('inner_mul_le_norm_mul_norm', writer.complete.call_args_list[0].args[1])

    async def test_a_replan_keeps_proved_lemmas_and_reuses_their_proofs(self):
        goal_statement = PLAN['formal_statement']
        p = self.project()
        p['nodes'] = [
            {**research.new_node('lemma_sq', '제곱', '∀ x : ℝ, 0 ≤ x ^ 2'), 'status': 'verified', 'confirmed': True,
             'proof': 'by\n  intro x\n  positivity', 'attempts': [{'status': 'verified'}]},
            {**research.new_node('lemma_open', '미해결', '∀ x : ℝ, x ≤ x'), 'confirmed': True, 'status': 'unverified'},
            {**research.new_node('goal', '목표', goal_statement, ['lemma_sq', 'lemma_open']), 'confirmed': True,
             'status': 'unverified'}]
        research.replan(p)
        self.assertEqual(p['formal_statement'], goal_statement)
        self.assertEqual([(n['id'], n['kind']) for n in p['nodes']], [('lemma_sq', 'case')])
        p = storage.save_project(p)
        new_plan = {**PLAN, 'lemmas': [{'id': 'lemma_sq', 'title': '제곱', 'statement': '∀ x : ℝ,  0 ≤ x ^ 2'},
                                       {'id': 'lemma_new', 'title': '새것', 'statement': '∀ x : ℝ, 0 ≤ x ^ 2 + 1'}],
                    'goal_dependencies': ['lemma_sq', 'lemma_new']}
        writer = client('claude', [json.dumps(VIEWS), json.dumps(new_plan)])
        critic = client('gpt', [json.dumps(VIEWS), '역번역', '반론'])
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': critic}), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}):
            research.launch(p, RunRequest(plans=1, survey_first=False, direct_first=False))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertIn('lemma_sq', json.dumps(json.loads(writer.complete.call_args_list[1].args[1])['proved_results']))
        by_id = {n['id']: n for n in p['nodes']}
        self.assertEqual(sorted(by_id), ['goal', 'lemma_new', 'lemma_sq'])         # the old case gave way
        self.assertEqual(by_id['lemma_sq']['status'], 'verified')
        self.assertEqual(by_id['lemma_sq']['reused_from'], 'lemma_sq')
        self.assertIn('positivity', by_id['lemma_sq']['proof'])
        self.assertNotEqual(by_id['lemma_new']['status'], 'verified')

    async def test_the_statement_check_moves_to_a_live_seat_when_the_critic_is_out_of_credit(self):
        writer = client('claude', [json.dumps(VIEWS), json.dumps(PLAN), '역번역', '반론'])
        critic = client('gpt', [json.dumps(VIEWS)])
        with patch('proof_orchestrator.quota_blocked', lambda w: w == 'gpt'):
            p = await self.run_plan(writer, critic)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual(p['reviews'][-1]['model'], 'claude')
        self.assertEqual(critic.complete.await_count, 1)                # only its reformulation

    async def test_malformed_view_is_skipped_not_fatal(self):
        # Malformed twice (first answer + one format retry): skipped. A provider error: no retry.
        writer = client('claude', ['증명 완료!', '여전히 JSON 아님', json.dumps(PLAN)])
        critic = client('gpt', [RuntimeError('rate limit'), '역번역', '반론'])
        p = await self.run_plan(writer, critic)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual(p['reformulations'], [])
        self.assertEqual(sum(e['kind'] == 'reformulation_skipped' for e in p['events']), 2)
        self.assertIn('rejected', writer.complete.call_args_list[1].args[1])
        self.assertNotIn('reformulations', writer.complete.call_args_list[2].args[1])

    async def test_malformed_plan_gets_one_corrective_retry(self):
        bad = {**PLAN, 'lemmas': [{'id': 'ca_degree_two', 'title': 't', 'statement': '1 + 1 = 2'}],
               'goal_dependencies': ['ca_degree_two']}
        good = {**PLAN, 'lemmas': [{'id': 'lemma_degree_two', 'title': 't', 'statement': '1 + 1 = 2'}],
                'goal_dependencies': ['lemma_degree_two']}
        writer = client('claude', [json.dumps(VIEWS), json.dumps(bad), json.dumps(good)])
        critic = client('gpt', [json.dumps(VIEWS), '역번역', '반론'])
        p = await self.run_plan(writer, critic)
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertEqual([n['id'] for n in p['nodes']], ['lemma_degree_two', 'goal'])
        retry_prompt = writer.complete.call_args_list[2].args[1]
        self.assertIn('ca_degree_two', retry_prompt)
        self.assertIn('string_pattern_mismatch', retry_prompt)
        self.assertEqual(sum(e['kind'] == 'format_retry' for e in p['events']), 1)

    def test_cross_domain_retrieval_uses_view_vocabulary(self):
        p = {'reformulations': [{**VIEWS['reformulations'][0], 'model': 'claude'}]}
        with patch('theorem_retrieval.search', return_value={'theorems': [{'name': 'inner_mul_le_norm_mul_norm'}]}) as search:
            hits = research.cross_domain_theorems(p)
        self.assertEqual(hits[0]['name'], 'inner_mul_le_norm_mul_norm')
        self.assertIn('inner_mul_le_norm_mul_norm', search.call_args.args[0])
        self.assertEqual(research.cross_domain_theorems({}), [])


if __name__ == '__main__':
    unittest.main()
