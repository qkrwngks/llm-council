import unittest
from training.early_stopping import ValidationStopper


class EarlyStoppingTests(unittest.TestCase):
    def test_improvement_resets_patience_and_preserves_best(self):
        s=ValidationStopper(2,0.01)
        self.assertEqual(s.observe(2.0,0),(True,False))
        self.assertEqual(s.observe(1.0,49),(True,False))
        self.assertEqual(s.observe(1.1,99),(False,False))
        self.assertEqual(s.observe(0.8,149),(True,False))
        self.assertEqual(s.observe(0.795,199),(True,False))
        self.assertEqual(s.observe(0.9,249),(False,True))
        self.assertEqual(s.best_iteration,199)
        self.assertEqual(s.best_loss,0.795)

    def test_nonfinite_validation_never_selects_checkpoint(self):
        for loss in (float('nan'),float('inf')):
            with self.assertRaises(ValueError): ValidationStopper().observe(loss,1)
