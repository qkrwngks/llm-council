"""Read-only audit of run_repair_loop output, including its private trace DB.

Audits consistency of recorded calls, not unrecorded activity or log authenticity.
Does not import the orchestrator, execute Lean, use a GPU, or modify the trace DB.
"""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

import lean_runner
from llm_json import decode_json


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def file_digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def proof_key(proof):
    return ' '.join(proof.split())


def audit_case(problem, row, settings, system_hash, full_steps=None):
    errors, warnings = [], []
    def check(ok, text):
        if not ok: errors.append(text)
    steps, calls, attempts = row['steps'], row['calls'], row['attempts']
    check(row['statement'] == problem['statement'], 'fixed_statement_changed')
    check(row['generations'] == len(steps) == len(calls), 'generation_count_mismatch')
    check(row['verifications'] == len(attempts), 'verification_count_mismatch')
    limit = settings['max_attempts']
    check(isinstance(limit, int) and not isinstance(limit, bool) and limit > 0, 'invalid_budget')
    if isinstance(limit, int): check(len(calls) <= limit, 'generation_budget_exceeded')
    if not calls: warnings.append('no_generation_recorded')
    elapsed = row.get('seconds')
    check(isinstance(elapsed, (float, int)) and not isinstance(elapsed,bool) and math.isfinite(elapsed) and elapsed >= 0, 'invalid_elapsed_time')
    if isinstance(elapsed,(int,float)) and elapsed > settings['seconds_per_problem'] + 5:
        warnings.append('wall_time_exceeds_budget_plus_cleanup_grace')
    if row.get('outcome') != 'completed': warnings.append('problem_run_not_completed')
    if full_steps is not None:
        check(len(full_steps) == len(steps), 'stored_search_step_count_mismatch')
    seen, prior, verified_generations, index = set(), [], [], 0
    real_failure_before_success = False
    for generation, (step, call) in enumerate(zip(steps, calls), 1):
        outcome = step.get('outcome')
        check(not verified_generations, 'generation_after_verified_success')
        if call.get('status') != 'completed':
            warnings.append('generation_call_not_completed')
            continue
        try:
            parsed = decode_json(call.get('output', ''))
            proof = parsed.get('proof') if isinstance(parsed,dict) else None
            valid = isinstance(proof,str) and len(proof) <= 16000
        except (ValueError, TypeError):
            proof, valid = None, False
        context = full_steps[generation-1] if full_steps is not None and generation <= len(full_steps) else None
        attempt = None
        if outcome not in ('invalid_output','duplicate_candidate'):
            if index < len(attempts):
                attempt = attempts[index]; index += 1
                context = context or attempt.get('search')
            else:
                errors.append('missing_verification_attempt')
        if context is None:
            warnings.append('missing_generation_prompt')
        else:
            check(context.get('system_sha256') == system_hash, 'system_prompt_hash_mismatch')
            try:
                payload = json.loads(context['prompt'])
                check(payload.get('fixed_statement') == problem['statement'], 'generation_goal_changed')
                # This collector creates independent goals without dependencies.
                check(not payload.get('verified_dependencies'), 'unexpected_dependencies')
                for previous in payload.get('previous_attempts', []):
                    p = previous.get('proof')
                    if p:
                        check(any(proof_key(p) == proof_key(old.get('proof','')) for old in prior), 'future_or_invented_history')
                if not settings.get('use_hints',True):
                    check(not payload.get('retrieval_hints'), 'retrieval_present_in_no_hints_run')
            except (ValueError, TypeError, KeyError):
                errors.append('malformed_generation_prompt')
        if outcome == 'invalid_output':
            check(not valid, 'valid_proof_labeled_invalid')
            continue
        check(valid, 'non_proof_sent_to_verifier')
        if not valid: continue
        key = proof_key(proof)
        if outcome == 'duplicate_candidate':
            check(key in seen, 'unseen_candidate_labeled_duplicate')
            continue
        check(key not in seen, 'duplicate_candidate_reverified')
        seen.add(key)
        if attempt is None: continue
        check(attempt.get('proof') == proof, 'generated_and_verified_proof_differ')
        status = attempt.get('status')
        check(status == outcome or (row.get('outcome') != 'completed' and status == 'interrupted' and outcome is None), 'step_and_verifier_status_differ')
        check(status in ('verified','failed','rejected','timeout','unavailable','interrupted'), 'unknown_verifier_status')
        if status in ('timeout','unavailable','interrupted'):
            warnings.append('verifier_infrastructure_or_timeout')
        if status in ('failed','verified'):
            try:
                source = lean_runner.source_for(problem['statement'],proof,[])
                check(digest(source) == attempt.get('source_sha256'), 'verification_goal_or_source_hash_mismatch')
            except ValueError:
                errors.append('verification_source_violates_policy')
        if status == 'verified':
            evidence = lean_runner.parse_result(0,attempt.get('log',''))
            check(evidence['status'] == 'verified', 'missing_or_disallowed_axiom_evidence')
            check(sorted(attempt.get('axioms') or []) == sorted(evidence['axioms']), 'axiom_record_mismatch')
            real_failure_before_success = any(p.get('status') == 'failed' for p in prior)
            verified_generations.append(generation)
            name = problem.get('name','')
            if name and re.search(r"(?<![\w.'])"+re.escape(name)+r"(?![\w.'])",proof):
                warnings.append('proof_cites_source_theorem')
        prior.append(attempt)
    check(index == len(attempts), 'unmapped_verifications')
    success = bool(verified_generations)
    first = verified_generations[0] if success else None
    check(row.get('verified') == success, 'declared_success_mismatch')
    check(row.get('verified_at_generation') == first, 'declared_success_generation_mismatch')
    check(row.get('pass_at_1') == (first == 1), 'declared_pass_at_1_mismatch')
    check(row.get('invalid_outputs') == sum(s.get('outcome')=='invalid_output' for s in steps), 'invalid_output_count_mismatch')
    check(row.get('duplicates') == sum(s.get('outcome')=='duplicate_candidate' for s in steps), 'duplicate_count_mismatch')
    check(row.get('infrastructure_failure') == any(a.get('status') in ('unavailable','timeout') for a in attempts), 'infrastructure_flag_mismatch')
    return {'id':row['id'],'errors':errors,'warnings':sorted(set(warnings)),
            'verified':success,'pass_at_1':first==1,'verified_at_generation':first,
            'real_failure_then_success':success and real_failure_before_success,
            'generations':len(calls),'verifications':len(attempts),
            'duplicate_generations':sum(s.get('outcome')=='duplicate_candidate' for s in steps),
            'invalid_outputs':sum(s.get('outcome')=='invalid_output' for s in steps)}


