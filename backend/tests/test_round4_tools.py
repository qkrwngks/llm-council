import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'training'))
from mathlib_problems import convert, split_of, pick
from export_repairs import examples_from, error_kind
import random


def record(declaration, name='Real.foo', path='Mathlib/Analysis/SpecialFunctions/Log.lean'):
    return {'name': name, 'declaration': declaration, 'source_file': path, 'source_line': 3}


class ProblemConversionTests(unittest.TestCase):
    def test_binders_become_foralls_and_reference_uses_explicit_args(self):
        p = convert(record('theorem foo {x : ℝ} (hx : 0 < x) (n : ℕ) : Real.log x ≤ x - 1 + n'))
        self.assertEqual(p['statement'], '∀ (x : ℝ) (hx : 0 < x) (n : ℕ), Real.log x ≤ x - 1 + n')
        self.assertTrue(p['reference_proof'].endswith('exact Real.foo hx n'))
        self.assertEqual(p['area'], 'Mathlib/Analysis/SpecialFunctions')

    def test_rejects_typeclass_context_variables_and_banned_text(self):
        self.assertIsNone(convert(record('theorem foo [Ring R] (x : R) : x = x')))
        self.assertIsNone(convert(record('theorem foo (x : ℝ) : x ≤ p')))  # p comes from a variable block
        self.assertIsNone(convert(record('theorem foo (x : ℝ) : x = x := rfl')))
        self.assertIsNone(convert(record('theorem foo (x : ℕ) : x ∈ (∅ : Set ℕ) \\ s')))

    def test_split_is_by_area_and_selection_spreads_areas(self):
        self.assertEqual(split_of('Mathlib/A/B', 's'), split_of('Mathlib/A/B', 's'))
        rows = [{'area': a, 'id': f'{a}{i}'} for a in 'abc' for i in range(5)]
        chosen = pick(rows, 6, 4, random.Random(0))
        self.assertEqual(sorted(r['area'] for r in chosen), ['a', 'a', 'b', 'b', 'c', 'c'])


def attempt(status, proof, prompt_attempts, log=''):
    return {'status': status, 'proof': proof, 'log': log, 'source_sha256': 'x',
            'search': {'prompt': json.dumps({'previous_attempts': prompt_attempts}), 'system_sha256': 'sys'}}


class ExportTests(unittest.TestCase):
    result = {'id': 'Real.foo', 'name': 'Real.foo', 'area': 'Mathlib/X', 'statement': '∀ x : ℝ, x ≤ x'}

    def test_repair_uses_the_recorded_prompt_and_first_verified_target(self):
        failed = {'proof': 'by\n  simp', 'status': 'failed', 'log': 'unsolved goals'}
        rows = examples_from({**self.result, 'attempts': [
            attempt('failed', 'by\n  simp', [], "unknown identifier 'x'"),
            attempt('verified', 'by\n  intro x\n  rfl', [failed]),
            attempt('verified', 'by\n  intro x\n  exact le_refl x', [failed])]}, 'SYSTEM')
        row = rows
        self.assertEqual(row['metadata']['kind'], 'repair')
        self.assertEqual(row['metadata']['error_kinds'], ['unknown_name'])
        self.assertEqual(json.loads(row['prompt'][1]['content'])['previous_attempts'], [failed])
        self.assertIn('rfl', row['completion'][0]['content'])
        self.assertEqual(row['_failed_inputs'], ['by\n  simp'])

    def test_infrastructure_failures_never_make_a_repair_pair(self):
        rows = examples_from({**self.result, 'attempts': [
            attempt('unavailable', 'by\n  simp', []),
            attempt('verified', 'by\n  intro x\n  rfl', [{'proof': 'by\n  simp', 'status': 'unavailable', 'log': ''}])]}, 'S')
        self.assertEqual(rows['metadata']['kind'], 'retry_without_real_failure')
        self.assertIsNone(examples_from({**self.result, 'attempts': [attempt('failed', 'by\n  simp', [])]}, 'S'))

    def test_error_kinds(self):
        self.assertEqual(error_kind('linarith failed to find a contradiction', ''), 'arithmetic_closing')
        self.assertEqual(error_kind('error: type mismatch', ''), 'type_or_application')
        self.assertEqual(error_kind("unsolved goals\ncase succ\nih : ...", 'induction n with'), 'induction_step')


if __name__ == '__main__':
    unittest.main()


