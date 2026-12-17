import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from models import ModelClient, get_clients
from proof_orchestrator import new_node
from training.export_data import collect, problem_groups, statement_key
from training.train_lora import load_dataset_files


def project(pid='a', statement='True'):
    node = new_node('goal', 'Goal', statement)
    node.update(confirmed=True, status='verified', proof='by\n  trivial')
    node['attempts'] = [
        {'status': 'failed', 'proof': 'by\n  rfl', 'log': 'tactic failed', 'source_sha256': 'old'},
        {'status': 'verified', 'proof': node['proof'], 'explanation': 'unverified reasoning'},
    ]
    return {'id': pid, 'problem': 'original', 'assumptions': '', 'nodes': [node], 'status': 'verified'}


def verified():
    return {'status': 'verified', 'source_sha256': 'hash', 'image_id': 'image', 'axioms': []}


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def test_reverified_proof_and_repair_share_group(self):
        with patch('lean_runner.verify', AsyncMock(return_value=verified())) as verify:
            datasets, audit = await collect([project()], set())
        verify.assert_awaited_once()
        rows = datasets['train'] + datasets['validation']
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['metadata']['kind'] for r in rows}, {'proof', 'repair'})
        self.assertEqual(len({r['metadata']['group_id'] for r in rows}), 1)
        for row in rows:
            answer = json.loads(row['completion'][0]['content'])
            self.assertEqual(answer['proof'], 'by\n  trivial')
            self.assertEqual(answer['explanation'], '')
        self.assertEqual(json.loads(rows[1]['prompt'][1]['content'])['previous_attempts'][0]['log'], 'tactic failed')
        self.assertTrue(audit[0]['included'])

    async def test_stored_success_is_not_enough(self):
        with patch('lean_runner.verify', AsyncMock(return_value={'status': 'failed'})):
            datasets, audit = await collect([project()], set())
        self.assertFalse(datasets['train'] or datasets['validation'])
        self.assertEqual(audit[0]['excluded'], 'reverification_failed')

    async def test_mock_or_unconfirmed_excluded(self):
        p = project(); p['nodes'][0]['confirmed'] = False
        with patch('lean_runner.verify', AsyncMock()) as verify:
            datasets, audit = await collect([p], set())
        verify.assert_not_called()
        self.assertFalse(datasets['train'] or datasets['validation'])

    async def test_unavailable_aborts_instead_of_labeling_failure(self):
        with patch('lean_runner.verify', AsyncMock(return_value={'status': 'unavailable', 'log': 'offline'})):
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                await collect([project()], set())

    async def test_reserved_problem_excludes_entire_connected_family(self):
        a, b = project('a', 'True'), project('b', 'False')
        b['nodes'].append(new_node('lemma_shared', 'Shared', 'True'))
        with patch('lean_runner.verify', AsyncMock()) as verify:
            datasets, audit = await collect([a, b], {statement_key('False')})
        verify.assert_not_called()
        self.assertTrue(all(r['excluded'] == 'reserved_benchmark_family' for r in audit))
        self.assertFalse(datasets['train'] or datasets['validation'])

    async def test_duplicate_statements_are_not_oversampled(self):
        with patch('lean_runner.verify', AsyncMock(return_value=verified())):
            datasets, audit = await collect([project('a'), project('b')], set())
        self.assertEqual(sum(map(len, datasets.values())), 2)
        self.assertEqual(audit[-1]['excluded'], 'duplicate_statement')

    def test_transitive_dependency_groups(self):
        a, b, c = project('a', 'True'), project('b', 'False'), project('c', '1 = 1')
        a['nodes'].append(new_node('lemma_b', 'B', 'False'))
        b['nodes'].append(new_node('lemma_c', 'C', '1 = 1'))
        self.assertEqual(len(set(problem_groups([a, b, c]))), 1)


class PreflightTests(unittest.TestCase):
    def make_files(self, directory, overlap=False):
        manifest = {'format_version': 1, 'files_sha256': {}, 'counts': {}}
        for split in ('train', 'validation'):
            row = {'prompt': [{'role': 'user', 'content': 'Prove True'}],
                   'completion': [{'role': 'assistant', 'content': json.dumps({'proof': 'by\n  trivial'})}],
                   'metadata': {'split': split, 'source_sha256': 'hash',
                                'group_id': 'shared' if overlap else split, 'statement_key': split}}
            data = json.dumps(row) + '\n'
            name = split + '.jsonl'
            Path(directory, name).write_text(data)
            manifest['files_sha256'][name] = hashlib.sha256(data.encode()).hexdigest()
            manifest['counts'][split] = 1
        Path(directory, 'manifest.json').write_text(json.dumps(manifest))

    def test_hash_check_and_valid_data(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_files(directory)
            rows, _ = load_dataset_files(directory)
            self.assertEqual(len(rows['train']), 1)
            Path(directory, 'train.jsonl').write_text('{}\n')
            with self.assertRaisesRegex(ValueError, '해시'):
                load_dataset_files(directory)

    def test_leakage_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_files(directory, overlap=True)
            with self.assertRaisesRegex(ValueError, '겹칩니다'):
                load_dataset_files(directory)


class CustomModelTests(unittest.IsolatedAsyncioTestCase):
    def test_not_advertised_until_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertNotIn('math', get_clients())
        with patch.dict(os.environ, {'MATH_MODEL_BASE_URL': 'http://localhost:8080/v1', 'MATH_MODEL_NAME': 'adapter'}, clear=True):
            self.assertIn('math', get_clients())
            self.assertFalse(get_clients()['math'].is_mock)

    async def test_own_endpoint_and_key_are_used(self):
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='proof'))], usage=SimpleNamespace(total_tokens=5)))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        context = AsyncMock(); context.__aenter__.return_value = client
        env = {'MATH_MODEL_BASE_URL': 'http://localhost:8080/v1', 'MATH_MODEL_NAME': 'adapter', 'OPENAI_API_KEY': 'must-not-forward'}
        with patch.dict(os.environ, env, clear=True), patch('openai.AsyncOpenAI', return_value=context) as sdk:
            self.assertEqual(await ModelClient('math').complete('system', 'problem'), 'proof')
        self.assertEqual(sdk.call_args.kwargs['api_key'], 'local-no-key')
        self.assertEqual(sdk.call_args.kwargs['base_url'], env['MATH_MODEL_BASE_URL'])
        self.assertEqual(create.call_args.kwargs['model'], 'adapter')


if __name__ == '__main__':
    unittest.main()
