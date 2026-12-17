"""Small original pilot curriculum. Every target and repair input is checked by Lean.

This bootstraps proof-format/error-repair experiments, not research-level math skill.
No provider API, mock verification flag, or training-data publication is performed.
"""
import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path

import lean_runner
from proof_orchestrator import PROOF_SYSTEM


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def statement_key(statement):
    return digest(''.join(statement.split()))


def curriculum():
    rows = []
    def add(split, family, statement, body):
        rows.append({'id': f'{family}_{sum(r["family"] == family for r in rows) + 1}',
                     'family': family, 'split': split, 'statement': statement, 'proof': 'by\n  ' + body.replace('\n', '\n  ')})
    # Family, not random row, is the split unit. Variants stay together.
    for conclusion, proof in [('P', 'h.1'), ('Q', 'h.2')]:
        add('train', 'and_projection', f'∀ P Q : Prop, P ∧ Q → {conclusion}', f'intro P Q h\nexact {proof}')
    add('train', 'and_introduction', '∀ P Q : Prop, P → Q → P ∧ Q', 'intro P Q hp hq\nexact ⟨hp, hq⟩')
    add('train', 'and_introduction', '∀ P Q R : Prop, P → Q → R → P ∧ Q ∧ R', 'intro P Q R hp hq hr\nexact ⟨hp, hq, hr⟩')
    add('train', 'and_association', '∀ P Q R : Prop, P ∧ (Q ∧ R) → (P ∧ Q) ∧ R', 'intro P Q R h\nexact ⟨⟨h.1, h.2.1⟩, h.2.2⟩')
    add('train', 'and_association', '∀ P Q R : Prop, (P ∧ Q) ∧ R → P ∧ (Q ∧ R)', 'intro P Q R h\nexact ⟨h.1.1, h.1.2, h.2⟩')
    add('train', 'or_introduction', '∀ P Q : Prop, P → P ∨ Q', 'intro P Q hp\nexact Or.inl hp')
    add('train', 'or_introduction', '∀ P Q : Prop, Q → P ∨ Q', 'intro P Q hq\nexact Or.inr hq')
    add('train', 'or_elimination', '∀ P Q R : Prop, P ∨ Q → (P → R) → (Q → R) → R', 'intro P Q R h hp hq\nexact Or.elim h hp hq')
    add('train', 'or_elimination', '∀ P Q : Prop, P ∨ Q → (P → Q) → Q', 'intro P Q h hp\nexact Or.elim h hp id')
    add('train', 'implication_composition', '∀ P Q R : Prop, (P → Q) → (Q → R) → P → R', 'intro P Q R hpq hqr hp\nexact hqr (hpq hp)')
    add('train', 'implication_composition', '∀ P Q R S : Prop, (P → Q) → (Q → R) → (R → S) → P → S', 'intro P Q R S hpq hqr hrs hp\nexact hrs (hqr (hpq hp))')
    add('train', 'contradiction_elimination', '∀ P : Prop, P → ¬ P → False', 'intro P hp hn\nexact hn hp')
    add('train', 'contradiction_elimination', '∀ P Q : Prop, ¬ P → P → Q', 'intro P Q hn hp\nexact False.elim (hn hp)')
    add('train', 'iff_elimination', '∀ P Q : Prop, (P ↔ Q) → P → Q', 'intro P Q h hp\nexact h.mp hp')
    add('train', 'iff_elimination', '∀ P Q : Prop, (P ↔ Q) → Q → P', 'intro P Q h hq\nexact h.mpr hq')
    for k in (0, 5):
        add('train', 'forall_specialization', f'∀ p : ℕ → Prop, (∀ n, p n) → p {k}', f'intro p h\nexact h {k}')
        add('train', 'existential_witness', f'∀ p : ℕ → Prop, p {k} → ∃ n, p n', f'intro p h\nexact ⟨{k}, h⟩')
    add('train', 'equality_transitivity', '∀ a b c : ℕ, a = b → b = c → a = c', 'intro a b c hab hbc\nexact Eq.trans hab hbc')
    add('train', 'equality_transitivity', '∀ a b c : ℤ, a = b → b = c → c = a', 'intro a b c hab hbc\nexact Eq.symm (Eq.trans hab hbc)')
    for which, term in [('s', 'h.1'), ('t', 'h.2')]:
        add('train', 'intersection_membership', f'∀ s t : Set ℕ, ∀ x, x ∈ s ∩ t → x ∈ {which}', f'intro s t x h\nexact {term}')
    # Development validation: independent mathematical constructions.
    add('validation', 'order_transitivity', '∀ a b c : ℕ, a ≤ b → b ≤ c → a ≤ c', 'intro a b c h1 h2\nomega')
    add('validation', 'order_transitivity', '∀ a b c : ℤ, a < b → b ≤ c → a < c', 'intro a b c h1 h2\nomega')
    add('validation', 'positive_product', '∀ x y : ℝ, 0 < x → 0 < y → 0 < x * y', 'intro x y hx hy\npositivity')
    add('validation', 'positive_product', '∀ x y : ℝ, 0 ≤ x → 0 ≤ y → 0 ≤ x * y', 'intro x y hx hy\npositivity')
    add('validation', 'list_reverse', '∀ xs : List ℕ, xs.reverse.reverse = xs', 'intro xs\nsimp')
    add('validation', 'list_reverse', '∀ xs ys : List ℕ, (xs ++ ys).reverse = ys.reverse ++ xs.reverse', 'intro xs ys\nsimp')
    # Frozen test set, never emitted into train/validation JSONL.
    for k in (3, 7):
        add('test', 'nat_remainder_bound', f'∀ n : ℕ, n % {k} < {k}', 'intro n\nomega')
    for k, total in [(4, 6), (6, 15)]:
        add('test', 'finite_sum', f'(∑ i ∈ Finset.range {k}, i) = {total}', 'norm_num [Finset.sum_range_succ]')
    add('test', 'absolute_value', '∀ x : ℝ, 0 ≤ |x|', 'intro x\npositivity')
    add('test', 'absolute_value', '∀ x : ℝ, |-x| = |x|', 'intro x\nsimp')
    add('test', 'list_length', '∀ x : ℕ, ∀ xs : List ℕ, (x :: xs).length = xs.length + 1', 'intro x xs\nrfl')
    add('test', 'list_length', '∀ xs ys : List ℕ, (xs ++ ys).length = xs.length + ys.length', 'intro xs ys\nsimp')
    return rows


