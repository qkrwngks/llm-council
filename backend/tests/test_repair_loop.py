import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import lean_name_lookup
import proof_orchestrator as research
import storage


def writer(outputs):
    c = type('Client', (), {'is_mock': False, 'model_id': 'math', 'name': 'Math'})()
    c.complete = AsyncMock(side_effect=outputs)
    return c


HINTS = {'theorems': [{'name': 'Real.log_le_sub_one_of_pos', 'declaration': 'theorem log_le_sub_one_of_pos'}],
         'name_checks': [{'requested': 'abs_sub', 'status': 'missing', 'matches': []},
                         {'requested': 'Real.add_le_add', 'status': 'missing', 'matches': []},
                         {'requested': 'Real.log_le_sub_one_of_pos', 'status': 'found', 'matches': ['Real.log_le_sub_one_of_pos']},
                         {'requested': '라그랑주', 'status': 'invalid', 'matches': []}],
         'omitted': [], 'notice': 'index notice', 'mode': 'source_index'}


class NameSuggestionTests(unittest.TestCase):
    def test_globals_from_last_proof_and_views_but_not_locals_or_tactics(self):
        p = {'reformulations': [{'key_tools': ['Real.log_le_sub_one_of_pos', '라그랑주 항등식'], 'search_terms': ['sq_nonneg']}]}
        node = {'statement': '∀ x : ℝ, 0 < x → Real.log x ≤ x - 1'}
        last = [{'proof': 'by\n  intro x hx\n  have h_one := hx.le\n  exact Real.add_le_add h_one\n  nlinarith [sq_nonneg x]'}]
        names = research.suggested_names(p, node, last)
        self.assertIn('Real.add_le_add', names)
        self.assertIn('sq_nonneg', names)
        self.assertNotIn('hx.le', names)
        self.assertNotIn('h_one', names)
        self.assertFalse({'nlinarith', '라그랑주 항등식', 'Real.log'} & set(names))

    def test_name_validation_blocks_anything_but_identifiers(self):
        for bad in ['x; #eval 1', 'sorry', 'a b', 'Nat.by', '«x»', 'x' * 200, 3]:
            self.assertFalse(lean_name_lookup.valid_name(bad), bad)
        self.assertTrue(lean_name_lookup.valid_name("Nat.succ_le_iff'"))


class RepairLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()
        node = research.new_node('goal', 'goal', '∀ x : ℝ, 0 < x → Real.log x ≤ x - 1'); node['confirmed'] = True
        self.p = storage.save_project(dict(id='t', title='t', problem='log', assumptions='', nodes=[node], plan=None,
                                           sources=[], reviews=[], runs=[{'calls': []}], events=[], status='ready'), new=True)

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    async def run_loop(self, model, verify, use_hints=True, budget=3):
        node = self.p['nodes'][0]
        lookup = AsyncMock(return_value={'abs_sub': {'status': 'exists', 'type': '|a - b| ≤ |a| + |b|'},
                                         'Real.add_le_add': {'status': 'unknown'}})
        with patch('premise_hints.build_hints', return_value=HINTS) as hints, \
             patch('lean_name_lookup.check_names', lookup), \
             patch('theorem_retrieval.search', return_value={'theorems': [], 'past_proofs': [], 'mode': 'test'}), \
             patch('lean_runner.verify', AsyncMock(side_effect=verify)):
            diagnostics = []
            await research.repair_loop(self.p, self.p['runs'][0], node, model, diagnostics=diagnostics,
                                       attempted_keys=set(), budget=budget, use_hints=use_hints)
        return node, diagnostics, hints, lookup

    async def test_index_missing_names_go_to_lean_and_are_labeled(self):
        model = writer([json.dumps({'proof': 'by\n  intro x hx\n  exact Real.add_le_add hx'}),
                        json.dumps({'proof': 'by\n  intro x hx\n  have h := Real.log_le_sub_one_of_pos hx\n  linarith'})])
        node, diagnostics, hints, lookup = await self.run_loop(model, [
            {'status': 'failed', 'log': "unknown constant 'Real.add_le_add'"},
            {'status': 'verified', 'log': 'ok', 'axioms': []}])
        self.assertEqual(node['status'], 'verified')
        lookup.assert_awaited_with(['abs_sub', 'Real.add_le_add'])
        second = json.loads(node['attempts'][1]['search']['prompt'])
        checks = {c['name']: c for c in second['name_checks']['names']}
        self.assertEqual(checks['Real.add_le_add']['lean_check'], 'unknown')
        self.assertEqual(checks['abs_sub']['lean_check'], 'exists')
        self.assertNotIn('lean_check', checks['Real.log_le_sub_one_of_pos'])
        self.assertTrue(all(c['source'] == 'model_suggested' for c in checks.values()))
        self.assertNotIn('라그랑주', checks)
        self.assertNotIn('verified_dependencies', second['retrieval_hints'])
        self.assertEqual(second['verified_dependencies'], [])
        # The first prompt is preserved as it was: no names learned later leak back into it.
        first = json.loads(node['attempts'][0]['search']['prompt'])
        self.assertEqual(first['previous_attempts'], [])
        self.assertEqual(node['attempts'][0]['search']['system_sha256'], research.PROOF_SYSTEM_SHA256)

    async def test_duplicate_is_not_reverified_and_unavailable_stops(self):
        same = json.dumps({'proof': 'by\n  intro x hx\n  linarith'})
        model = writer([same, same, json.dumps({'proof': 'by\n  intro x hx\n  simp'})])
        node, diagnostics, _, _ = await self.run_loop(model, [
            {'status': 'failed', 'log': 'linarith failed'}, {'status': 'unavailable', 'log': 'docker down'}])
        self.assertEqual([a['status'] for a in node['attempts']], ['failed', 'unavailable'])
        self.assertNotEqual(node['status'], 'verified')

    async def test_first_attempt_greedy_retries_seeded(self):
        import models
        seen = []
        async def complete(system, prompt):
            seen.append(dict(models.GENERATION_OPTIONS.get()))
            return json.dumps({'proof': f'by\n  intro x hx\n  nlinarith [sq_nonneg {len(seen)}]'})
        model = writer([]); model.complete = complete
        node = self.p['nodes'][0]
        with patch('theorem_retrieval.search', return_value={'theorems': [], 'past_proofs': [], 'mode': 't'}), \
             patch('lean_runner.verify', AsyncMock(return_value={'status': 'failed', 'log': 'linarith failed'})):
            await research.repair_loop(self.p, self.p['runs'][0], node, model, diagnostics=[], attempted_keys=set(),
                                       budget=3, use_hints=False, retry_sampling={'temperature': 0.8, 'seed': 100})
        self.assertEqual(seen, [{}, {'temperature': 0.8, 'seed': 101}, {'temperature': 0.8, 'seed': 102}])
        self.assertEqual(models.GENERATION_OPTIONS.get(), {})

    async def test_hints_off_sends_no_retrieval_or_name_checks(self):
        model = writer([json.dumps({'proof': 'by\n  intro x hx\n  linarith'})])
        node, _, hints, lookup = await self.run_loop(model, [{'status': 'failed', 'log': 'linarith failed'}],
                                                     use_hints=False, budget=1)
        prompt = json.loads(node['attempts'][0]['search']['prompt'])
        self.assertNotIn('retrieval_hints', prompt)
        self.assertNotIn('name_checks', prompt)
        hints.assert_not_called(); lookup.assert_not_called()


