"""Synthetic artifact fixtures test auditing logic, never actual proof success."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from evaluation_audit import audit, sha, statement_key
from lean_runner import source_for


class EvaluationAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run, self.data = self.root/'run', self.root/'data'
        (self.run/'adapter').mkdir(parents=True); self.data.mkdir()
        (self.run/'adapter/adapters.safetensors').write_bytes(b'fixture-weights')
        (self.run/'adapter/best_adapters.safetensors').write_bytes(b'fixture-weights')
        self.problems = [{'id':'case-1','family':'test-family','statement':'2 = 2'}]
        self.write(self.data/'heldout.json',self.problems)
        for split, statement in [('train','True'),('validation','1 = 1')]:
            row={'prompt':[{'role':'user','content':json.dumps({'fixed_statement':statement})}],
                 'metadata':{'split':split,'statement_key':statement_key(statement),'family':split+'-family'}}
            (self.data/(split+'.jsonl')).write_text(json.dumps(row)+'\n')
        proof='by\n  rfl'; source=source_for('2 = 2',proof,[])
        self.report={'status':'completed','model':'fixture-base','attempts_per_problem':1,
                     'adapter_sha256':sha(b'fixture-weights'),
                     'results':[{'mode':'adapter','id':'case-1','family':'test-family','status':'verified','proof':proof,
                                 'verification':{'status':'verified','source':source,'source_sha256':sha(source.encode()),
                                                 'axioms':[], 'log':"'council_goal' does not depend on any axioms"}}],
                     'summary':{'adapter':{'verified':1,'total':1}}}
        self.refresh_hashes()

    def write(self,p,obj): p.write_text(json.dumps(obj))

    def refresh_hashes(self):
        manifest={'counts':{'train':1,'validation':1},'files_sha256':{s+'.jsonl':sha((self.data/(s+'.jsonl')).read_bytes()) for s in ('train','validation')},
                  'heldout_sha256':sha((self.data/'heldout.json').read_bytes())}
        self.write(self.data/'manifest.json',manifest)
        runtime={'status':'completed','config':{'model':'fixture-base'},
                 'early_stopping':{'restored_best':True},
                 'dataset_manifest_sha256':sha((self.data/'manifest.json').read_bytes())}
        self.write(self.run/'training_manifest.json',runtime)
        self.report.update(training_manifest_sha256=sha((self.run/'training_manifest.json').read_bytes()),heldout_sha256=manifest['heldout_sha256'])

    def check_report(self):
        path=self.root/'report.json'; self.write(path,self.report)
        return audit(path,self.run,self.data)

    def test_consistent_artifacts_pass_and_report_scope(self):
        r=self.check_report()
        self.assertEqual(r['errors'],[])
        self.assertEqual(r['warnings'],[])
        self.assertTrue(r['ready_for_comparison'])
        self.assertIn('no model inference',r['scope'])

    def test_changed_goal_detected_even_when_source_hash_matches(self):
        v=self.report['results'][0]['verification']
        v['source']=source_for('3 = 3','by\n  rfl',[]);v['source_sha256']=sha(v['source'].encode())
        self.assertTrue(any('fixed goal/proof' in e for e in self.check_report()['errors']))

    def test_forged_success_without_axiom_record_fails(self):
        self.report['results'][0]['verification']['log']='process completed'
        self.assertTrue(any('axiom evidence' in e for e in self.check_report()['errors']))

    def test_duplicate_cases_cannot_inflate_score(self):
        self.report['results']*=2;self.report['summary']['adapter']={'verified':2,'total':2}
        self.assertTrue(any('duplicate problems' in e for e in self.check_report()['errors']))

    def test_summary_is_recomputed(self):
        self.report['summary']['adapter']['verified']=0
        self.assertTrue(any('summary disagrees' in e for e in self.check_report()['errors']))

    def test_data_leakage_detected_despite_valid_hashes(self):
        p=self.data/'train.jsonl';row=json.loads(p.read_text())
        row['prompt'][-1]['content']=json.dumps({'fixed_statement':'2 = 2'})
        row['metadata']['statement_key']=statement_key('2 = 2')
        p.write_text(json.dumps(row)+'\n');self.refresh_hashes()
        self.assertIn('train/heldout statement overlap',self.check_report()['errors'])

    def test_best_weights_and_report_weights_must_match(self):
        (self.run/'adapter/adapters.safetensors').write_bytes(b'changed')
        errors=self.check_report()['errors']
        self.assertIn('Selected best adapter was not restored',errors)
        self.assertIn('Evaluation adapter hash mismatch',errors)

    def test_missing_weights_provenance_is_explicit(self):
        self.report.pop('adapter_sha256')
        result=self.check_report()
        self.assertTrue(any('no adapter hash' in x for x in result['warnings']))
        self.assertFalse(result['ready_for_comparison'])

    def test_infrastructure_failure_is_not_a_completed_wrong_answer(self):
        self.report['results'][0]['status']='unavailable'
        self.assertTrue(any('infrastructure failure' in x for x in self.check_report()['errors']))

    def test_multi_attempt_limits_are_not_claimed_verified(self):
        self.report['attempts_per_problem']=3
        self.assertTrue(any('trajectory audit' in x for x in self.check_report()['warnings']))
