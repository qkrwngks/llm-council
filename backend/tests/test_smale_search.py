import argparse
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np

from smale_search import evolve
from smale_search.evaluate import GQ, certify, exact_q2, q_value, ratios
from smale_search.search import optimize


class EvaluatorTests(unittest.TestCase):
    def test_single_critical_point_is_the_equality_case(self):
        for n in (1, 4, 9):
            self.assertAlmostEqual(q_value(np.array([2 - 1j]), np.array([n])), 1.0, places=12)

    def test_matches_dossier_closed_form_for_m_equal_1(self):
        # Dossier 6.1: with m = 1 at c = 1 and multiplicity k at a, V = d*P(a)/a = 1 + (1-a)/n.
        a, k = 0.3 + 0.4j, 3
        s = ratios(np.array([1, a]), np.array([1, k]))
        self.assertAlmostEqual((k + 2) * s[1], 1 + (1 - a) / (k + 1), places=12)

    def test_exact_and_float_agree(self):
        c = np.array([1, 0.5 + 0.5j, -0.7j])
        m = np.array([1, 2, 3])
        exact = exact_q2([GQ(1), GQ(Fraction(1, 2), Fraction(1, 2)), GQ(0, Fraction(-7, 10))], [1, 2, 3])
        self.assertAlmostEqual(float(exact) ** 0.5, q_value(c, m), places=10)
        self.assertFalse(certify(c, m)["counterexample"])

    def test_certify_rejects_degenerate_rounding(self):
        self.assertFalse(certify(np.array([1, 1 + 1e-9j]), np.array([1, 1]))["valid"])

    def test_two_point_optimum_stays_above_one_and_on_wall(self):
        r = optimize([2, 3], [0.3 + 0.8j], min_sep=0.2)
        self.assertGreater(r["q"], 1.0)  # proved in the dossier for two critical points
        self.assertAlmostEqual(r["separation"], 0.2, places=3)


class ProposalValidationTests(unittest.TestCase):
    def test_accepts_well_formed_and_rejects_out_of_range(self):
        m, seeds, sym, sep, n_random = evolve.validate(
            {"multiplicities": [1, 2, 3], "symmetry": "conjugate", "seeds": [[[0.5, 0.5]]], "random_seeds": 99})
        self.assertEqual((m, sym, n_random), ([1, 2, 3], "conjugate", 50))
        self.assertEqual(seeds, [[0.5 + 0.5j]])
        for bad in ({"multiplicities": [1]},                                   # k too small
                    {"multiplicities": [41, 1]},                               # m too large
                    {"multiplicities": [1, 2], "symmetry": "conjugate"},       # conjugate needs k=3
                    {"multiplicities": [1, 2, 3], "seeds": [[[0.5, 0.5]]]},    # needs 2 points
                    {"multiplicities": [1, 2], "seeds": [[[50, 0]]]},          # out of box
                    {"multiplicities": [1, 2], "min_sep": 5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                evolve.validate(bad)


class EvolveLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_generations_feed_results_back_and_reject_bad_jobs(self):
        replies = [
            json.dumps({"hypothesis": "unbalanced patterns dip lower",
                        "proposals": [{"multiplicities": [1, 1, 4], "seeds": [[[0.5, 0.8], [0.8, 0.5]]],
                                       "min_sep": 0.5, "note": "probe"},
                                      {"multiplicities": [99, 1], "note": "invalid"}]}),
            json.dumps({"hypothesis": "h2", "proposals": []}),
        ]
        client = SimpleNamespace(model_id="claude", name="Claude", is_mock=False)
        client.complete = AsyncMock(side_effect=replies)
        with tempfile.TemporaryDirectory() as d, \
                patch.object(evolve, "get_clients", return_value={"claude": client}), \
                patch.object(evolve, "load_baseline", return_value=[]):
            args = argparse.Namespace(generations=2, max_cost=5.0, workers=2, archive_from_baseline=0,
                                      seed=0, out=d, allow_mock=False)
            await evolve.main(args)
            rows = [json.loads(x) for x in Path(d, "generations.jsonl").read_text().splitlines()]
            archive = json.loads(Path(d, "archive.json").read_text())
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]["jobs"]), 1)
        self.assertIn("multiplicities out of range", rows[0]["errors"][0])
        self.assertGreater(archive[0]["q"], 1.0)
        # Generation 2's prompt reports generation 1's results and its rejected job.
        prompt2 = client.complete.call_args_list[1].args[1]
        self.assertIn("unbalanced patterns dip lower", prompt2)
        self.assertIn("Q=", prompt2)
        self.assertIn("multiplicities out of range", prompt2)


if __name__ == "__main__":
    unittest.main()
