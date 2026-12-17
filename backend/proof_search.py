"""Deterministic failure classification and bounded strategy selection."""
import hashlib
import re

STRATEGIES = [
    'Use a retrieved theorem whose quantified hypotheses exactly fit; specialize it explicitly.',
    'Normalize the algebra or arithmetic and use the narrowest appropriate tactic.',
    'Use a structurally different proof: introduce hypotheses, split cases, or derive a small local fact.',
    'Work backward from the target and identify the missing intermediate claim; do not strengthen assumptions.',
]


def proof_key(proof):
    return hashlib.sha256(' '.join(proof.split()).encode()).hexdigest()


def classify(result):
    status = result.get('status', '')
    text = result.get('log', '').lower()
    if status in ('unavailable', 'interrupted'):
        return 'unavailable'
    if status == 'invalid_output':
        return 'protocol'
    if status == 'rejected':
        return 'unsupported_syntax'
    if status == 'timeout':
        return 'timeout'
    if any(s in text for s in ('unknown identifier', 'unknown constant', 'unknown namespace', 'unknown tactic')):
        return 'unknown_lemma'
    if any(s in text for s in ('type mismatch', 'application type mismatch', 'failed to synthesize', 'has type', 'expected type')):
        return 'type_mismatch'
    if any(s in text for s in ('unexpected token', 'unexpected end', 'expected token', 'invalid field')):
        return 'syntax'
    if any(s in text for s in ('unsolved goals', 'tactic failed', 'linarith failed', 'failed to find a contradiction',
                               'failed to prove positivity', 'nlinarith failed', 'omega could not prove')):
        return 'unsolved'
    return 'verified' if status == 'verified' else 'unknown'


def diagnostic_key(result):
    # The log is lowercased first, so the filename pattern must be lowercase too.
    text = re.sub(r'(?:/[^\s:]+\.lean|main\.lean):\d+:\d+', '<location>', result.get('log', '').lower())
    return ' '.join(text.split())[:2000]


def next_action(history, *, attempt_index=0, strategies=None):
    strategies = [str(s)[:1500] for s in (strategies or [])] + STRATEGIES
    previous = history[-1] if history else None
    failure = classify(previous) if previous else 'initial'
    repeated = bool(len(history) > 1 and diagnostic_key(history[-1]) and
                    diagnostic_key(history[-1]) == diagnostic_key(history[-2]))
    if failure == 'unavailable':
        action, instruction = 'stop', 'Stop; verifier infrastructure must recover before continuing.'
    elif repeated:
        action, instruction = 'change_strategy', 'The same failure repeated. Do not repeat the previous proof or merely rename variables.'
    elif failure == 'unknown_lemma':
        action, instruction = 'retrieve', 'Replace unsupported names using the retrieved declarations; inspect their exact types and namespaces.'
    elif failure in ('type_mismatch', 'syntax', 'unsupported_syntax'):
        action, instruction = 'local_repair', 'Repair the first failing expression or syntax. Preserve the fixed statement and valid parts of the proof.'
    elif failure == 'protocol':
        action, instruction = 'repair_format', 'Return one JSON object with a string proof starting with by. Do not include markdown or extra text.'
    elif failure in ('unsolved', 'unknown', 'timeout'):
        action, instruction = 'change_strategy', 'Use the remaining goal to change approach. Avoid the failed proof; try the alternative strategy below.'
    else:
        action, instruction = 'initial_strategy', 'Try the selected independent strategy using the available exact declarations.'
    strategy_index = attempt_index % len(strategies)
    return {'action': action, 'failure_kind': 'repeated' if repeated else failure,
            'strategy_index': strategy_index, 'strategy': strategies[strategy_index], 'instruction': instruction}
