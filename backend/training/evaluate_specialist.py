"""Matched, greedy, one-attempt repair evaluation on untouched theorem families."""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]


def verify(statement, proof):
    script = ('import asyncio,json,sys,lean_runner; d=json.load(sys.stdin); '
              'print(json.dumps(asyncio.run(lean_runner.verify(d["statement"],d["proof"]))))')
    env = dict(os.environ, PYTHONPATH=str(ROOT / 'backend'))
    result = subprocess.run([str(ROOT / 'backend/.venv/bin/python'), '-c', script],
                            input=json.dumps({'statement': statement, 'proof': proof}), text=True,
                            capture_output=True, env=env, timeout=90)
    if result.returncode:
        raise RuntimeError(result.stderr[-2000:])
    answer = json.loads(result.stdout)
    if answer['status'] == 'unavailable':
        raise RuntimeError(answer.get('log', 'Lean unavailable'))
    return answer


def prompt_for(row, system, views=True, tools=True):
    payload = {'problem': 'Prove the following fixed Lean proposition.', 'assumptions': '',
               'fixed_statement': row['statement'], 'review': '', 'verified_dependencies': [],
               'previous_attempts': [row['failed_attempt']]}
    if views and row.get('views'):
        payload['reformulations'] = [v if tools else {k: v[k] for k in ('field', 'restatement')}
                                     for v in row['views']]
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]


def parse_proof(output):
    output = output.strip()
    if output.startswith('```'):
        output = output.split('\n', 1)[1].rsplit('```', 1)[0]
    data = json.loads(output)
    if not isinstance(data, dict) or not isinstance(data.get('proof'), str):
        raise ValueError('Missing proof string')
    return data['proof']


def main(args):
    from train_mlx import gpu_setup
    mx, device = gpu_setup(8)
    from mlx_lm import load, generate
    from mlx_lm.sample_utils import make_sampler
    run = Path(args.run)
    manifest = json.loads((run / 'training_manifest.json').read_text())
    if manifest['status'] != 'completed':
        raise ValueError('학습이 완료된 실행을 지정하세요.')
    dataset = Path(args.data)
    dataset_manifest = dataset / 'manifest.json'
    if hashlib.sha256(dataset_manifest.read_bytes()).hexdigest() != manifest['dataset_manifest_sha256']:
        raise ValueError('학습 데이터셋 manifest가 일치하지 않습니다.')
    metadata = json.loads(dataset_manifest.read_text())
    # The system prompt always comes from the training data; the problems may come
    # from another dataset (e.g. an earlier round's heldout, to detect forgetting).
    heldout_dir = Path(args.heldout_data) if args.heldout_data else dataset
    heldout_meta = json.loads((heldout_dir / 'manifest.json').read_text())
    heldout_bytes = (heldout_dir / 'heldout.json').read_bytes()
    if hashlib.sha256(heldout_bytes).hexdigest() != heldout_meta['heldout_sha256']:
        raise ValueError('미사용 평가셋이 변경되었습니다.')
    problems = json.loads(heldout_bytes)
    if heldout_dir != dataset and set(heldout_meta['family_splits']) & {
            f for f, split in metadata['family_splits'].items() if split != 'test'}:
        raise ValueError('평가 문제 유형이 학습/검증 유형과 겹칩니다.')
    train_row = json.loads((dataset / 'train.jsonl').read_text().splitlines()[0])
    system = train_row['prompt'][0]['content']
    report = {'task': 'heldout_proof_repair', 'device': device, 'max_tokens': args.max_tokens,
              'temperature': 0, 'attempts_per_problem': 1, 'results': [], 'status': 'running',
              'heldout_sha256': heldout_meta['heldout_sha256'], 'heldout_data': str(heldout_dir),
              'views_in_prompt': not args.no_views, 'tools_in_views': not args.no_tools, 'model': manifest['config']['model'],
              'limitations': 'Small hand-authored elementary pilot; no general-math or novelty claim.'}
    modes = [] if args.skip_base else [('base', None)]
    if args.comparison_run:
        previous = Path(args.comparison_run)
        prior = json.loads((previous / 'training_manifest.json').read_text())
        if prior['status'] != 'completed' or prior['config']['model'] != manifest['config']['model']:
            raise ValueError('Comparison run must use the identical completed base snapshot')
        modes.append(('previous_adapter', str(previous / 'adapter')))
        report['comparison_run'] = str(previous.resolve())
    modes.append(('adapter', str(run / 'adapter')))
    report['training_manifest_sha256'] = hashlib.sha256((run / 'training_manifest.json').read_bytes()).hexdigest()
    output_path = Path(args.output)
    if output_path.exists():
        raise ValueError('새 결과 파일 경로를 지정하세요.')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    def save():
        temporary = output_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        temporary.replace(output_path)
    save()
    try:
        for mode, adapter_path in modes:
            model, tokenizer = load(manifest['config']['model'], adapter_path=adapter_path)
            for problem in problems:
                mx.random.seed(42)
                prompt = tokenizer.apply_chat_template(prompt_for(problem, system, views=not args.no_views, tools=not args.no_tools), tokenize=False, add_generation_prompt=True)
                started = time.monotonic()
                text = generate(model, tokenizer, prompt=prompt, max_tokens=args.max_tokens, sampler=make_sampler(temp=0), verbose=False)
                row = {'mode': mode, 'id': problem['id'], 'family': problem['family'], 'output': text,
                       'generation_seconds': round(time.monotonic() - started, 2), 'output_tokens': len(tokenizer.encode(text))}
                try:
                    proof = parse_proof(text)
                except (ValueError, KeyError, TypeError, IndexError) as exc:
                    row.update(status='invalid_output', error=str(exc))
                else:
                    result = verify(problem['statement'], proof)
                    row.update(status=result['status'], verification=result, proof=proof)
                report['results'].append(row); save()
                print(f"{mode} {problem['id']}: {row['status']}", flush=True)
            del model, tokenizer
            gc.collect(); mx.clear_cache()
        report['summary'] = {mode: {'verified': sum(r['status'] == 'verified' for r in report['results'] if r['mode'] == mode),
                                    'total': len(problems)} for mode, _ in modes}
        report['status'] = 'completed'
    except BaseException as exc:
        report.update(status='failed', error=str(exc))
        raise
    finally:
        save()
    print(json.dumps(report['summary']))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--run', required=True)
    p.add_argument('--data', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--max-tokens', type=int, default=512)
    p.add_argument('--comparison-run')
    p.add_argument('--heldout-data', help='evaluate on another dataset\'s heldout (forgetting check)')
    p.add_argument('--no-views', action='store_true', help='ablation: omit reformulations from prompts')
    p.add_argument('--no-tools', action='store_true', help='ablation: keep views but drop key_tools (lemma names)')
    p.add_argument('--skip-base', action='store_true', help='skip the base model (already measured)')
    main(p.parse_args())
