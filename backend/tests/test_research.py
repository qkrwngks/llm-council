import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import lean_runner
import proof_orchestrator as research
import storage
from proof_types import Plan, RunRequest


class LeanBoundaryTests(unittest.TestCase):
    def test_rejects_unfinished_and_injected_code(self):
        for code in ['by\n  sorry', 'by\n  admit', 'by\n  native_decide',
                     'by\n  run_tac pure ()', 'by\n  exact True.intro\naxiom bad : False',
                     'by\n  exact True.intro\n#print axioms council_goal',
                     'by\n  exact (by sorry)', 'by\n  exact True.intro --comment']:
            with self.subTest(code=code), self.assertRaises(ValueError):
                lean_runner.source_for('True', code, [])

    def test_fixed_goal_and_dependencies(self):
        source = lean_runner.source_for('∀ n : ℕ, n + 0 = n', 'by\n  intro n\n  rfl', [])
        self.assertIn('set_option autoImplicit false', source)
        self.assertIn('theorem council_goal : ∀ n : ℕ, n + 0 = n :=', source)
        self.assertEqual(source.count('#print axioms council_goal'), 1)
        for statement in ['True := by trivial', 'True\naxiom bad : False', 'by trivial', 'True /-']:
            with self.assertRaises(ValueError):
                lean_runner.source_for(statement, 'by\n  trivial', [])

    def test_requires_axiom_evidence_and_allowed_transitive_axioms(self):
        cases = [
            (0, "'council_goal' does not depend on any axioms", 'verified'),
            (0, "'council_goal' depends on axioms: [propext, Classical.choice, Quot.sound]", 'verified'),
            (0, "'council_goal' depends on axioms: [sorryAx]", 'rejected'),
            (0, "'council_goal' depends on axioms: [myCustomAxiom]", 'rejected'),
            (0, "'council_goal' depends on axioms: [Lean.ofReduceBool]", 'rejected'),
            (0, 'no output', 'failed'),
            (1, "'council_goal' does not depend on any axioms", 'failed'),
        ]
        for code, log, status in cases:
            with self.subTest(log=log):
                self.assertEqual(lean_runner.parse_result(code, log)['status'], status)

    def test_plan_rejects_cycles_and_model_verification_claims(self):
        base = dict(interpretation='test', formal_statement='True', strategies=['test'])
        with self.assertRaises(ValueError):
            Plan(**base, lemmas=[dict(id='lemma_a', title='A', statement='True', depends_on=['lemma_a'])])
        with self.assertRaises(ValueError):
            Plan(**base, status='verified')
        with self.assertRaises(ValueError):
            Plan(**base, goal_dependencies=['missing'])


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def project(self, nodes=None):
        return storage.save_project(dict(id='test', title='test', problem='n+0=n', assumptions='',
                                         nodes=nodes or [], plan=None, sources=[], reviews=[], runs=[],
                                         events=[], status='ready'), new=True)

    async def test_unavailable_is_never_verified(self):
        node = research.new_node('goal', 'goal', 'True'); node['confirmed'] = True
        p = self.project([node])
        with patch('lean_runner.availability', AsyncMock(return_value={'available': False, 'reason': 'offline'})):
            result = await research.verify_attempt(p, node, 'by\n  trivial')
        self.assertEqual(result['status'], 'unavailable')
        saved = storage.get_project('test')
        self.assertEqual(saved['nodes'][0]['status'], 'unverified')
        self.assertIsNone(saved['nodes'][0]['proof'])
        self.assertIn('source_sha256', saved['nodes'][0]['attempts'][0])

    async def test_repair_uses_previous_diagnostic_and_checkpoints(self):
        node = research.new_node('goal', 'goal', 'True'); node['confirmed'] = True
        p = self.project([node])
        writer = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        writer.complete = AsyncMock(side_effect=[json.dumps({'proof': 'by\n  rfl'}), json.dumps({'proof': 'by\n  trivial'})])
        critic = type('Client', (), {'is_mock': False, 'model_id': 'gpt', 'name': 'GPT'})()
        critic.complete = AsyncMock(return_value='검증 필요')
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': critic}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('lean_runner.verify', AsyncMock(side_effect=[
                 {'status': 'failed', 'log': 'rfl tactic failed'}, {'status': 'verified', 'log': 'checked', 'axioms': []}])):
            # explain_proof=False: this counts the search's calls, not the reading that follows it
            research.launch(p, RunRequest(max_attempts=2, engine='whole', direct_first=False, survey_first=False,
                                          explain_proof=False))
            await research.TASKS['test']
        p = storage.get_project('test')
        self.assertEqual(p['status'], 'verified')
        self.assertEqual(len(p['nodes'][0]['attempts']), 2)
        self.assertIn('rfl tactic failed', writer.complete.call_args_list[1].args[1])
        self.assertEqual(len(p['runs'][0]['calls']), 3)

    async def repair(self, answers, critic_answer='검증 필요'):
        node = research.new_node('goal', 'goal', 'True'); node['confirmed'] = True
        p = self.project([node])
        writer = type('Client', (), {'is_mock': False, 'model_id': 'gemini', 'name': 'Gemini'})()
        writer.complete = AsyncMock(side_effect=answers)
        critic = type('Client', (), {'is_mock': False, 'model_id': 'gpt', 'name': 'GPT'})()
        critic.complete = AsyncMock(side_effect=[critic_answer])
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': critic}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('lean_runner.verify', AsyncMock(return_value={'status': 'verified', 'log': 'ok', 'axioms': []})):
            research.launch(p, RunRequest(max_attempts=2, engine='whole', direct_first=False, survey_first=False))
            await research.TASKS['test']
        return storage.get_project('test')

    async def test_an_empty_or_failed_model_answer_costs_one_attempt_not_the_node(self):
        for first in (ValueError('Gemini가 빈 응답을 반환했습니다.'), json.dumps({'proof': ''})):
            p = await self.repair([first, json.dumps({'proof': 'by\n  trivial'})])
            self.assertEqual(p['status'], 'verified', first)
            self.assertTrue(any(e['kind'] == 'invalid_output' for e in p['events']))
            self.tearDown(); self.setUp()   # a fresh database for the next case

    async def test_a_refused_critique_does_not_drop_the_node(self):
        p = await self.repair([json.dumps({'proof': 'by\n  trivial'})],
                              critic_answer=RuntimeError('Claude가 요청을 거절했습니다 (fallback 모델 포함).'))
        self.assertEqual(p['status'], 'verified')
        self.assertTrue(any(e['kind'] == 'critique_skipped' for e in p['events']))

    async def test_mock_cannot_propose_or_certify(self):
        p = self.project()
        mock = type('Client', (), {'is_mock': True, 'model_id': 'claude'})()
        with patch('proof_orchestrator.get_clients', return_value={'claude': mock, 'gpt': mock}):
            research.launch(p, RunRequest(plans=1, survey_first=False))
            await research.TASKS['test']
        p = storage.get_project('test')
        self.assertEqual(p['status'], 'blocked')
        self.assertEqual(p['nodes'], [])
        self.assertEqual(p['runs'][0]['status'], 'failed')

    async def test_plan_requires_human_review(self):
        p = self.project()
        writer = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        writer.complete = AsyncMock(return_value=json.dumps(dict(interpretation='True', formal_statement='True', strategies=['trivial'])))
        critic = type('Client', (), {'is_mock': False, 'model_id': 'gpt', 'name': 'GPT'})()
        critic.complete = AsyncMock(return_value='모든 증명이 맞다')
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': critic}), \
             patch('lean_runner.verify', AsyncMock()) as verify:
            research.launch(p, RunRequest(plans=1, survey_first=False))
            await research.TASKS['test']
        p = storage.get_project('test')
        self.assertEqual(p['status'], 'awaiting_review')
        self.assertFalse(p['nodes'][0]['confirmed'])
        verify.assert_not_called()

    async def test_stop_preserves_history(self):
        p = self.project()
        writer = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        started = asyncio.Event()
        async def slow(*args):
            started.set()
            await asyncio.sleep(30)
        writer.complete = slow
        with patch('proof_orchestrator.get_clients', return_value={'claude': writer, 'gpt': writer}):
            research.launch(p, RunRequest(plans=1, survey_first=False))
            task = research.TASKS['test']
            await started.wait()
            task.cancel(); await task
        p = storage.get_project('test')
        self.assertEqual(p['status'], 'interrupted')
        self.assertEqual(p['runs'][0]['calls'][0]['status'], 'interrupted')
        self.assertNotIn('test', research.TASKS)

    def test_dependencies_and_optimistic_lock(self):
        dep = research.new_node('lemma_a', 'A', 'True')
        goal = research.new_node('goal', 'Goal', 'True', ['lemma_a'])
        p = self.project([dep, goal])
        with self.assertRaises(ValueError):
            research.dependencies(p, goal)
        dep.update(confirmed=True, status='verified', proof='by\n  trivial')
        self.assertEqual(research.dependencies(p, goal), [dep])
        storage.save_project(p)
        with self.assertRaises(ValueError):
            storage.save_project(p)

    def test_restart_recovers_incomplete_verification(self):
        node = research.new_node('goal', 'Goal', 'True')
        node.update(status='checking', attempts=[{'status': 'checking'}])
        p = self.project([node]); p['status'] = 'running'
        p['runs'] = [{'status': 'running', 'calls': [{'status': 'running'}]}]
        storage.save_project(p)
        storage.recover_projects()
        p = storage.get_project('test')
        self.assertEqual(p['status'], 'interrupted')
        self.assertEqual(p['nodes'][0]['attempts'][0]['status'], 'interrupted')
        self.assertEqual(p['runs'][0]['calls'][0]['status'], 'interrupted')


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'api.db')
        from main import app
        storage.init_db(); storage.init_research()
        from fastapi.testclient import TestClient
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def test_create_review_lock_and_export(self):
        response = self.client.post('/api/research/projects', json={'problem': 'Truth', 'formal_statement': 'True'})
        self.assertEqual(response.status_code, 201)
        p = response.json(); root = '/api/research/projects/' + p['id']
        response = self.client.post(root + '/nodes/goal/verify', json={'proof': 'by\n  trivial', 'version': p['version']})
        self.assertEqual(response.status_code, 409)
        p = self.client.post(root + '/nodes/goal/review', json={'statement': 'True', 'confirmed': True, 'version': p['version']}).json()
        self.assertEqual(p['status'], 'ready')
        self.assertEqual(self.client.post(root + '/nodes/goal/review', json={'statement': 'False', 'confirmed': True, 'version': p['version']}).status_code, 409)
        self.assertEqual(self.client.get(root + '/export').json()['nodes'][0]['statement'], 'True')
        self.assertEqual(self.client.get('/api/research/projects').status_code, 200)
        self.assertEqual(self.client.get('/api/conversations').status_code, 200)

    def test_researcher_guidance_is_stored_and_reaches_every_prompt(self):
        p = self.client.post('/api/research/projects', json={'problem': 'Truth'}).json()
        root = '/api/research/projects/' + p['id']
        p = self.client.put(root + '/guidance', json={'text': '  ζ = 1/(1-a)로 바꾸세요  '}).json()
        self.assertEqual(p['guidance'], 'ζ = 1/(1-a)로 바꾸세요')
        brief = research.brief(p)
        self.assertEqual(brief['researcher_guidance']['text'], p['guidance'])
        self.assertIn('not', brief['researcher_guidance']['note'])            # a route, not a proof
        self.assertNotIn('researcher_guidance', research.brief({**p, 'guidance': ''}))

    def test_a_second_server_on_the_same_database_does_not_touch_running_projects(self):
        p = self.client.post('/api/research/projects', json={'problem': 'Truth'}).json()
        storage.save_project(storage.get_project(p['id']) | {'status': 'running'})
        from fastapi.testclient import TestClient
        from main import app
        with self.assertRaises(RuntimeError):
            with TestClient(app):
                pass
        self.assertEqual(storage.get_project(p['id'])['status'], 'running')   # not "recovered"

    def test_a_hard_lemma_can_be_split_into_reviewed_sub_lemmas(self):
        p = self.client.post('/api/research/projects', json={'problem': 'Truth', 'formal_statement': 'True'}).json()
        root = '/api/research/projects/' + p['id']
        body = {'id': 'lemma_piece', 'title': '조각', 'statement': '1 + 1 = 2', 'parent': 'goal'}
        p = self.client.post(root + '/nodes', json=body).json()
        by_id = {n['id']: n for n in p['nodes']}
        self.assertEqual(by_id['lemma_piece']['status'], 'awaiting_review')
        self.assertFalse(by_id['lemma_piece']['confirmed'])
        self.assertIn('lemma_piece', by_id['goal']['depends_on'])
        self.assertEqual(self.client.post(root + '/nodes', json=body).status_code, 409)          # same id
        bad = body | {'id': 'lemma_bad', 'statement': 'True := by sorry'}
        self.assertEqual(self.client.post(root + '/nodes', json=bad).status_code, 422)
        self.assertEqual(self.client.post(root + '/nodes', json=body | {'id': 'lemma_x', 'parent': 'nope'}).status_code, 404)
        # A new sub-lemma may cite existing lemmas, but never its own parent.
        p = self.client.post(root + '/nodes', json=body | {'id': 'lemma_more', 'uses': ['lemma_piece']}).json()
        self.assertEqual(next(n for n in p['nodes'] if n['id'] == 'lemma_more')['depends_on'], ['lemma_piece'])
        self.assertEqual(self.client.post(root + '/nodes', json=body | {'id': 'lemma_y', 'uses': ['goal']}).status_code, 422)
        self.assertEqual(self.client.post(root + '/nodes', json=body | {'id': 'lemma_z', 'uses': ['lemma_nope']}).status_code, 404)

    def test_input_validation(self):
        self.assertEqual(self.client.post('/api/research/projects', json={'problem': ' '}).status_code, 422)
        self.assertEqual(self.client.get('/api/research/projects/missing').status_code, 404)
        self.assertEqual(self.client.post('/api/research/projects', json={'problem': 'test', 'formal_statement': 'True := by sorry'}).status_code, 422)


if __name__ == '__main__':
    unittest.main()
