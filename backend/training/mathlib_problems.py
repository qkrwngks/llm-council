"""Round-4 problem pool: distinct Mathlib theorems restated as standalone propositions.

Each problem is a real Mathlib theorem over ℝ/ℕ/ℤ/ℚ, so every problem is its own
proof idea (no numeric template variants). A conversion counts only if Lean
accepts the reference proof `intro …; exact <Name> <explicit args>`, which shows
the standalone proposition is exactly the theorem's type.

Splits are by Mathlib directory (e.g. Mathlib/Analysis/SpecialFunctions), so a
test theorem never shares a source area, and thus its neighbouring lemmas, with
training. The test set is fixed here, before any collection or training.
"""
import argparse
import asyncio
import hashlib
import json
import random
import re
import time
from pathlib import Path

import lean_runner
import theorem_retrieval
from batch_verify import verify_many
from theorem_retrieval import statement_key

SKIP = ('[', 'Type', 'Sort', 'α', 'β', 'γ', '𝕜', ':=', '@', '∫', '∑', '∏', 'Filter', '𝓝', '⦃', 'deriv',
        '\\', '--', 'fun ', '↦', '·', 'Set ', 'Finset', 'Matrix', 'Polynomial', '→ₗ', '≃', '%[')
TYPES = ('ℝ', 'ℕ', 'ℤ', 'ℚ')
SPLITS = {'test': 15, 'validation': 10}  # percent of source areas; the rest is train


def _groups(text):
    """Leading binder groups '(…)' / '{…}' and the remainder; None if malformed."""
    groups, i = [], 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text) or text[i] not in '({':
            return groups, text[i:]
        depth, j = 0, i
        while j < len(text):
            depth += text[j] in '({[⟨'
            depth -= text[j] in ')}]⟩'
            if depth == 0:
                break
            j += 1
        if depth:
            return None
        groups.append((text[i], text[i + 1:j]))
        i = j + 1


def convert(record):
    """Mathlib record -> problem dict, or None if outside the supported fragment."""
    match = re.match(r"(?:theorem|lemma)\s+(\S+)\s*(.*)$", record['declaration'], re.S)
    if not match or any(s in match.group(2) for s in SKIP):
        return None
    parsed = _groups(match.group(2))
    if not parsed or not parsed[1].lstrip().startswith(':'):
        return None
    groups, rest = parsed
    conclusion = ' '.join(rest.lstrip()[1:].split())
    binders, names, explicit = [], [], []
    for bracket, body in groups:
        if ':' not in body:
            return None
        variables, kind = body.split(':', 1)
        variables = variables.split()
        if not variables or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_']*|[εδ]", v) for v in variables):
            return None
        binders.append(f"({' '.join(variables)} :{kind})")
        names += variables
        if bracket == '(':
            explicit += variables
    statement = (f"∀ {' '.join(binders)}, {conclusion}" if binders else conclusion)
    statement = ' '.join(statement.split())
    if not any(t in statement for t in TYPES) or len(statement) > 300 or not conclusion:
        return None
    # Single-letter free variables come from a `variable` block we cannot see.
    free = set(re.findall(r"(?<![\w.'])([a-zA-Zεδ])(?![\w'])", conclusion)) - set(names)
    if free:
        return None
    intro = f"intro {' '.join(names)}\n  " if names else ''
    proof = f"by\n  {intro}exact {' '.join([record['name']] + explicit)}"
    try:
        lean_runner.source_for(statement, proof, [])
    except ValueError:
        return None
    parts = record['source_file'].split('/')
    return {'id': record['name'], 'name': record['name'], 'statement': statement, 'reference_proof': proof,
            'area': '/'.join(parts[:3]), 'source_file': record['source_file'], 'source_line': record['source_line'],
            'source_url': record.get('source_url'), 'source_sha256': record.get('source_sha256')}


def split_of(area, seed):
    bucket = int(hashlib.sha256((seed + area).encode()).hexdigest()[:8], 16) % 100
    if bucket < SPLITS['test']:
        return 'test'
    return 'validation' if bucket < SPLITS['test'] + SPLITS['validation'] else 'train'


