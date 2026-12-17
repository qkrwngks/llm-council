"""Run Council's real repair loop with a local MLX model over a fixed problem file.

One code path serves both trace collection (train/validation problems) and the
round-4 evaluation (test problems): proof_orchestrator.repair_loop, unchanged.
Settings are fixed before the run and written to the manifest; results are
appended per problem so an interrupted run resumes without redoing work.

Traces live in a private SQLite DB inside the output directory (never the
user's research DB). Each attempt keeps its exact prompt, the system prompt
hash, the Lean result and the model/adapter identity.
"""
import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from repair_trace_audit import file_digest as sha256_file  # same hash the trace auditor checks

ROOT = Path(__file__).resolve().parents[2]


def read_jsonl(path):
    """Rows of a JSONL file ([] if absent); a blank or torn final line from an interrupted append is skipped."""
    rows = []
    if not Path(path).exists():
        return rows
    for line in Path(path).read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def start_server(run, port, prover_model=None):
    """Serve a completed run's exact base snapshot with its selected adapter, or a
    downloaded prover snapshot as-is (prover_model, no adapter)."""
    if prover_model:
        base, adapter, identity = prover_model, None, {
            'base_model': prover_model, 'adapter': None, 'adapter_sha256': None,
            'prover_weights_sha256': sha256_file(Path(prover_model) / 'model.safetensors')}
    else:
        manifest = json.loads((Path(run) / 'training_manifest.json').read_text())
        if manifest.get('status') != 'completed':
            raise SystemExit('완료된 학습 실행을 지정하세요.')
        base = manifest['config']['model']
        adapter = Path(run) / 'adapter' / 'adapters.safetensors'
        identity = {'base_model': base, 'adapter': str(adapter), 'adapter_sha256': sha256_file(adapter),
                    'training_manifest_sha256': sha256_file(Path(run) / 'training_manifest.json')}
    command = [str(ROOT / '.venv-mlx/bin/python'), '-m', 'mlx_lm', 'server', '--model', base,
               '--host', '127.0.0.1', '--port', str(port), '--max-tokens', '1024']
    if adapter:
        command += ['--adapter-path', str(adapter.parent)]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(240):
        try:
            urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2)
            return process, identity
        except OSError:
            if process.poll() is not None:
                raise SystemExit('MLX server exited during start-up.')
            time.sleep(1)
    process.kill()
    raise SystemExit('MLX server did not become ready.')


class WriterUnavailable(RuntimeError):
    pass


class PacedWriter:
    """An API seat shared by all concurrent problems. A rate-limited call waits the
    provider's own retry-after (one shared pause for every caller) and is retried, so
    a problem keeps its attempts and Lean results. Quota that will not return soon
    stops the run instead."""
    MAX_WAIT = 120

    def __init__(self, client, stop):
        self.client, self.stop, self.not_before = client, stop, 0.0
        self.is_mock, self.model_id, self.name = client.is_mock, client.model_id, client.name

    async def complete(self, system, user):
        import models
        for attempt in range(4):
            if self.stop.is_set():
                raise WriterUnavailable('run stopping: writer quota exhausted')
            await asyncio.sleep(max(0.0, self.not_before - time.monotonic()))
            try:
                return await self.client.complete(system, user)
            except models.ProviderUnavailable as exc:
                wait = exc.retry_after or 15 * 2 ** attempt
                if exc.exhausted or wait > self.MAX_WAIT:
                    self.stop.set()
                    raise WriterUnavailable(f'quota exhausted: {exc}') from exc
                self.not_before = max(self.not_before, time.monotonic() + wait)
                last = exc
        raise WriterUnavailable(f'provider kept failing: {last}') from last