class ProverAdapterTests(unittest.TestCase):
    def test_combinators_and_comments_become_policy_lines(self):
        from prover_writer import to_council_proof
        import lean_runner
        raw = "```lean4\ntheorem council_goal : ∀ a b : ℚ, a ≤ b := by\n  intro a b -- c\n  constructor <;> intro h\n  <;> linarith\n```"
        proof = to_council_proof(raw)
        self.assertEqual(proof, 'by\n  intro a b\n  constructor\n  intro h\n  linarith')
        lean_runner.validate_fragment(proof, proof=True)
        with self.assertRaises(ValueError):
            to_council_proof('I cannot prove this.')

    def test_native_prompt_carries_failures_and_lean_name_checks_only(self):
        from prover_writer import native_prompt
        text = native_prompt({'fixed_statement': 'True', 'previous_attempts': [
            {'proof': 'by\n  simp', 'status': 'failed', 'log': 'unsolved goals'}],
            'name_checks': {'names': [{'name': 'foo_bar', 'lean_check': 'unknown'},
                                      {'name': 'baz_qux', 'index': 'missing'}]}})
        self.assertIn('`foo_bar` does not exist', text)
        self.assertNotIn('baz_qux', text)  # unconfirmed names are not presented as facts
        self.assertIn('unsolved goals', text)
        self.assertTrue(text.rstrip().endswith('theorem council_goal : True := by\n```'))


class BatchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_splits_batch_and_marks_single_goal_timeout(self):
        from unittest.mock import AsyncMock, patch
        import batch_verify
        pairs = [('True', 'by\n  trivial')] * 2
        run = AsyncMock(side_effect=[TimeoutError(), (0, "'batch_0.council_goal' does not depend on any axioms"),
                                     TimeoutError()])
        with patch('lean_runner._command', AsyncMock(return_value=(0, 'sha256:x'))), \
             patch('lean_runner.run_in_container', run):
            result = await batch_verify.verify_many(pairs)
        self.assertEqual([r['status'] for r in result], ['verified', 'timeout'])

    async def test_unaffected_goals_are_rechecked_together(self):
        from unittest.mock import AsyncMock, patch
        import batch_verify
        pairs = [('True', 'by\n  trivial')] * 3
        _, spans = batch_verify.build_batch([__import__('lean_runner').source_for(*p, []) for p in pairs])
        ok = "'batch_0.council_goal' does not depend on any axioms\n'batch_1.council_goal' does not depend on any axioms"
        run = AsyncMock(side_effect=[(1, f'/tmp/Main.lean:{spans[0][0] + 1}:2: error: bad\n'), (0, ok)])
        single = AsyncMock()
        with patch('lean_runner._command', AsyncMock(return_value=(0, 'sha256:x'))), \
             patch('lean_runner.run_in_container', run), patch('lean_runner.verify', single):
            result = await batch_verify.verify_many(pairs)
        self.assertEqual([r['status'] for r in result], ['failed', 'verified', 'verified'])
        self.assertIn('bad', result[0]['log'])
        single.assert_not_awaited()
        self.assertEqual(run.await_count, 2)


