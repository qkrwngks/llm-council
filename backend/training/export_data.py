"""Re-verify stored proofs, group related problems, export conversational SFT JSONL.

Run from repo root with PYTHONPATH=backend. Never uploads data or starts training.
"""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / '.env')

import lean_runner
import storage
from proof_orchestrator import PROOF_SYSTEM, dependencies


def statement_key(statement):
    # Conservative textual deduplication, not an equivalence decision procedure.
    return hashlib.sha256(''.join(statement.split()).encode()).hexdigest()


def problem_groups(projects):
    """Union whole projects sharing ANY statement, keeping dependencies together."""
    parent = list(range(len(projects)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    seen = {}
    for i, p in enumerate(projects):
        for n in p['nodes']:
            key = statement_key(n['statement'])
            if key in seen:
                parent[root(i)] = root(seen[key])
            seen[key] = i
    keys = {}
    for i, p in enumerate(projects):
        keys.setdefault(root(i), set()).update(statement_key(n['statement']) for n in p['nodes'])
    identifiers = {r: hashlib.sha256('|'.join(sorted(k)).encode()).hexdigest() for r, k in keys.items()}
    return [identifiers[root(i)] for i in range(len(projects))]


def make_example(project, node, proof, deps, previous=None):
    payload = {
        'problem': project['problem'], 'assumptions': project['assumptions'],
        'fixed_statement': node['statement'], 'review': '',
        'verified_dependencies': [{'id': d['id'], 'statement': d['statement']} for d in deps],
        'previous_attempts': previous or [],
    }
    return {
        'prompt': [{'role': 'system', 'content': PROOF_SYSTEM},
                   {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}],
        # Explanations from LLMs were not kernel-checked; do not train them as truth.
        'completion': [{'role': 'assistant', 'content': json.dumps({'proof': proof, 'explanation': ''}, ensure_ascii=False)}],
    }


async def collect(projects, reserved_keys, val_percent=20, seed='council-v1'):
    groups = problem_groups(projects)
    reserved_groups = {g for p, g in zip(projects, groups)
                       if any(statement_key(n['statement']) in reserved_keys for n in p['nodes'])}
    datasets = {'train': [], 'validation': []}
    audit = []
    seen = set()
    for p, group in zip(projects, groups):
        split = 'validation' if int(hashlib.sha256((seed + group).encode()).hexdigest()[:8], 16) % 100 < val_percent else 'train'
        for node in p['nodes']:
            record = {'project_id': p['id'], 'node_id': node['id'], 'group_id': group}
            if group in reserved_groups:
                audit.append({**record, 'excluded': 'reserved_benchmark_family'})
                continue
            if p['status'] == 'running' or not node['confirmed'] or node['status'] != 'verified' or not node.get('proof'):
                audit.append({**record, 'excluded': 'not_verified_or_not_confirmed'})
                continue
            try:
                deps = dependencies(p, node)
                result = await lean_runner.verify(node['statement'], node['proof'], deps)
            except (ValueError, KeyError) as exc:
                audit.append({**record, 'excluded': 'invalid_dependencies', 'detail': str(exc)})
                continue
            if result['status'] in ('unavailable', 'timeout'):
                # Do not silently bias the dataset by infrastructure failure.
                raise RuntimeError('재검증 미완료: ' + result.get('log', result['status']))
            if result['status'] != 'verified':
                audit.append({**record, 'excluded': 'reverification_failed', 'status': result['status']})
                continue
            key = statement_key(node['statement'])
            # One canonical proof per exact proposition; variants are grouped.
            if key in seen:
                audit.append({**record, 'excluded': 'duplicate_statement'})
                continue
            seen.add(key)
            metadata = {**record, 'statement_key': key, 'split': split,
                        'source_sha256': result['source_sha256'], 'image_id': result.get('image_id'),
                        'toolchain': result.get('toolchain'), 'mathlib': result.get('mathlib'),
                        'axioms': result.get('axioms', [])}
            datasets[split].append({**make_example(p, node, node['proof'], deps), 'metadata': {**metadata, 'kind': 'proof'}})
            # Only a recorded Lean failure preceding this exact successful proof
            # is eligible as a repair input. A timeout is not a mathematical error.
            previous = None
            for attempt in node['attempts']:
                if attempt['status'] == 'verified' and attempt['proof'] == node['proof']:
                    break
                if attempt['status'] == 'failed' and attempt.get('source_sha256') and attempt.get('log'):
                    previous = {'proof': attempt['proof'], 'status': 'failed', 'log': attempt['log'][-8000:]}
            if previous:
                datasets[split].append({**make_example(p, node, node['proof'], deps, [previous]),
                                        'metadata': {**metadata, 'kind': 'repair'}})
            audit.append({**metadata, 'included': True})
    return datasets, audit


async def export(args):
    if not 1 <= args.val_percent <= 50:
        raise SystemExit('--val-percent는 1~50이어야 합니다.')
    if not Path(storage.DB_PATH).is_file():
        raise SystemExit('연구 DB가 없습니다. 먼저 Council에서 프로젝트를 만드세요.')
    storage.init_research()
    projects = [storage.get_project(p['id']) for p in storage.list_projects()]
    if not any(n['status'] == 'verified' for p in projects for n in p['nodes']):
        raise SystemExit('학습 가능한 검증 증명이 없습니다. 먼저 실제 Lean 검증을 완료하세요.')
    ready = await lean_runner.availability()
    if not ready['available']:
        raise SystemExit('Lean 재검증이 필요합니다: ' + ready['reason'])
    reserve_bytes = {Path(p).name: Path(p).read_bytes() for p in args.reserve}
    reserved = [r for raw in reserve_bytes.values() for r in json.loads(raw)]
    datasets, audit = await collect(projects, {statement_key(r['statement']) for r in reserved}, args.val_percent, args.seed)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    files = {}
    for split, rows in datasets.items():
        data = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)
        filename = split + '.jsonl'
        (output / filename).write_text(data)
        files[filename] = hashlib.sha256(data.encode()).hexdigest()
    manifest = {'format_version': 1, 'seed': args.seed, 'val_percent': args.val_percent,
                'counts': {k: len(v) for k, v in datasets.items()}, 'files_sha256': files,
                'reserved_files_sha256': {name: hashlib.sha256(raw).hexdigest()
                                          for name, raw in reserve_bytes.items()},
                'audit': audit, 'note': 'Exact textual grouping only; semantic near-duplicates require review.'}
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({'output': str(output), 'counts': manifest['counts']}, ensure_ascii=False))
    if not all(datasets.values()):
        print('데이터가 부족해 학습 또는 검증 분할이 비었습니다. 이 데이터셋으로 학습을 시작하지 마세요.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, help='새로 만들 출력 디렉터리')
    parser.add_argument('--reserve', nargs='*', help='평가 오염 방지를 위해 제외할 벤치마크 파일들',
                        default=[str(p) for p in sorted((Path(__file__).resolve().parents[1] / 'benchmarks').glob('*.json'))])
    parser.add_argument('--val-percent', type=int, default=20)
    parser.add_argument('--seed', default='council-v1')
    asyncio.run(export(parser.parse_args()))
