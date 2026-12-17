import unittest
from unittest.mock import patch

from premise_hints import build_hints


def record(name, declaration='theorem lemma (h : 0 < x) : P', **extra):
    return {'name': name, 'declaration': declaration, 'context': ['variable (x : ℝ)'],
            'source_file': 'Mathlib/Test.lean', 'source_line': 12,
            'source_sha256': 'source-hash', 'evidence': 'source_extracted_not_elaborated', **extra}


class PremiseHintTests(unittest.TestCase):
    def run_hints(self, records, names=(), hits=None, **kwargs):
        with patch('theorem_retrieval._library_records', return_value=(records, [], 'source_index')), \
             patch('theorem_retrieval.search', return_value={'theorems': hits or [], 'mode':'source_index'}) as search:
            result = build_hints('fixed proposition', suggested_names=names, **kwargs)
            if search.called:
                search.assert_called_once_with('fixed proposition', '', limit=kwargs.get('limit',6), include_projects=False)
            return result

    def test_exact_name_preserves_hypotheses_context_and_provenance(self):
        r=record('Real.some_lemma')
        result=self.run_hints([r],['Real.some_lemma'])
        self.assertEqual(result['theorems'],[r])
        self.assertEqual(result['name_checks'][0]['status'],'found')
        self.assertIn('not Lean elaboration',result['notice'])
        self.assertNotIn('verified_dependencies',result)

    def test_missing_name_is_not_certified_by_fuzzy_search(self):
        r=record('Real.existing')
        result=self.run_hints([r],['Real.made_up'],hits=[r])
        self.assertEqual(result['name_checks'][0]['status'],'missing')
        self.assertEqual(result['theorems'],[r])

    def test_short_names_must_be_unique_and_full_name_wins(self):
        a,b=record('A.foo'),record('B.foo')
        result=self.run_hints([a,b],['foo','A.foo'])
        self.assertEqual([x['status'] for x in result['name_checks']],['ambiguous','found'])
        self.assertEqual(result['theorems'],[a])
        result=self.run_hints([a],['foo'])
        self.assertEqual(result['name_checks'][0]['matches'],['A.foo'])

    def test_duplicate_source_name_not_promoted_even_as_search_hit(self):
        a,b=record('A.foo'),record('A.foo',source_line=30)
        result=self.run_hints([a,b],['A.foo'],hits=[a])
        self.assertEqual(result['theorems'],[])
        self.assertEqual(result['name_checks'][0]['status'],'ambiguous')

    def test_tactics_and_invalid_names_are_separate(self):
        result=self.run_hints([],['ring','bad; code',None])
        self.assertEqual([x['status'] for x in result['name_checks']],['tactic','invalid','invalid'])

    def test_oversized_signature_omitted_not_silently_truncated(self):
        a,b=record('A.long','x'*6001),record('A.short')
        result=self.run_hints([a,b],['A.long'],hits=[b])
        self.assertEqual(result['theorems'],[b])
        self.assertEqual(result['omitted'][0]['reason'],'missing_or_oversized_declaration')

    def test_bounded_and_deduplicated_candidates(self):
        a,b=record('A.one'),record('A.two')
        result=self.run_hints([a,b],['A.one','A.one'],hits=[a,b],limit=1)
        self.assertEqual(result['theorems'],[a])
        for limit in (0,13,True):
            with self.assertRaises(ValueError):build_hints('True',limit=limit)
        with self.assertRaises(TypeError):build_hints('True',suggested_names='A.one')

    def test_index_reload_invalidates_name_cache(self):
        self.assertEqual(self.run_hints([record('A.foo')],['A.foo'])['name_checks'][0]['status'],'found')
        self.assertEqual(self.run_hints([record('A.bar')],['A.foo'])['name_checks'][0]['status'],'missing')

    def test_exact_full_budget_skips_scan_and_does_not_expose_cached_context(self):
        r=record('A.foo')
        with patch('theorem_retrieval._library_records',return_value=([r],[],'source_index')), \
             patch('theorem_retrieval.search') as search:
            result=build_hints('True',suggested_names=['A.foo'],limit=1)
            search.assert_not_called()
            result['theorems'][0]['context'].append('mutated')
            self.assertEqual(r['context'],['variable (x : ℝ)'])
