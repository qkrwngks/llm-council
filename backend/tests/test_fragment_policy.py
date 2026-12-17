import unittest

import lean_runner


class ChainCombinatorTests(unittest.TestCase):
    """`<;>` is the one allowed use of ';', and only between allowlisted tactics."""

    def test_chained_allowed_tactics_pass(self):
        for proof in ["by\n  constructor <;> linarith",
                      "by\n  rcases h with (h | h | h) <;>\n  simp [h]\n  <;> omega",
                      "by\n  nlinarith [sq_nonneg (a - b)] <;> positivity"]:
            lean_runner.validate_fragment(proof, proof=True)

    def test_everything_else_with_a_semicolon_stays_rejected(self):
        for proof in ["by\n  simp ; ring", "by\n  simp <;> polyrith", "by\n  simp <;> native_decide",
                      "by\n  simp <;> sorry", "by\n  simp <;> -- note", "by\n  simp;;ring"]:
            with self.assertRaises(ValueError, msg=proof):
                lean_runner.validate_fragment(proof, proof=True)

    def test_statements_never_contain_it(self):
        with self.assertRaises(ValueError):
            lean_runner.validate_fragment("∀ n : ℕ, n = n <;> True")


class LayoutTests(unittest.TestCase):
    """Wrapped hint lists, inline branch tactics and (by tactic) terms, as open provers write them."""

    def test_accepted_forms(self):
        for proof in ["by\n  nlinarith [sq_nonneg (a + b - c), sq_nonneg (a - b),\n    sq_nonneg (b - c)]",
                      "by\n  induction n with\n  | zero => simp [Finset.sum_range_succ]\n  | succ n ih =>\n    simp [ih]\n    ring",
                      "by\n  rw [div_le_div_iff (by positivity) (by positivity)]\n  nlinarith [sq_nonneg (a - b)]",
                      "by\n  have h : 0 < a := by positivity\n  simp [Nat.mod_eq_of_lt,\n    h] <;> omega"]:
            lean_runner.validate_fragment(proof, proof=True)

    def test_rejected_forms(self):
        for proof in ["by\n  | zero => polyrith",
                      "by\n  | zero => simp <;> native_decide",
                      "by\n  exact (by polyrith)",
                      "by\n  exact (foo (by\n    simp\n    polyrith))",
                      "by\n  exact (by simp\n    polyrith)",
                      "by\n  nlinarith [sq_nonneg a,\n    sorry]",
                      "by\n  simp [foo,\n    bar]\n  polyrith",
                      "by\n  exact h (fun x => by polyrith)"]:
            with self.assertRaises(ValueError, msg=proof):
                lean_runner.validate_fragment(proof, proof=True)


if __name__ == '__main__':
    unittest.main()
