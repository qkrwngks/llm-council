import unittest
from training.evaluate_specialist import prompt_for, parse_proof


class SpecialistEvaluationTests(unittest.TestCase):
    def test_target_proof_is_not_in_prompt(self):
        p = {'statement': 'True', 'proof': 'SECRET_REFERENCE',
             'failed_attempt': {'proof': 'by\n  rfl', 'status': 'failed', 'log': 'error'}}
        messages = prompt_for(p, 'system')
        self.assertNotIn('SECRET_REFERENCE', str(messages))
        self.assertIn('previous_attempts', messages[1]['content'])

    def test_json_only_and_fence(self):
        self.assertEqual(parse_proof('```json\n{"proof":"by trivial"}\n```'), 'by trivial')
        for output in ('by trivial', '{"explanation":"verified"}', '{"proof":42}', '[]', 'null', '42'):
            with self.assertRaises(ValueError):
                parse_proof(output)
