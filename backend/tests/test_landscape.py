import json
import unittest

import landscape


class LandscapeTests(unittest.TestCase):
    """A free numeric search, summarized for the planner, ladder and pattern reader."""

    def test_dual_smale_summary(self):
        out = landscape.run("dual_smale", {"k": 3, "max_mult": 1, "seeds": 2, "min_seps": [0.5], "workers": 1})
        wall = out["by_wall"][0]
        self.assertEqual(wall["patterns"], 2)                 # [1,1,1] with and without conjugate symmetry
        self.assertGreaterEqual(wall["min_q"], 1)             # no counterexample in this tiny search
        low = wall["lowest"][0]
        self.assertEqual(low["degree"], 4)
        self.assertEqual(max(low["ratios_scaled"]), low["ratios_scaled"][low["dominant"]])
        self.assertFalse(low["certified"]["counterexample"])
        json.dumps(landscape.view({"landscape": out}))      # what the models read is plain JSON

    def test_unknown_tool_is_refused(self):
        with self.assertRaises(ValueError):
            landscape.run("nope", {})

    def test_no_landscape_no_view(self):
        self.assertIsNone(landscape.view({}))


if __name__ == "__main__":
    unittest.main()
