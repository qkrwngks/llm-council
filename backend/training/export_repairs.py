"""Turn real repair-loop traces into SFT data (round 4).

Only actual model trajectories are used. An example's input is the exact prompt
the model saw at that attempt (recorded by repair_loop); nothing learned later,
such as the successful proof or new hints, is written back into it. Every
target proof is re-verified, and every failed proof shown in a repair prompt is
re-checked to still fail, in the current Lean environment.

Example kinds:
  repair     – an attempt verified after at least one real Lean failure of the same
               fixed statement; the prompt contains that failure.
  first_try  – verified at the first generation (no repair). Counted separately.
Replayed rows from earlier datasets are marked synthetic and counted apart.
"""
import argparse
import asyncio
import hashlib
import json
import random
import re
import time
from collections import Counter
from pathlib import Path

from batch_verify import verify_many
from repair_trace_audit import file_digest
from run_repair_loop import read_jsonl
from theorem_retrieval import statement_key
from train_lora import load_dataset_files

REAL_FAILURES = ('failed', 'rejected')  # unavailable/timeout/interrupted are never mathematical errors


def error_kind(log, proof):
    """Heuristic label for a failed attempt, from its Lean log. Reported as heuristic."""
    text = (log or '').lower()
    if 'unknown identifier' in text or 'unknown constant' in text or 'unknown namespace' in text:
        return 'unknown_name'
    if any(s in text for s in ('type mismatch', 'application type mismatch', 'function expected',
                               'failed to synthesize', 'invalid argument', 'has type')):
        return 'type_or_application'
    if 'ring' in text and ('failed' in text or 'ring_nf' in text):
        return 'wrong_identity'
    if 'induction' in proof and re.search(r'\bih\b|succ', text):
        return 'induction_step'
    if any(s in text for s in ('linarith failed', 'positivity', 'nlinarith', 'failed to prove')):
        return 'arithmetic_closing'
    if any(s in text for s in ('unexpected token', 'expected', '지원하지', '허용하지', '형식')):
        return 'syntax_or_policy'
    if 'unsolved goals' in text:
        return 'unsolved_goals'
    return 'other'


def examples_from(result, system, writer=None):
    """The problem's first verified attempt as one example (None if none verified),
    with the exact prompt the model saw at that attempt."""
    attempts = result['attempts']
    j = next((j for j, a in enumerate(attempts) if a['status'] == 'verified'), None)
    if j is None:
        return None
    attempt, prompt = attempts[j], attempts[j]['search']['prompt']
    failures = [a for a in attempts[:j] if a['status'] in REAL_FAILURES]
    shown = [s for s in json.loads(prompt)['previous_attempts'] if s['status'] in REAL_FAILURES]
    if failures and shown:
        kind = 'repair'
    elif j == 0:
        kind = 'first_try'
    else:
        kind = 'retry_without_real_failure'  # e.g. after invalid output only; not a repair pair
    return {
        'prompt': [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}],
        'completion': [{'role': 'assistant', 'content': json.dumps({'proof': attempt['proof'], 'explanation': ''},
                                                                   ensure_ascii=False)}],
        'metadata': {'kind': kind, 'origin': 'real_model_trace', 'problem_id': result['id'], 'area': result['area'],
                     'statement_key': statement_key(result['statement']), 'attempt_index': j,
                     'error_kinds': [error_kind(a.get('log'), a.get('proof') or '') for a in failures],
                     'system_sha256': attempt['search']['system_sha256'],
                     'cites_source_theorem': result['name'] in attempt['proof'],
                     'trace_source_sha256': attempt.get('source_sha256'), 'writer': writer,
                     # train_lora's loader: areas are disjoint across splits, so they are the groups.
                     'group_id': result['area']},
        '_statement': result['statement'], '_proof': attempt['proof'],
        '_failed_inputs': [s['proof'] for s in shown if s.get('proof')],
    }


async def reverify(splits, batch_size=24):
    """Targets must verify and repair inputs must still fail, now. All pairs of
    all splits are checked together so partial batches share Lean start-ups."""
    pairs, owners = [], []
    for split, rows in splits.items():
        for i, r in enumerate(rows):
            pairs.append((r['_statement'], r['_proof'])); owners.append((split, i, 'target'))
            for proof in r['_failed_inputs']:
                pairs.append((r['_statement'], proof)); owners.append((split, i, 'input'))
    results = await _verify_all(pairs, batch_size)
    target, now_passes = {}, set()
    for (split, i, role), result in zip(owners, results):
        if role == 'target':
            target[split, i] = result
        elif result['status'] not in REAL_FAILURES:
            now_passes.add((split, i))
    kept, dropped = {}, {}
    for split, rows in splits.items():
        kept[split], dropped[split] = [], []
        for i, row in enumerate(rows):
            result = target[split, i]
            if result['status'] != 'verified':
                dropped[split].append({'problem_id': row['metadata']['problem_id'], 'reason': 'target_not_reverified'})
            elif (split, i) in now_passes:
                dropped[split].append({'problem_id': row['metadata']['problem_id'], 'reason': 'failed_input_now_passes'})
            else:
                row['metadata'].update(reverified_source_sha256=result['source_sha256'], source_sha256=result['source_sha256'],
                                   split=split, image_id=result.get('image_id'), axioms=result.get('axioms', []))
                kept[split].append({k: v for k, v in row.items() if not k.startswith('_') or k == '_rank'})
    return kept, dropped


async def _verify_all(pairs, batch_size):
    results = []
    for start in range(0, len(pairs), batch_size):
        results += await verify_many(pairs[start:start + batch_size])
    for r in results:
        if r['status'] in ('unavailable', 'timeout'):
            raise RuntimeError('Re-verification incomplete; refusing to bias the dataset: ' + r['status'])
    return results


