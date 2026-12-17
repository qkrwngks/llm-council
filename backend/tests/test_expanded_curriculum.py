import importlib.util
import json
from pathlib import Path
import sys
import unittest

TRAINING=Path(__file__).resolve().parents[1]/'training'
sys.path.insert(0,str(TRAINING))
from expanded_curriculum import curriculum
from build_curriculum import validate_partitions, statement_key
from lean_runner import source_for


class ExpandedCurriculumTests(unittest.TestCase):
    def test_counts_reserved_and_family_disjoint(self):
        reserved=json.loads((TRAINING.parent/'benchmarks/small_theorems.json').read_text())
        keys={statement_key(r['statement']) for r in reserved}
        rows=curriculum(keys)
        validate_partitions(rows,keys)
        self.assertEqual(sum(r['split']=='train' for r in rows),500)
        self.assertEqual(sum(r['split']=='validation' for r in rows),24)
        self.assertEqual(sum(r['split']=='test' for r in rows),24)
        self.assertEqual(len({r['family'] for r in rows if r['split']=='train'}),51)
        for row in rows:
            source_for(row['statement'],row['proof'],[])
        pilot=json.loads((TRAINING.parents[1]/'training-data/pilot-001/heldout.json').read_text())
        self.assertFalse({statement_key(r['statement']) for r in rows if r['split']=='test'} & {statement_key(r['statement']) for r in pilot})
