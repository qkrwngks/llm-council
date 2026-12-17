"""Read-only integrity audit of specialist evaluation artifacts; does not run Lean.

This validates recorded evidence and denominators, not the authenticity of logs.
Use fresh Lean replay separately when certifying a result. No GPU, DB or API access.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import lean_runner


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def statement_key(text):
    return sha(''.join(text.split()).encode())


def audit(report_path, run_path, data_path, heldout_path=None):
    report_path, run, data = Path(report_path), Path(run_path), Path(data_path)
    heldout_dir = Path(heldout_path) if heldout_path else data
    report = json.loads(report_path.read_text())
    runtime_bytes = (run / 'training_manifest.json').read_bytes()
    runtime = json.loads(runtime_bytes)
    manifest_bytes = (data / 'manifest.json').read_bytes()
    manifest = json.loads(manifest_bytes)
    heldout_meta = json.loads((heldout_dir / 'manifest.json').read_text())
    heldout_bytes = (heldout_dir / 'heldout.json').read_bytes()
    problems = json.loads(heldout_bytes)
    errors, warnings = [], []
    def check(condition, message):
        if not condition:
            errors.append(message)
    check(runtime.get('status') == 'completed', 'Training is not completed')
    check(report.get('status') == 'completed', 'Evaluation is not completed')
    check(runtime.get('dataset_manifest_sha256') == sha(manifest_bytes), 'Training dataset manifest hash mismatch')
    check(report.get('training_manifest_sha256') == sha(runtime_bytes), 'Evaluation training manifest hash mismatch')
    check(heldout_meta.get('heldout_sha256') == sha(heldout_bytes), 'Heldout file hash mismatch')
    check(report.get('heldout_sha256') == sha(heldout_bytes), 'Evaluation heldout hash mismatch')
    check(report.get('model') == runtime.get('config', {}).get('model'), 'Base model snapshot mismatch')
    adapter = run / 'adapter/adapters.safetensors'
    check(adapter.is_file() and adapter.stat().st_size > 0, 'Missing or empty adapter')
    best = run / 'adapter/best_adapters.safetensors'
    if runtime.get('early_stopping', {}).get('restored_best'):
        check(best.is_file() and adapter.is_file() and sha(best.read_bytes()) == sha(adapter.read_bytes()),
              'Selected best adapter was not restored')
    if 'adapter_sha256' in report and adapter.is_file():
        check(report['adapter_sha256'] == sha(adapter.read_bytes()), 'Evaluation adapter hash mismatch')
    else:
        warnings.append('Evaluation has no adapter hash; cannot establish which current weights generated it')
    datasets = {}
    for split in ('train', 'validation'):
        name = split + '.jsonl'
        raw = (data / name).read_bytes()
        check(manifest.get('files_sha256', {}).get(name) == sha(raw), split + ' file hash mismatch')
        rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
        check(len(rows) == manifest['counts'][split], split + ' row count mismatch')
        keys, families = set(), set()
        for row in rows:
            payload = json.loads(row['prompt'][-1]['content'])
            key = statement_key(payload['fixed_statement'])
            check(row['metadata']['split'] == split, split + ' metadata split mismatch')
            check(row['metadata']['statement_key'] == key, split + ' metadata statement hash mismatch')
            keys.add(key)
            if row['metadata'].get('family'):
                families.add(row['metadata']['family'])
        datasets[split] = (keys, families)
    check(not datasets['train'][0] & datasets['validation'][0], 'Train/validation statement overlap')
    check(not datasets['train'][1] & datasets['validation'][1], 'Train/validation family overlap')
    ids = [p['id'] for p in problems]
    check(len(set(ids)) == len(ids) and bool(ids), 'Heldout IDs are empty or duplicated')
    test_keys = {statement_key(p['statement']) for p in problems}
    check(len(test_keys) == len(problems), 'Heldout statements are duplicated')
    test_families = {p['family'] for p in problems}
    for split, (keys, families) in datasets.items():
        check(not keys & test_keys, split + '/heldout statement overlap')
        check(not families & test_families, split + '/heldout family overlap')
    by_id = {p['id']: p for p in problems}
    modes = {}
    for row in report['results']:
        mode = row['mode']
        modes.setdefault(mode, []).append(row)
        check(row['id'] in by_id, 'Unknown evaluated problem: ' + row['id'])
        if row['id'] not in by_id:
            continue
        check(row['family'] == by_id[row['id']]['family'], 'Evaluation family mismatch: ' + row['id'])
        status = row['status']
        check(status in ('verified', 'failed', 'rejected', 'invalid_output', 'timeout', 'unavailable'),
              'Unknown result status: ' + str(status))
        check(status != 'unavailable', 'Completed evaluation contains verifier infrastructure failure')
        if status == 'timeout':
            warnings.append('Verifier timeout: ' + mode + '/' + row['id'])
        if status == 'verified':
            v = row.get('verification', {})
            check(v.get('status') == 'verified', 'Success without verifier success: ' + row['id'])
            source = v.get('source', '')
            check(bool(source) and sha(source.encode()) == v.get('source_sha256'), 'Verification source hash mismatch: ' + row['id'])
            try:
                expected = lean_runner.source_for(by_id[row['id']]['statement'], row['proof'], [])
            except (ValueError, KeyError):
                expected = None
            check(expected is not None and source == expected, 'Verified source differs from fixed goal/proof: ' + row['id'])
            check(lean_runner.parse_result(0, v.get('log', ''))['status'] == 'verified', 'Missing/disallowed axiom evidence: ' + row['id'])
            check(set(v.get('axioms', [])) <= lean_runner.ALLOWED_AXIOMS, 'Disallowed recorded axioms: ' + row['id'])
    check(bool(modes), 'No evaluated models')
    summary, details = {}, {}
    for mode, rows in modes.items():
        counts = Counter(r['id'] for r in rows)
        check(set(counts) == set(ids) and all(n == 1 for n in counts.values()),
              'Model has missing/duplicate problems: ' + mode)
        statuses = Counter(r['status'] for r in rows)
        summary[mode] = {'verified': statuses['verified'], 'total': len(rows)}
        details[mode] = {'statuses': dict(statuses), 'families': len({r['family'] for r in rows})}
    check(report.get('summary') == summary, 'Declared summary disagrees with raw results')
    budget = report.get('attempts_per_problem')
    check(isinstance(budget, int) and not isinstance(budget, bool) and budget >= 1, 'Invalid attempt budget')
    if budget != 1:
        warnings.append('Multi-attempt budget needs a separate full trajectory audit; this audit checks final-result rows only')
    return {'status': 'passed' if not errors else 'failed',
            'ready_for_comparison': not errors and not warnings, 'errors': errors,
            'warnings': list(dict.fromkeys(warnings)), 'summary': summary, 'details': details,
            'heldout_statements': len(problems), 'heldout_families': len(test_families),
            'scope': 'Artifact integrity only; no model inference or fresh Lean verification',
            'inputs': {'report': str(report_path.resolve()), 'report_sha256': sha(report_path.read_bytes()),
                       'training_manifest_sha256': sha(runtime_bytes), 'dataset_manifest_sha256': sha(manifest_bytes),
                       'heldout_sha256': sha(heldout_bytes)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', required=True)
    parser.add_argument('--run', required=True)
    parser.add_argument('--data', required=True)
    parser.add_argument('--heldout-data')
    parser.add_argument('--output')
    args = parser.parse_args()
    try:
        result = audit(args.report, args.run, args.data, args.heldout_data)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {'status': 'failed', 'errors': ['Cannot audit malformed/missing artifact: ' + str(exc)]}
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['status'] == 'passed' else 1)


if __name__ == '__main__':
    main()