def load(directory):
    return json.loads((Path(directory) / 'manifest.json').read_text()), read_jsonl(Path(directory) / 'results.jsonl')


async def main(args):
    output = Path(args.output)
    if output.exists():
        raise SystemExit('Datasets are immutable snapshots; choose a new output directory.')
    splits, sources, systems = {'train': [], 'validation': []}, {}, set()
    skipped = Counter()
    test_keys = {statement_key(p['statement']) for p in json.loads(Path(args.test_problems).read_text())}
    for split, directories in (('train', args.train), ('validation', args.validation)):
        for rank, directory in enumerate(directories):
            manifest, results = load(directory)
            systems.add(manifest['proof_system_sha256'])
            sources[directory] = {'split': split, 'problems_sha256': manifest['problems_sha256'],
                                  'writer': manifest.get('writer'), 'api_model': manifest.get('api_model'),
                                  'api_options': manifest.get('api_options'),
                                  'prover_weights_sha256': manifest.get('prover_weights_sha256'),
                                  'adapter_sha256': manifest['adapter_sha256'], 'settings': manifest['settings'],
                                  'proof_system_sha256': manifest['proof_system_sha256'], 'problems': len(results)}
            writer = manifest.get('api_model') or manifest.get('writer') or manifest.get('run')
            for result in results:
                if statement_key(result['statement']) in test_keys:
                    raise SystemExit('A test problem appears in collected traces.')
                row = examples_from(result, manifest['proof_system'], writer)
                if row is None:
                    continue
                if row['metadata']['cites_source_theorem'] and not args.keep_cites:
                    skipped['cites_source_theorem'] += 1  # recalled the answer's name; not a proof skill
                    continue
                row['_rank'] = (row['metadata']['kind'] != 'repair', rank)
                splits[split].append(row)
    if len(systems) != 1:
        raise SystemExit('Traces used different PROOF_SYSTEM versions; export them separately.')
    splits, audit = await reverify(splits)
    # One example per statement, chosen after re-verification so a candidate that no
    # longer verifies cannot crowd out a valid one. Rule: a repair pair beats a
    # first-try success; then the directory listed first wins.
    for split, rows in splits.items():
        best = {}
        for row in sorted(rows, key=lambda r: r.pop('_rank')):
            if row['metadata']['statement_key'] in best:
                skipped['duplicate_statement'] += 1
            else:
                best[row['metadata']['statement_key']] = row
        splits[split] = list(best.values())
    replay = []
    if args.replay_from and args.replay_count:
        rows = load_dataset_files(args.replay_from)[0]['train']  # hash- and count-checked
        random.Random(args.seed).shuffle(rows)
        for row in rows[:args.replay_count]:
            row['metadata'] = {**row['metadata'], 'origin': 'replay_synthetic_curriculum', 'replayed_from': args.replay_from}
            replay.append(row)  # keeps its own original system prompt version
        splits['train'] += replay
    output.mkdir(parents=True)
    hashes = {}
    for split, rows in splits.items():
        content = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows)
        (output / f'{split}.jsonl').write_text(content)
        hashes[f'{split}.jsonl'] = hashlib.sha256(content.encode()).hexdigest()

    def tally(rows):
        return dict(Counter(r['metadata'].get('origin', 'unknown') + ':' + r['metadata'].get('kind', 'unknown')
                            for r in rows))

    error_counts = dict(Counter(kind for r in splits['train'] + splits['validation']
                                if r['metadata'].get('origin') == 'real_model_trace' and r['metadata'].get('kind') == 'repair'
                                for kind in set(r['metadata']['error_kinds'])))
    manifest = {'format_version': 1, 'created_at': time.time(), 'files_sha256': hashes, 'sources': sources,
                'proof_system_sha256': systems.pop(), 'counts': {s: len(r) for s, r in splits.items()},
                'kinds': {s: tally(r) for s, r in splits.items()}, 'repair_error_kinds_heuristic': error_counts,
                'distinct_problems': {s: len({r['metadata'].get('problem_id') for r in rows
                                              if r['metadata'].get('origin') == 'real_model_trace'})
                                      for s, rows in splits.items()},
                'cites_source_theorem': sum(r['metadata'].get('cites_source_theorem', False)
                                            for rows in splits.values() for r in rows),
                'reverification_dropped': audit, 'skipped': dict(skipped),
                'dedupe_rule': 'one example per statement_key after re-verification; repair beats first_try, '
                               'then the earlier --train/--validation directory wins',
                'writers': {s: dict(Counter(r['metadata'].get('writer') for r in rows
                                            if r['metadata'].get('origin') == 'real_model_trace'))
                            for s, rows in splits.items()}, 'test_problems_sha256': file_digest(args.test_problems),
                'replay': {'from': args.replay_from, 'count': len(replay)} if replay else None,
                'note': 'Traces are distilled from the listed writer models (not this model). '
                        'repair = real Lean failure followed by a verified proof of the same fixed statement. '
                        'error kinds are log heuristics. Replay rows are synthetic curriculum data.'}
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({k: manifest[k] for k in ('counts', 'kinds', 'distinct_problems', 'repair_error_kinds_heuristic')},
                     ensure_ascii=False, indent=1))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--train', nargs='+', required=True, help='trace directories from train-split problems')
    p.add_argument('--validation', nargs='+', required=True, help='trace directories from validation-split problems')
    p.add_argument('--test-problems', required=True, help='fixed test problem file; must not overlap')
    p.add_argument('--output', required=True)
    p.add_argument('--replay-from')
    p.add_argument('--replay-count', type=int, default=0)
    p.add_argument('--seed', default='round4')
    p.add_argument('--keep-cites', action='store_true', help='keep proofs that cite the source theorem by name')
    asyncio.run(main(p.parse_args()))
