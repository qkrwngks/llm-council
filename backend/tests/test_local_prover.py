import json
import unittest
from unittest.mock import AsyncMock, patch

import local_prover
from tests.test_scheduler import StorageCase, node, seat
from tests.test_sketch_engine import fake_lean, fake_session

import proof_orchestrator as research
import storage
from proof_types import RunRequest

OUTPUT = """Proof:
```lean4
import Mathlib
theorem council_goal : ∀ x : ℝ, 0 ≤ x ^ 2 := by
  intro x -- take x
  /- square -/
  positivity
```"""


class ParsingTests(unittest.TestCase):
    def test_the_proof_is_taken_from_the_last_lean_block_without_comments(self):
        self.assertEqual(local_prover.extract_proof(OUTPUT), "intro x\npositivity")
        self.assertIsNone(local_prover.extract_proof("no code here"))

    def test_a_hole_goal_becomes_a_closed_statement_with_the_same_names(self):
        goal = "case h\nx y : ℝ\nhx : 0 < x\n⊢ x * y ≤ x * y + x"
        self.assertEqual(local_prover.parse_goal(goal),
                         ("∀ (x y : ℝ) (hx : 0 < x), x * y ≤ x * y + x", ["x", "y", "hx"]))
        self.assertIsNone(local_prover.parse_goal("x✝ : ℝ\n⊢ x✝ = x✝"))   # inaccessible name
        self.assertEqual(local_prover.parse_goal("⊢ 1 + 1 = 2"), ("1 + 1 = 2", []))


class DirectTierTests(StorageCase):
    async def test_the_local_prover_goes_before_the_paid_direct_attempt(self):
        p = self.project([node("goal")])
        log = []
        claude = seat('claude', lambda *_: "검토", log)
        verify = AsyncMock(return_value={'status': 'verified', 'log': '', 'axioms': []})
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('lean_runner.verify', verify), \
             patch('theorem_retrieval.search', return_value={'mode': 't', 'past_proofs': [], 'theorems': []}), \
             patch('local_prover.available', return_value=True), \
             patch('local_prover.sample', AsyncMock(return_value=["trivial"])):
            research.launch(p, RunRequest(critic='claude', survey_first=False, explain_proof=False))
            await research.TASKS['t']
        p = storage.get_project('t')
        self.assertEqual(p['status'], 'verified')
        self.assertEqual(log, [])                                   # no paid call at all
        self.assertTrue(p['nodes'][0]['attempts'][0]['model'].startswith('local:'))


class HoleTierTests(StorageCase):
    async def test_a_local_proof_fills_a_hole_and_policy_breaking_ones_are_skipped(self):
        from tests.test_sketch_engine import SKETCH
        import sketch_engine
        goal = research.new_node('goal', '목표', '∀ a b : ℕ, a ≤ b → a + a ≤ b + b')
        goal.update(confirmed=True, status='unverified')
        p = self.project([goal])
        judge = {("h1", "simp"): True, ("h2", "intro a b h"): True, ("h2", "omega"): True}
        respond = fake_lean(judge)
        claude = seat('claude', lambda m, system, prompt: json.dumps({"informal": "i", "sketch": SKETCH})
                      if system == sketch_engine.SKETCH_SYSTEM else "검토", [])
        verify = AsyncMock(return_value={'status': 'verified', 'log': 'ok', 'axioms': []})
        statements = []

        async def sample(statement, **_):
            statements.append(statement)
            return ["intro a b h\nomega", "bad ; step"]
        with patch('proof_orchestrator.get_clients', return_value={'claude': claude}), \
             patch('lean_runner.availability', AsyncMock(return_value={'available': True})), \
             patch('theorem_retrieval.search', return_value={'mode': 't', 'past_proofs': [], 'theorems': []}), \
             patch('lean_repl.respond', respond), patch('lean_repl.session', fake_session(respond, judge, [])), \
             patch('lean_runner.verify', verify), patch('sketch_engine.AUTOMATION', ('simp',)), \
             patch('local_prover.available', return_value=True), patch('local_prover.sample', sample):
            research.launch(p, RunRequest(critic='claude', survey_first=False, fill_model='', direct_first=False))
            await research.TASKS['t']
        holes = storage.get_project('t')['nodes'][0]['sketches'][0]['holes']
        self.assertEqual(holes[1]['by'], 'local:local prover')
        self.assertEqual(holes[1]['fill'], 'intro a b h\nomega')   # no context, so no revert
        self.assertEqual(statements, ['goal of h2'])


if __name__ == '__main__':
    unittest.main()