def pick(rows, count, per_area, rng):
    """Spread a fixed-size selection over as many source areas as possible."""
    by_area = {}
    for r in rows:
        by_area.setdefault(r['area'], []).append(r)
    for items in by_area.values():
        rng.shuffle(items)
    chosen, round_ = [], 0
    while len(chosen) < count and round_ < per_area:
        for area in sorted(by_area):
            if round_ < len(by_area[area]) and len(chosen) < count:
                chosen.append(by_area[area][round_])
        round_ += 1
    return chosen


async def main(args):
    output = Path(args.output)
    if output.exists():
        raise SystemExit('Problem pools are immutable snapshots; choose a new path.')
    records, _, mode = theorem_retrieval._library_records()
    if mode != 'source_index':
        raise SystemExit('A real Mathlib source index is required.')
    benchmarks = sorted((Path(__file__).resolve().parents[1] / 'benchmarks').glob('*.json'))
    reserved = {statement_key(r['statement']) for f in benchmarks for r in json.loads(f.read_text())}
    seen, problems = set(), []
    for record in records:
        problem = convert(record)
        key = problem and statement_key(problem['statement'])
        if problem and key not in reserved and key not in seen:
            seen.add(key)
            problems.append({**problem, 'split': split_of(problem['area'], args.seed)})
    rng = random.Random(args.seed)
    rng.shuffle(problems)
    candidates = problems[:args.max_candidates]
    print(json.dumps({'converted': len(problems), 'checking': len(candidates)}), flush=True)
    # One pass: batch errors are attributed per goal, unaffected goals re-checked
    # together, and goals that cannot finish in time are excluded (status timeout).
    certified, uncheckable = [], 0
    for start in range(0, len(candidates), args.batch_size):
        chunk = candidates[start:start + args.batch_size]
        results = await verify_many([(p['statement'], p['reference_proof']) for p in chunk], timeout=300)
        for p, result in zip(chunk, results):
            uncheckable += result['status'] == 'timeout'
            if result['status'] == 'verified':
                certified.append({**p, 'reference_verification': {k: result.get(k) for k in (
                    'status', 'axioms', 'source_sha256', 'image_id', 'toolchain', 'mathlib')}})
        print(f'checked {start + len(chunk)}/{len(candidates)}, certified {len(certified)}', flush=True)
    splits = {s: [p for p in certified if p['split'] == s] for s in ('train', 'validation', 'test')}
    splits['test'] = pick(splits['test'], args.test_size, args.per_area, rng)
    splits['validation'] = pick(splits['validation'], args.validation_size, args.per_area, rng)
    output.mkdir(parents=True)
    hashes = {}
    for split, rows in splits.items():
        content = json.dumps(rows, ensure_ascii=False, indent=1)
        (output / f'{split}.json').write_text(content)
        hashes[f'{split}.json'] = hashlib.sha256(content.encode()).hexdigest()
    manifest = {
        'format_version': 1, 'created_at': time.time(), 'seed': args.seed, 'index_mode': mode,
        'toolchain': theorem_retrieval.PINNED_TOOLCHAIN, 'converted': len(problems), 'checked': len(candidates),
        'certified': len(certified), 'uncheckable_excluded': uncheckable, 'files_sha256': hashes,
        'counts': {s: len(r) for s, r in splits.items()},
        'areas': {s: sorted({p['area'] for p in r}) for s, r in splits.items()},
        'split_rule': 'sha256(seed + Mathlib directory) bucket; test/validation areas never appear in train',
        'reserved_benchmarks': [f.name for f in benchmarks],
        'limitations': 'Restricted to source-extracted declarations over ℝ/ℕ/ℤ/ℚ without type classes, '
                       'sets, sums or binders the converter cannot parse. A model may know a theorem by name; '
                       'proofs that cite the source theorem itself are counted separately.',
    }
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({k: manifest[k] for k in ('converted', 'checked', 'certified', 'counts')}), flush=True)
    print(json.dumps({s: len(a) for s, a in manifest['areas'].items()}))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--output', required=True)
    p.add_argument('--seed', default='round4')
    p.add_argument('--max-candidates', type=int, default=3000)
    p.add_argument('--batch-size', type=int, default=48)
    p.add_argument('--test-size', type=int, default=60)
    p.add_argument('--validation-size', type=int, default=40)
    p.add_argument('--per-area', type=int, default=4)
    asyncio.run(main(p.parse_args()))
