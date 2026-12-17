import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import council_bench
import proof_orchestrator as research
import storage
from proof_types import RunRequest

PROBLEM = {"id": "p", "tier": "easy", "problem": "x", "statement": "∀ n : ℕ, n + 0 = n"}
PLAN = {"interpretation": "x", "formal_statement": "∀ n : ℕ, n + 0 = n", "strategies": ["s"],
        "lemmas": [{"id": "lemma_a", "title": "a", "statement": "True"}], "goal_dependencies": ["lemma_a"]}


class CouncilArmTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'bench.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    async def arm(self, outcome):
        claude = type('Client', (), {'is_mock': False, 'model_id': 'claude', 'name': 'Claude'})()
        claude.complete = AsyncMock(side_effect=lambda s, _: json.dumps(PLAN) if s == research.PLAN_SYSTEM else "검토")
        self.searched = []

        async def fake_prove(p, run, req, node, *args):
            self.searched.append(node["id"])
            if outcome(node["id"]):
                node.update(status="verified", proof="by\n  trivial")
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('numeric_screen.screen', return_value={'status': 'no_violation_found'}), \
             patch('proof_orchestrator.prove_node', fake_prove):
            return await council_bench.council_arm(PROBLEM, RunRequest(critic='claude', plans=1, survey_first=False), cap=5, seconds=600)

    async def test_the_council_arm_plans_confirms_and_proves_until_the_goal_is_verified(self):
        row = await self.arm(lambda _id: True)
        self.assertTrue(row['verified'])
        self.assertEqual(self.searched, ['lemma_a', 'goal'])
        self.assertEqual((row['runs'], row['lemmas_verified']), (2, 1))
        p = storage.get_project(row['project'])
        self.assertEqual(p['nodes'][-1]['statement'], PROBLEM['statement'])   # the fixed goal

    async def test_the_council_arm_gives_up_after_runs_without_progress(self):
        row = await self.arm(lambda _id: False)
        self.assertFalse(row['verified'])
        self.assertEqual(row['runs'], 1 + council_bench.STALE_RUNS)


class SummaryTests(unittest.TestCase):
    def test_paired_comparison(self):
        rows = [{"id": "a", "tier": "easy", "arm": "raw", "verified": False, "cost_usd": 0.5, "seconds": 10},
                {"id": "a", "tier": "easy", "arm": "council", "verified": True, "cost_usd": 0.8, "seconds": 30},
                {"id": "b", "tier": "hard", "arm": "raw", "verified": True, "cost_usd": 0.2, "seconds": 5},
                {"id": "b", "tier": "hard", "arm": "council", "verified": True, "cost_usd": 0.4, "seconds": 9}]
        summary = council_bench.summarize(rows)
        self.assertEqual(summary["paired"]["council_only"], ["a"])
        self.assertEqual(summary["council/all"]["verified"], 2)
        self.assertEqual(summary["raw/all"]["cost_per_verified"], 0.7)
        self.assertIn("| council/all | 2/2 |", council_bench.markdown(summary))


if __name__ == '__main__':
    unittest.main()