def bad_candidate(row):
    if row.get('bad'):
        return row['bad']  # a curriculum-authored realistic mistake, still Lean-checked to fail
    lines = row['proof'].splitlines()
    # A real elaboration/type failure, not a forbidden-command filter rejection.
    lines[-1] = '  exact True.intro' if int(digest(row['id'])[:2], 16) % 2 else '  exact council_missing_lemma'
    return '\n'.join(lines)


def make_prompt(row, failure=None):
    payload = {'problem': 'Prove the following fixed Lean proposition.', 'assumptions': '',
               'fixed_statement': row['statement'], 'review': '', 'verified_dependencies': [],
               'previous_attempts': [failure] if failure else []}
    if row.get('views'):
        payload['reformulations'] = row['views']
    return [{'role': 'system', 'content': PROOF_SYSTEM},
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]


def validate_partitions(rows, reserved):
    families, statements = {}, set()
    for row in rows:
        split = row['split']; family = row['family']; key = statement_key(row['statement'])
        if family in families and families[family] != split:
            raise ValueError('Semantic family crosses splits: ' + family)
        families[family] = split
        if key in statements or key in reserved:
            raise ValueError('Duplicate or reserved statement: ' + row['id'])
        statements.add(key)
        if split not in ('train', 'validation', 'test'):
            raise ValueError('Unknown split')