def db_steps(db_path, problem, row):
    """Read one consistent SQLite transaction; never initializes or writes tables."""
    prefix = 'p-' + digest(problem['id'])[:16] + '-'
    with sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True,timeout=2) as db:
        db.execute('PRAGMA query_only=ON')
        documents = db.execute('SELECT document FROM research_projects WHERE id LIKE ?', (prefix+'%',)).fetchall()
    matches=[]
    signature=lambda items:[(a.get('status'),a.get('proof'),a.get('source_sha256')) for a in items]
    for (raw,) in documents:
        project=json.loads(raw)
        nodes=project.get('nodes',[])
        if len(nodes)!=1 or nodes[0].get('statement')!=problem['statement']: continue
        if signature(nodes[0].get('attempts',[]))!=signature(row['attempts']): continue
        for run in project.get('runs',[]):
            if run.get('calls') is not None and len(run['calls'])==len(row['calls']):
                if [c.get('output') for c in run['calls']] == [c.get('output') for c in row['calls']]:
                    matches.append(run.get('search_steps',[]))
    return matches[0] if len(matches)==1 else None


def artifact_path(value, directory):
    """Resolve legacy collector-relative paths without guessing between files."""
    value=Path(value)
    if value.is_absolute(): return value
    roots=(Path.cwd(),Path(__file__).resolve().parents[1],
           Path(__file__).resolve().parent/'training',Path(directory))
    matches={str((root/value).resolve()) for root in roots if (root/value).is_file()}
    if len(matches)!=1:
        raise ValueError('Missing or ambiguous recorded artifact path: '+str(value))
    return Path(matches.pop())