async def solve(problem, make_writer, settings, lock):
    writer = make_writer()
    import models
    import pricing
    import proof_orchestrator as research
    import storage
    node = research.new_node('goal', problem['id'][:200], problem['statement'])
    node['confirmed'] = True
    async with lock:
        p = storage.save_project(dict(
            # A fresh id per attempt run: a resumed problem never collides with a crashed one.
            id='p-' + hashlib.sha256(problem['id'].encode()).hexdigest()[:16] + '-' + os.urandom(4).hex(),
            title=problem['id'][:200],
            problem='Prove the following fixed Lean proposition.', assumptions='', nodes=[node], plan=None,
            sources=[], reviews=[], runs=[{'calls': [], 'started_at': time.time()}], events=[], status='running'),
            new=True)
    node, run = p['nodes'][0], p['runs'][0]
    started, outcome = time.monotonic(), 'completed'
    try:
        async with asyncio.timeout(settings['seconds_per_problem']):
            await research.repair_loop(
                p, run, node, writer, review='', diagnostics=[], attempted_keys=set(),
                budget=settings['max_attempts'], use_hints=settings['use_hints'],
                exclude_names=frozenset({problem['name']}), past_proofs=settings['past_proofs'],
                retry_sampling={'temperature': settings['retry_temperature'],
                                'seed': int(hashlib.sha256(problem['id'].encode()).hexdigest()[:8], 16)}
                if settings['retry_temperature'] else None)
    except WriterUnavailable:
        raise  # says nothing about the mathematics: not recorded, a resumed run redoes it
    except models.ProviderUnavailable as exc:  # an unpaced writer (local server) failed
        raise WriterUnavailable(str(exc)) from exc
    except TimeoutError:
        outcome = 'time_limit'
    attempts = [{k: a.get(k) for k in ('status', 'proof', 'log', 'axioms', 'source_sha256', 'search')}
                for a in node['attempts']]
    steps = run.get('search_steps', [])
    verified = next((i for i, a in enumerate(attempts) if a['status'] == 'verified'), None)
    verified_step = next((i + 1 for i, s in enumerate(steps) if s.get('outcome') == 'verified'), None)
    return {
        'id': problem['id'], 'name': problem['name'], 'area': problem['area'], 'statement': problem['statement'],
        'outcome': outcome, 'seconds': round(time.monotonic() - started, 2),
        'generations': len(steps), 'verifications': len(attempts),
        'invalid_outputs': sum(s.get('outcome') == 'invalid_output' for s in steps),
        'duplicates': sum(s.get('outcome') == 'duplicate_candidate' for s in steps),
        'verified': verified is not None, 'verified_at_generation': verified_step,
        'pass_at_1': bool(steps) and steps[0].get('outcome') == 'verified',
        'cites_source_theorem': verified is not None and problem['name'] in attempts[verified]['proof'],
        'infrastructure_failure': any(a['status'] in ('unavailable', 'timeout') for a in attempts),
        'attempts': attempts, 'steps': [{k: s.get(k) for k in ('action', 'failure_kind', 'outcome')} for s in steps],
        'calls': [{k: c.get(k) for k in ('status', 'output', 'error', 'started_at', 'finished_at', 'usage')}
                  for c in run['calls']],
        # List-price estimate of this problem's model calls; None when a model has no price
        # entry or its calls reported no usage (e.g. the local prover), never a fake $0.
        'estimated_cost_usd': pricing.cost_of(usage) if (usage := [u for c in run['calls'] for u in c.get('usage') or []]) else None,
        'generator_log': getattr(writer, 'log', None),
    }


