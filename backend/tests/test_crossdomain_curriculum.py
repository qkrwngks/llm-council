import json
from pathlib import Path
import sys
import unittest

TRAINING = Path(__file__).resolve().parents[1] / 'training'
sys.path.insert(0, str(TRAINING))
from crossdomain_curriculum import curriculum
from build_curriculum import validate_partitions, statement_key, bad_candidate, make_prompt
from lean_runner import source_for


class CrossDomainCurriculumTests(unittest.TestCase):
    def setUp(self):
        benchmarks = sorted((TRAINING.parent / 'benchmarks').glob('*.json'))
        self.reserved = {statement_key(r['statement']) for f in benchmarks for r in json.loads(f.read_text())}
        self.rows = curriculum(self.reserved)

    def test_partitions_are_family_disjoint_and_unreserved(self):
        validate_partitions(self.rows, self.reserved)
        counts = {s: sum(r['split'] == s for r in self.rows) for s in ('train', 'validation', 'test')}
        self.assertEqual(counts, {'train': 215, 'validation': 12, 'test': 24})
        earlier = set()
        for name in ('expanded-002', 'pilot-001'):
            path = TRAINING.parents[1] / 'training-data' / name / 'heldout.json'
            if path.exists():
                earlier |= {statement_key(r['statement']) for r in json.loads(path.read_text())}
        self.assertFalse({statement_key(r['statement']) for r in self.rows} & earlier)

    def test_every_proof_and_mistake_passes_the_fragment_policy(self):
        for row in self.rows:
            source_for(row['statement'], row['proof'], [])
            source_for(row['statement'], bad_candidate(row), [])
            self.assertNotEqual(row['proof'], bad_candidate(row))
            self.assertTrue(row['views'], row['id'])

    def test_prompt_carries_views_in_council_format(self):
        payload = json.loads(make_prompt(self.rows[0])[1]['content'])
        self.assertEqual(set(payload['reformulations'][0]), {'field', 'restatement', 'key_tools'})


if __name__ == '__main__':
    unittest.main()