async def build(rows, verify, *, progress=None):
    datasets = {'train': [], 'validation': []}
    heldout, audit = [], []
    for row in rows:
        positive = await verify(row['statement'], row['proof'])
        if positive['status'] != 'verified':
            raise RuntimeError(f"Reference candidate {row['id']} is not verified: {positive['status']}\n{positive.get('log', '')}")
        negative_proof = bad_candidate(row)
        negative = await verify(row['statement'], negative_proof)
        if negative['status'] != 'failed':
            raise RuntimeError(f"Corruption {row['id']} must actually fail Lean, got {negative['status']}")
        failure = {'proof': negative_proof, 'status': 'failed', 'log': negative.get('log', '')[-6000:]}
        record = {'project_id': 'curriculum:' + row['family'], 'node_id': row['id'],
                  'family': row['family'], 'group_id': digest(row['family']),
                  'statement_key': statement_key(row['statement']), 'split': row['split'],
                  'source_sha256': positive['source_sha256'], 'toolchain': positive.get('toolchain'),
                  'mathlib': positive.get('mathlib'), 'image_id': positive.get('image_id'),
                  'axioms': positive.get('axioms', []), 'origin': 'council-original-elementary-curriculum-v1'}
        if row['split'] == 'test':
            heldout.append({**row, 'failed_attempt': failure, 'verification': record})
        else:
            completion = [{'role': 'assistant', 'content': json.dumps({'proof': row['proof'], 'explanation': ''}, ensure_ascii=False)}]
            for kind, previous in [('proof', None), ('repair', failure)]:
                datasets[row['split']].append({'prompt': make_prompt(row, previous), 'completion': completion,
                                              'metadata': {**record, 'kind': kind}})
        audit.append({**record, 'reference': positive, 'failed_candidate': negative, 'failed_proof': negative_proof})
        if progress:
            progress(row['id'])
    return datasets, heldout, audit


async def main(args):
    output = Path(args.output)
    if output.exists():
        raise SystemExit('Use a new output directory; verified datasets are immutable snapshots.')
    rows = curriculum()
    if args.limit_per_split:
        rows = [row for split in ('train', 'validation', 'test')
                for row in [r for r in rows if r['split'] == split][:args.limit_per_split]]
    reserved = json.loads((Path(__file__).resolve().parents[1] / 'benchmarks/small_theorems.json').read_text())
    validate_partitions(rows, {statement_key(r['statement']) for r in reserved})
    if args.describe:
        print(json.dumps({'targets': {s: sum(r['split'] == s for r in rows) for s in ('train', 'validation', 'test')},
                          'families': {s: sorted({r['family'] for r in rows if r['split'] == s}) for s in ('train', 'validation', 'test')}}, indent=2))
        return
    ready = await lean_runner.availability()
    if not ready['available']:
        raise SystemExit('Actual Lean verifier required: ' + ready['reason'])
    data, heldout, audit = await build(rows, lean_runner.verify, progress=lambda i: print('checked: ' + i, flush=True))
    output.mkdir(parents=True)
    hashes = {}
    for split, records in data.items():
        name = split + '.jsonl'; content = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records)
        (output / name).write_text(content); hashes[name] = digest(content)
    (output / 'heldout.json').write_text(json.dumps(heldout, ensure_ascii=False, indent=2))
    manifest = {'format_version': 1, 'created_at': time.time(), 'counts': {s: len(v) for s, v in data.items()},
                'files_sha256': hashes, 'heldout_sha256': digest((output / 'heldout.json').read_text()),
                'family_splits': {r['family']: r['split'] for r in rows}, 'audit': audit,
                'purpose': 'Pilot proof-code and error-repair training; not a novel-math benchmark.',
                'limitations': 'Hand-authored family split, no claim to cover all logical equivalences. Training targets do not certify explanatory prose.'}
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({'output': str(output), 'counts': manifest['counts'], 'heldout': len(heldout)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    parser.add_argument('--describe', action='store_true')
    parser.add_argument('--limit-per-split', type=int, choices=range(1, 25))
    asyncio.run(main(parser.parse_args()))
