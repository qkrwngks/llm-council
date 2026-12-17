"""Synthetic traces for invariant tests; not claims of real Lean execution."""
import copy
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest

from lean_runner import source_for
from repair_trace_audit import audit_case, db_steps, digest, artifact_path


class RepairTraceAuditTests(unittest.TestCase):
    def setUp(self):
        self.problem={'id':'goal-1','name':'Some.theorem','statement':'2 = 2'}
        self.settings={'max_attempts':3,'seconds_per_problem':60,'use_hints':True}
        self.system=digest('fixed system')
        proofs=['by\n  exact True.intro','by\n  rfl']
        attempts=[]
        for proof,status in zip(proofs,['failed','verified']):
            payload={'fixed_statement':'2 = 2','verified_dependencies':[],
                     'previous_attempts':[{'proof':a['proof'],'status':a['status'],'log':a['log']} for a in attempts]}
            attempts.append({'proof':proof,'status':status,'axioms':[],
                             'log':"'council_goal' does not depend on any axioms" if status=='verified' else 'type mismatch',
                             'source_sha256':digest(source_for('2 = 2',proof,[])),
                             'search':{'prompt':json.dumps(payload),'system_sha256':self.system}})
        self.row={'id':'goal-1','statement':'2 = 2','outcome':'completed','seconds':2,
                  'generations':2,'verifications':2,'invalid_outputs':0,'duplicates':0,
                  'verified':True,'verified_at_generation':2,'pass_at_1':False,'infrastructure_failure':False,
                  'steps':[{'outcome':a['status']} for a in attempts],
                  'calls':[{'status':'completed','output':json.dumps({'proof':p})} for p in proofs],
                  'attempts':attempts}

    def audit(self):return audit_case(self.problem,self.row,self.settings,self.system)

    def test_real_failure_then_success_is_distinguished_from_first_try(self):
        result=self.audit()
        self.assertEqual(result['errors'],[])
        self.assertEqual(result['warnings'],[])
        self.assertTrue(result['real_failure_then_success'])
        self.assertFalse(result['pass_at_1'])

    def test_budget_and_hidden_call_count(self):
        self.settings['max_attempts']=1
        self.assertIn('generation_budget_exceeded',self.audit()['errors'])
        self.row['generations']=1
        self.assertIn('generation_count_mismatch',self.audit()['errors'])

    def test_goal_change_in_prompt(self):
        self.row['attempts'][1]['search']['prompt']=json.dumps({'fixed_statement':'True'})
        self.assertIn('generation_goal_changed',self.audit()['errors'])

    def test_future_history_in_first_prompt(self):
        self.row['attempts'][0]['search']['prompt']=json.dumps({'fixed_statement':'2 = 2','previous_attempts':[{'proof':'by\n  rfl'}]})
        self.assertIn('future_or_invented_history',self.audit()['errors'])

    def test_verifier_goal_bound_to_generated_proof(self):
        self.row['attempts'][1]['source_sha256']=digest(source_for('3 = 3','by\n  rfl',[]))
        self.assertIn('verification_goal_or_source_hash_mismatch',self.audit()['errors'])

    def test_first_try_success_cannot_be_inflated(self):
        self.row['pass_at_1']=True
        self.assertIn('declared_pass_at_1_mismatch',self.audit()['errors'])

    def test_verifier_timeout_is_separate_from_mathematical_error(self):
        self.row['attempts'][0]['status']='timeout';self.row['steps'][0]['outcome']='timeout'
        self.row['infrastructure_failure']=True
        result=self.audit()
        self.assertIn('verifier_infrastructure_or_timeout',result['warnings'])
        self.assertFalse(result['real_failure_then_success'])

    def test_duplicate_without_previous_candidate_detected(self):
        self.row['steps'][0]['outcome']='duplicate_candidate'
        self.assertIn('unseen_candidate_labeled_duplicate',self.audit()['errors'])

    def test_call_after_success_detected(self):
        self.row['calls'].append(copy.deepcopy(self.row['calls'][-1]))
        self.row['steps'].append({'outcome':'duplicate_candidate'})
        self.row['generations']=3;self.row['duplicates']=1
        self.assertIn('generation_after_verified_success',self.audit()['errors'])

    def test_changed_system_and_hints_ablation(self):
        self.row['attempts'][0]['search']['system_sha256']='changed'
        self.assertIn('system_prompt_hash_mismatch',self.audit()['errors'])
        self.settings['use_hints']=False
        self.row['attempts'][1]['search']['prompt']=json.dumps({'fixed_statement':'2 = 2','retrieval_hints':{'theorems':['hint']}})
        self.assertIn('retrieval_present_in_no_hints_run',self.audit()['errors'])

    def test_sqlite_reader_is_read_only_and_rejects_ambiguous_resumes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'traces.db'
            project={'nodes':[{'statement':'2 = 2','attempts':self.row['attempts']}],
                     'runs':[{'calls':self.row['calls'],'search_steps':[a['search'] for a in self.row['attempts']]}]}
            prefix='p-'+digest('goal-1')[:16]+'-'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE research_projects (id TEXT, document TEXT)')
                db.execute('INSERT INTO research_projects VALUES (?,?)',(prefix+'a',json.dumps(project)))
            before=path.read_bytes()
            self.assertEqual(len(db_steps(path,self.problem,self.row)),2)
            self.assertEqual(path.read_bytes(),before)
            with sqlite3.connect(path) as db:
                db.execute('INSERT INTO research_projects VALUES (?,?)',(prefix+'b',json.dumps(project)))
            self.assertIsNone(db_steps(path,self.problem,self.row))

    def test_path_resolution_does_not_guess_between_existing_files(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);a=root/'a';b=root/'b';a.mkdir();b.mkdir()
            (a/'trace-audit-test-only.txt').write_text('a')
            with patch('pathlib.Path.cwd',return_value=a):
                self.assertEqual(artifact_path('trace-audit-test-only.txt',b),(a/'trace-audit-test-only.txt').resolve())
                (b/'trace-audit-test-only.txt').write_text('b')
                with self.assertRaisesRegex(ValueError,'ambiguous'):
                    artifact_path('trace-audit-test-only.txt',b)

    def test_duplicate_generations_reported_separately_from_verifications(self):
        # Insert a repeated failed candidate between failure and success.
        self.row['calls'].insert(1,copy.deepcopy(self.row['calls'][0]))
        self.row['steps'].insert(1,{'outcome':'duplicate_candidate'})
        self.row.update(generations=3,duplicates=1,verified_at_generation=3)
        full=[self.row['attempts'][0]['search'],self.row['attempts'][1]['search'],self.row['attempts'][1]['search']]
        result=audit_case(self.problem,self.row,self.settings,self.system,full)
        self.assertEqual(result['errors'],[])
        self.assertEqual(result['duplicate_generations'],1)
        self.assertEqual(result['verifications'],2)