def audit_directory(directory):
    root=Path(directory)
    manifest=json.loads((root/'manifest.json').read_text())
    problems_file=artifact_path(manifest['problems'],root)
    problems=json.loads(problems_file.read_text())
    by_id={p['id']:p for p in problems}
    errors,warnings=[],[]
    if len(by_id)!=len(problems):errors.append('duplicate_problem_ids')
    if file_digest(problems_file)!=manifest['problems_sha256']:errors.append('problem_file_hash_mismatch')
    if digest(manifest['proof_system'])!=manifest['proof_system_sha256']:errors.append('proof_system_hash_mismatch')
    if file_digest(artifact_path(manifest['adapter'],root))!=manifest['adapter_sha256']:errors.append('adapter_file_hash_mismatch')
    if manifest.get('index_sha256') and file_digest(artifact_path(manifest['index'],root))!=manifest['index_sha256']:errors.append('index_hash_mismatch')
    raw=(root/'results.jsonl').read_text()
    rows=[json.loads(line) for line in raw.splitlines() if line.strip()]
    selected=manifest.get('selected_problem_ids',list(by_id))
    if not isinstance(selected,list) or not all(isinstance(x,str) for x in selected):
        raise ValueError('selected_problem_ids must be a list of IDs')
    if not selected or len(set(selected))!=len(selected) or set(selected)-set(by_id):
        errors.append('invalid_selected_problem_ids')
    counts=Counter(r['id'] for r in rows)
    if any(n!=1 for n in counts.values()):errors.append('duplicate_result_ids')
    if set(counts)-set(selected):errors.append('unknown_or_unselected_result_ids')
    missing=sorted(set(selected)-set(counts))
    if missing:warnings.append('incomplete_problem_coverage_or_unrecorded_limit')
    results=[]
    for row in rows:
        if row['id'] not in by_id:continue
        problem=by_id[row['id']]
        steps=None
        if (root/'traces.db').exists():
            try: steps=db_steps(root/'traces.db',problem,row)
            except (sqlite3.Error,ValueError,KeyError):warnings.append('trace_db_unavailable_or_malformed')
        if steps is None:warnings.append('no_unique_full_trace_match')
        results.append(audit_case(problem,row,manifest['settings'],manifest['proof_system_sha256'],steps))
    case_errors=sum(bool(r['errors']) for r in results)
    case_warnings=sum(bool(r['warnings']) for r in results)
    return {'status':'failed' if errors or case_errors else 'passed',
            'ready_for_comparison':not(errors or warnings or case_errors or case_warnings),
            'errors':errors,'warnings':warnings,'missing_problem_ids':missing,'cases':results,
            'recorded_metrics':{'problems':len(results),'verified':sum(r['verified'] for r in results),
                               'pass_at_1':sum(r['pass_at_1'] for r in results),
                               'real_failure_then_success':sum(r['real_failure_then_success'] for r in results),
                               'generations':sum(r['generations'] for r in results),
                               'verifications':sum(r['verifications'] for r in results),
                               'duplicate_generations':sum(r['duplicate_generations'] for r in results),
                               'invalid_outputs':sum(r['invalid_outputs'] for r in results)},
            'scope':'Recorded trajectory consistency only; no new model inference or Lean execution',
            'manifest_sha256':file_digest(root/'manifest.json'),'results_sha256':digest(raw)}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    try: report=audit_directory(args.directory)
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        report={'status':'failed','ready_for_comparison':False,'errors':['Malformed or unavailable artifacts: '+str(exc)]}
    target=Path(args.output);target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('x') as stream:json.dump(report,stream,ensure_ascii=False,indent=2)
    print(json.dumps({k:v for k,v in report.items() if k not in ('cases','missing_problem_ids')},ensure_ascii=False,indent=2))
    raise SystemExit(1 if report['status']=='failed' else 0)
