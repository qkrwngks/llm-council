import os
import tempfile
import unittest

import experience
import storage

GOAL = "x y : ℝ\nhx : 0 < x\n⊢ x ^ 3 * y + x * y ^ 3 ≤ x ^ 4 + y ^ 4"
RENAMED = "case h\na b : ℝ\nha : 0 < a\n⊢ a ^ 3 * b + a * b ^ 3 ≤ a ^ 4 + b ^ 4"


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.temp.name, 'test.db')
        storage.init_db(); storage.init_research()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.temp.cleanup()

    def test_goals_equal_up_to_renaming_share_a_shape(self):
        self.assertEqual(experience.shape(GOAL), experience.shape(RENAMED))
        self.assertNotEqual(experience.shape(GOAL), experience.shape("x : ℝ\n⊢ 0 ≤ x ^ 2"))
        self.assertEqual(experience.shape("∀ x y : ℝ, x ≤ y"), experience.shape("∀ a b : ℝ, a ≤ b"))

    def test_a_closer_is_offered_with_the_new_goal_names(self):
        experience.record("closer", GOAL, {"goal": GOAL, "tactics": ["nlinarith [sq_nonneg (x - y), hx.le]"], "by": "m"})
        self.assertEqual(experience.closers(RENAMED), [(1.0, ["nlinarith [sq_nonneg (a - b), ha.le]"])])
        # same shape, roles swapped: the mapping follows the structure, not the letters
        swapped = "b a : ℝ\nhb : 0 < b\n⊢ b ^ 3 * a + b * a ^ 3 ≤ b ^ 4 + a ^ 4"
        self.assertEqual(experience.closers(swapped)[0][1], ["nlinarith [sq_nonneg (b - a), hb.le]"])

    def test_unrelated_goals_get_nothing_and_stats_count_records(self):
        experience.record("closer", GOAL, {"goal": GOAL, "tactics": ["positivity"], "by": "automation"})
        experience.record("dead_end", GOAL, {"goal": GOAL, "attempts": [{"tactics": "simp", "lean": "e"}]})
        self.assertEqual(experience.closers("n : ℕ\n⊢ Nat.Prime (2 ^ n + 1)"), [])
        self.assertIn("dead_ends_on_similar_goals", experience.hole_context(RENAMED))
        self.assertEqual(experience.stats(), {"closer": 1, "dead_end": 1, "node": 0, "plan": 0})

    def test_a_plan_record_is_replaced_as_its_progress_changes(self):
        for progress in (0.0, 0.5):
            experience.record("plan", "카사스-알베로 추측 차수 3", {"lens": "대수", "progress": progress},
                              project_id="p", record_id="p:a")
        found = experience.plan_context("카사스-알베로 추측 차수 4")
        self.assertEqual([d["progress"] for d in found], [0.5])


if __name__ == '__main__':
    unittest.main()
