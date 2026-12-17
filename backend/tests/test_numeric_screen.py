"""Tests for numeric_screen (counterexample search) and the calc syntax rules."""
import unittest

import lean_runner
import numeric_screen
from numeric_screen import screen


class SafeEvaluator(unittest.TestCase):
    def test_arbitrary_code_is_rejected(self):
        for claim in [
            "__import__('os').system('true') >= 0",
            "(1).__class__ >= 0",
            "open('/etc/passwd') >= 0",
            "x >= 0 if True else 1",
            "[v for v in range(9)][0] >= 0",
            "x.real >= 0",
        ]:
            with self.assertRaises((ValueError, SyntaxError)):
                screen({"variables": ["x"], "claim": claim})

    def test_unknown_names_are_rejected(self):
        with self.assertRaises(ValueError):
            screen({"variables": ["x"], "claim": "x + y >= 0"})

    def test_claim_must_be_single_inequality(self):
        for claim in ["x + 1", "x == 0", "0 <= x <= 1"]:
            with self.assertRaises(ValueError):
                screen({"variables": ["x"], "claim": claim})

    def test_bad_variable_lists_are_rejected(self):
        for variables in [[], ["x"] * 2, ["not an id"], ["a", "b", "c", "d", "e", "f", "g"]]:
            with self.assertRaises(ValueError):
                screen({"variables": variables, "claim": "1 >= 0"})


class Screening(unittest.TestCase):
    def test_true_inequality_finds_no_violation(self):
        result = screen({"variables": ["x"], "claim": "x**2 >= 0"})
        self.assertEqual(result["status"], "no_violation_found")
        self.assertGreaterEqual(result["margin"], -numeric_screen.TOLERANCE)

    def test_false_inequality_yields_counterexample(self):
        result = screen({"variables": ["x"], "claim": "x**2 >= x"})
        self.assertEqual(result["status"], "counterexample_candidate")
        x = result["point"]["x"]
        self.assertTrue(0 < x < 1)
        self.assertLess(result["margin"], 0)

    def test_assumptions_restrict_the_search(self):
        false_without = screen({"variables": ["x"], "claim": "x + 1/x >= 2"})
        self.assertEqual(false_without["status"], "counterexample_candidate")  # x < 0 violates
        true_with = screen({"variables": ["x"], "claim": "x + 1/x >= 2",
                            "assume": ["x > 0.001"]})
        self.assertEqual(true_with["status"], "no_violation_found")

    def test_strict_inequality_boundary_counts_as_violation(self):
        result = screen({"variables": ["x"], "claim": "x**2 > 0"})
        self.assertEqual(result["status"], "counterexample_candidate")

    def test_two_variables_amgm(self):
        result = screen({"variables": ["a", "b"], "claim": "a**2 + b**2 >= 2*a*b"})
        self.assertEqual(result["status"], "no_violation_found")

    def test_infeasible_assumptions_are_reported(self):
        result = screen({"variables": ["x"], "claim": "x >= 0",
                         "assume": ["x > 1", "0 > x"]})
        self.assertEqual(result["status"], "no_feasible_point")

    def test_le_direction_is_normalized(self):
        result = screen({"variables": ["x"], "claim": "x <= x**2 + 1"})
        self.assertEqual(result["status"], "no_violation_found")


class CalcSyntax(unittest.TestCase):
    def ok(self, proof):
        lean_runner.validate_fragment(proof, proof=True)

    def bad(self, proof):
        with self.assertRaises(ValueError):
            lean_runner.validate_fragment(proof, proof=True)

    def test_inline_calc_chain_is_accepted(self):
        self.ok("by\n  intro a b\n  calc a * b = b * a := by ring\n    _ ≤ b * a + 1 := by linarith")

    def test_calc_step_term_proof_is_accepted(self):
        self.ok("by\n  calc a = a := rfl\n    _ ≤ a + 1 := le_add_one a")

    def test_calc_step_without_assignment_is_rejected(self):
        self.bad("by\n  _ linarith")

    def test_keyword_inside_dotted_name_is_accepted(self):
        # Real Mathlib names; a Casas-Alvero run lost correct proofs to this false positive.
        self.ok("by\n  simp [Polynomial.IsRoot.def, Polynomial.eval]")

    def test_commands_and_escape_hatches_stay_rejected(self):
        for proof in ("by\n  def x", "by\n  eval x", "by\n  sorry", "by\n  exact h.sorry",
                      "by\n  exact X.admit", "by\n  exact _root_.Lean.foo", "by\n  exact Foo.Meta.x"):
            self.bad(proof)

    def test_inline_by_requires_allowed_tactic(self):
        self.bad("by\n  calc a = b := by run_tac evil")
        self.bad("by\n  calc a = b := by native_decide")

    def test_term_by_requires_allowed_tactic(self):
        self.ok("by\n  exact foo (by simp)")         # term-mode (by <allowed tactic>) on one line
        self.bad("by\n  exact foo (by polyrith)")

    def test_block_form_still_works(self):
        self.ok("by\n  have h : 0 ≤ (1:ℝ) := by\n    norm_num\n  linarith")

    def test_new_inequality_tactics_allowed(self):
        self.ok("by\n  intro x\n  field_simp\n  gcongr\n  norm_cast")


if __name__ == "__main__":
    unittest.main()