if __name__ == '__main__':
    unittest.main()


class ParallelRepairTests(unittest.IsolatedAsyncioTestCase):
    """Wider search: chains share candidates, stop at the first Lean success, and a
    late failing check never undoes a verified node."""
    setUp = RepairLoopTests.setUp
    tearDown = RepairLoopTests.tearDown

    async def run_parallel(self, writers, verify, chains=3, budget=2):
        node = self.p['nodes'][0]
        with patch('premise_hints.build_hints', return_value=HINTS), \
             patch('lean_name_lookup.check_names', AsyncMock(return_value={})), \
             patch('theorem_retrieval.search', return_value={'theorems': [], 'past_proofs': [], 'mode': 'test'}), \
             patch('lean_runner.verify', AsyncMock(side_effect=verify)):
            await research.parallel_repair(self.p, self.p['runs'][0], node, writers, chains=chains,
                                           diagnostics=[], attempted_keys=set(), budget=budget)
        return node

    async def test_first_success_stops_other_chains_and_is_kept(self):
        import asyncio
        good = json.dumps({'proof': 'by\n  intro x hx\n  exact Real.log_le_sub_one_of_pos hx'})
        bad = json.dumps({'proof': 'by\n  intro x hx\n  linarith'})

        async def verify(statement, proof, deps):
            if 'exact' in proof:
                return {'status': 'verified', 'log': 'ok', 'axioms': []}
            await asyncio.sleep(0.05)  # a slower failing check finishes after the success
            return {'status': 'failed', 'log': 'linarith failed'}

        fast, slow = writer([good]), writer([bad, bad, bad])
        fast.name, slow.name = 'A', 'B'
        node = await self.run_parallel([slow, fast], verify, chains=2)
        self.assertEqual(node['status'], 'verified')
        self.assertIn('exact', node['proof'])
        proofs = [a['proof'] for a in node['attempts']]
        self.assertEqual(len(proofs), len(set(proofs)))  # no candidate verified twice

    async def test_chains_rotate_writers_and_strategies(self):
        seen = []

        def make(name):
            w = writer([json.dumps({'proof': f'by\n  intro x hx\n  nlinarith [{name}{i}]'}) for i in range(3)])
            w.name = name
            original = w.complete

            async def complete(system, user):
                seen.append((name, json.loads(user)['next_action']['strategy_index']))
                return await original(system, user)
            w.complete = complete
            return w

        await self.run_parallel([make('A'), make('B')], lambda *a: {'status': 'failed', 'log': 'nlinarith failed'},
                                chains=3, budget=1)
        self.assertEqual(sorted(n for n, _ in seen), ['A', 'A', 'B'])
        self.assertEqual(len({i for _, i in seen}), 3)


class SharedNameCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_callers_share_one_lean_run(self):
        import asyncio
        lean_name_lookup._cache.clear()
        calls = []

        async def fake_run(source, *, timeout):
            calls.append(source)
            await asyncio.sleep(0.02)
            return 0, '@abs_sub : ∀ (a b : ℤ), |a - b| ≤ |a| + |b|\n'

        with patch('lean_runner.run_lean', fake_run):
            a, b = await asyncio.gather(lean_name_lookup.check_names(['abs_sub']),
                                        lean_name_lookup.check_names(['abs_sub']))
        self.assertEqual(len(calls), 1)
        self.assertEqual(a['abs_sub']['status'], 'exists')
        self.assertEqual(b, a)
        lean_name_lookup._cache.clear()