class ApiSeatTests(unittest.IsolatedAsyncioTestCase):
    def test_provider_errors_are_classified_once(self):
        import models
        daily = models.ProviderUnavailable('gemini', RuntimeError(
            "429 RESOURCE_EXHAUSTED quotaId GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
        minute = models.ProviderUnavailable('gpt', RuntimeError('429 rate limit, please retry in 3.5s'))
        self.assertTrue(daily.exhausted)
        self.assertFalse(minute.exhausted)
        self.assertEqual(minute.retry_after, 3.5)
        self.assertIsInstance(models.ProviderTimeout('gpt', TimeoutError()), TimeoutError)

    def test_groq_pin_never_uses_openai(self):
        import os
        from unittest.mock import patch
        import models
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'paid', 'GROQ_API_KEY': 'free'}, clear=True):
            self.assertEqual(models.ModelClient('gpt', gpt_backend='groq').gpt_backend, 'groq')
            self.assertEqual(models.ModelClient('gpt', gpt_backend='groq').api_model(), 'openai/gpt-oss-120b')
            self.assertEqual(models.ModelClient('gpt').gpt_backend, 'openai')
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'paid'}, clear=True):
            self.assertTrue(models.ModelClient('gpt', gpt_backend='groq').is_mock)

    async def test_paced_writer_retries_rate_limits_and_stops_on_quota(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        import models
        from run_repair_loop import PacedWriter, WriterUnavailable
        client = MagicMock(is_mock=False, model_id='gpt')
        client.name = 'GPT'
        client.complete = AsyncMock(side_effect=[
            models.ProviderUnavailable('gpt', RuntimeError('429 rate limit, retry in 0.01s')), 'ok'])
        stop = asyncio.Event()
        self.assertEqual(await PacedWriter(client, stop).complete('s', 'u'), 'ok')
        client.complete = AsyncMock(side_effect=models.ProviderUnavailable(
            'gpt', RuntimeError('429 RESOURCE_EXHAUSTED PerDay')))
        with self.assertRaises(WriterUnavailable):
            await PacedWriter(client, stop).complete('s', 'u')
        self.assertTrue(stop.is_set())


class SpendLimitTests(unittest.TestCase):
    def test_spend_limit_and_credit_errors_stop_the_run(self):
        import models
        for text in ("Error code: 400 - You have reached your specified API usage limits. "
                     "You will regain access on 2026-12-01 at 00:00 UTC.",
                     "Error code: 400 - Your credit balance is too low to access the Anthropic API.",
                     "Error code: 429 - insufficient_quota"):
            self.assertTrue(models.ProviderUnavailable('claude', RuntimeError(text)).exhausted, text)
        self.assertFalse(models.ProviderUnavailable('claude', RuntimeError('Error code: 529 overloaded')).exhausted)


class ExportDedupeTests(unittest.IsolatedAsyncioTestCase):
    async def test_repair_pair_beats_first_try_for_the_same_statement(self):
        import argparse, tempfile
        from unittest.mock import patch
        import export_repairs

        def attempt(status, proof, shown=()):
            prompt = json.dumps({'previous_attempts': list(shown)})
            return {'status': status, 'proof': proof, 'log': 'unknown identifier x' if status == 'failed' else '',
                    'search': {'prompt': prompt, 'system_sha256': 'S'}, 'source_sha256': 'h'}

        base = {'id': 'Nat.foo', 'name': 'Nat.foo', 'area': 'Mathlib/Data/Nat', 'statement': '∀ (n : ℕ), n ≤ n'}
        first = {**base, 'attempts': [attempt('verified', 'by\n  intro n\n  rfl')]}
        bad = {'proof': 'by\n  simp', 'status': 'failed', 'log': 'e'}
        repair = {**base, 'attempts': [attempt('failed', 'by\n  simp'),
                                       attempt('verified', 'by\n  intro n\n  exact le_refl n', [bad])]}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dirs = []
            for i, result in enumerate([first, repair]):
                d = tmp / f'w{i}'; d.mkdir(); dirs.append(str(d))
                (d / 'manifest.json').write_text(json.dumps({
                    'proof_system_sha256': 'S', 'proof_system': 'SYSTEM', 'problems_sha256': 'p',
                    'adapter_sha256': None, 'settings': {}, 'writer': f'w{i}'}))
                (d / 'results.jsonl').write_text(json.dumps(result) + '\n')
            val = tmp / 'v'; val.mkdir()
            (val / 'manifest.json').write_text((tmp / 'w0' / 'manifest.json').read_text())
            (val / 'results.jsonl').write_text(json.dumps({**first, 'id': 'Int.bar', 'statement': '(1 : ℤ) ≠ 0',
                                                           'area': 'Mathlib/Data/Int'}) + '\n')
            (tmp / 'test.json').write_text('[]')

            async def verify_all(pairs, batch_size):
                return [{'status': 'failed' if p == 'by\n  simp' else 'verified', 'source_sha256': 'h2'}
                        for _, p in pairs]
            args = argparse.Namespace(train=dirs, validation=[str(val)], test_problems=str(tmp / 'test.json'),
                                      output=str(tmp / 'out'), replay_from=None, replay_count=0, seed='s',
                                      keep_cites=False)
            with patch.object(export_repairs, '_verify_all', verify_all):
                await export_repairs.main(args)
            rows = [json.loads(l) for l in (tmp / 'out' / 'train.jsonl').read_text().splitlines()]
            manifest = json.loads((tmp / 'out' / 'manifest.json').read_text())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['metadata']['kind'], 'repair')
        self.assertNotIn('_rank', rows[0])
        self.assertEqual(manifest['skipped'], {'duplicate_statement': 1})