async def main(args):
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    problems_path = Path(args.problems)
    problems = json.loads(problems_path.read_text())[:args.limit or None]
    if args.seat:
        from dotenv import load_dotenv
        load_dotenv(ROOT / 'backend' / '.env')  # API keys; values already in the environment win
    os.environ.update(MATH_MODEL_BASE_URL=f'http://127.0.0.1:{args.port}/v1', MATH_MODEL_NAME='default_model',
                      MATH_MODEL_MAX_TOKENS=str(args.max_tokens), COUNCIL_CALL_TIMEOUT=str(args.call_timeout))
    import lean_runner
    import models
    import proof_orchestrator as research
    import storage
    import theorem_retrieval
    storage.DB_PATH = str(output / 'traces.db')
    storage.init_db(); storage.init_research()
    settings = {'max_attempts': args.max_attempts, 'use_hints': not args.no_hints,
                'seconds_per_problem': args.seconds_per_problem, 'max_tokens': args.max_tokens,
                # Sampling options are not applied to API seats.
                'first_attempt_temperature': 0, 'retry_temperature': None if args.seat else args.retry_temperature,
                'concurrency': args.concurrency, 'past_proofs': False,
                'exclude_source_theorem_from_retrieval': True}
    ready = await lean_runner.availability()
    if not ready['available']:
        raise SystemExit('Lean verifier required: ' + ready['reason'])
    stop = asyncio.Event()
    if args.seat:
        # groq pins the gpt seat to free Groq: it can never fall through to billed OpenAI.
        client = (models.ModelClient('gpt', gpt_backend='groq') if args.seat == 'groq'
                  else models.ModelClient(args.seat))
        if client.is_mock:
            raise SystemExit(f'{args.seat}: API key is not configured.')
        writer = PacedWriter(client, stop)
        def make_writer():
            return writer
        server = None
        identity = {'seat': args.seat, 'api_model': client.api_model(), 'adapter_sha256': None,
                    # Reasoning depth changes the writer as much as the model name does.
                    'api_options': {k: os.getenv(k) for k in ('CLAUDE_EFFORT', 'OPENAI_REASONING_EFFORT',
                                                              'GEMINI_THINKING_LEVEL') if os.getenv(k)} or None}
    else:
        server, identity = start_server(args.run, args.port, args.prover_model)
    try:
        index = theorem_retrieval.DEFAULT_INDEX
        manifest = {'format_version': 1, 'problems': str(problems_path), 'problems_sha256': sha256_file(problems_path),
                    'run': str(args.run) if args.run else None, **identity, 'settings': settings,
                    'writer': ('council_seat:' + args.seat if args.seat else
                               'prover_writer' if args.prover_model else 'council_math_client'),
                    'proof_system_sha256': research.PROOF_SYSTEM_SHA256, 'proof_system': research.PROOF_SYSTEM,
                    'index': str(index), 'index_sha256': sha256_file(index) if Path(index).is_file() else None,
                    'lean_image': lean_runner.IMAGE}
        manifest_path = output / 'manifest.json'
        if manifest_path.exists():
            previous = json.loads(manifest_path.read_text())
            fixed = ('problems_sha256', 'adapter_sha256', 'prover_weights_sha256', 'api_model', 'api_options', 'settings',
                     'proof_system_sha256', 'index_sha256')
            if any(previous.get(k) != manifest.get(k) for k in fixed):
                raise SystemExit('Existing output used different settings; choose a new output directory.')
        else:
            manifest['started_at'] = time.time()
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        results_path = output / 'results.jsonl'
        skip = {r['id'] for r in read_jsonl(results_path)}
        # Problems another writer already completed (e.g. before its quota ran out) are left to it.
        # Only runs under the same proof system prompt and index count as the same experiment.
        for d in args.skip_done_in:
            other = Path(d) / 'manifest.json'
            if other.exists():
                theirs = json.loads(other.read_text())
                if any(theirs.get(k) != manifest[k] for k in ('proof_system_sha256', 'index_sha256', 'lean_image')):
                    raise SystemExit(f'{d}: different proof system/index/Lean image; cannot share problems.')
            skip |= {r['id'] for r in read_jsonl(Path(d) / 'results.jsonl')}
        todo = [p for p in problems if p['id'] not in skip][:args.max_new or None]
        if args.prover_model:
            from prover_writer import ProverWriter
            label = Path(args.prover_model).parts[-3] if 'snapshots' in args.prover_model else args.prover_model
            def make_writer():
                return ProverWriter(os.environ['MATH_MODEL_BASE_URL'], label, max_tokens=args.max_tokens)
        elif not args.seat:
            if models.ModelClient('math').is_mock:
                raise SystemExit('Local math model is not configured.')
            def make_writer():
                return models.ModelClient('math')
        semaphore, lock = asyncio.Semaphore(args.concurrency), asyncio.Lock()
        spent = 0.0  # this invocation's paid calls, against --max-usd

        async def one(problem):
            nonlocal spent
            async with semaphore:
                if stop.is_set():
                    return None
                try:
                    result = await solve(problem, make_writer, settings, lock)
                except WriterUnavailable as exc:
                    print(f"{problem['id']}: writer unavailable, not recorded ({str(exc)[:160]})", flush=True)
                    return None
            async with lock:
                with results_path.open('a') as stream:
                    stream.write(json.dumps(result, ensure_ascii=False) + '\n')
                if args.max_usd is not None and args.seat:
                    # An API problem without a price counts as unbounded, so the cap stops the run.
                    cost = result['estimated_cost_usd']
                    spent += float('inf') if cost is None else cost
                    if spent >= args.max_usd:
                        stop.set()
                        print(f'COST CAP: ${spent:.2f} >= ${args.max_usd}; stopping after in-flight problems.', flush=True)
            print(f"{problem['id']}: {'verified' if result['verified'] else result['outcome']} "
                  f"({result['generations']} gen, {result['seconds']}s)", flush=True)
            return result

        results = [r for r in await asyncio.gather(*(one(p) for p in todo)) if r]
        if stop.is_set():
            print('STOPPED: writer quota exhausted or cost cap reached. Rerun the same command later to resume.')
        if len(results) < len(todo):
            print(f'{len(todo) - len(results)} problems not recorded (writer unavailable); rerun to resume.')
        if any(r['infrastructure_failure'] for r in results):
            print('WARNING: some attempts hit verifier unavailability/timeouts; they are not counted as wrong or right.')
    finally:
        if server:
            server.terminate()
            server.wait(timeout=30)
    rows = read_jsonl(results_path)
    costs = [r.get('estimated_cost_usd') for r in rows]
    print(json.dumps({'problems': len(rows), 'verified': sum(r['verified'] for r in rows),
                      'pass_at_1': sum(r['pass_at_1'] for r in rows),
                      'estimated_cost_usd': round(sum(c for c in costs if c), 4) if any(costs) else None}))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    writer = p.add_mutually_exclusive_group(required=True)
    writer.add_argument('--run', help='completed training run whose adapter writes proofs')
    writer.add_argument('--prover-model', help='local prover snapshot directory used instead of --run')
    writer.add_argument('--seat', choices=('claude', 'gpt', 'gemini', 'groq'),
                   help='Council API seat writes proofs (model from CLAUDE_MODEL/OPENAI_MODEL/GEMINI_MODEL/GROQ_MODEL); '
                        'groq forces the free Groq backend and never uses OPENAI_API_KEY')
    p.add_argument('--problems', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--max-attempts', type=int, default=3)
    p.add_argument('--no-hints', action='store_true')
    p.add_argument('--retry-temperature', type=float, default=0.8, help='0 keeps retries greedy')
    p.add_argument('--seconds-per-problem', type=int, default=600)
    p.add_argument('--max-tokens', type=int, default=512)
    p.add_argument('--call-timeout', type=int, default=300)
    p.add_argument('--concurrency', type=int, default=2)
    p.add_argument('--port', type=int, default=8090)
    p.add_argument('--limit', type=int, default=0, help='use only the first N problems of the file')
    p.add_argument('--max-new', type=int, default=0, help='record at most N new problems in this invocation')
    p.add_argument('--max-usd', type=float, help='API seats: stop once this run\'s estimated spend reaches it')
    p.add_argument('--skip-done-in', nargs='*', default=[], help='skip problems already recorded in these output dirs')
    asyncio.run(main(p.parse_args()))
