"""A repair_loop writer backed by a local Lean prover model (DeepSeek-Prover-V2 style).

Prover models ignore Council's JSON protocol and write `lean4` code blocks with
tactic combinators (`<;>`) that the verifier's fragment policy rejects. This
adapter keeps the policy untouched and instead:

1. renders the Council payload (fixed statement, previous attempts with their
   Lean logs, retrieval hints, name checks) into the prover's native prompt;
2. mechanically rewrites the answer into one-tactic-per-line form: comments are
   removed and every `A <;> B` becomes `A` then `B` on separate lines. The rewrite may change meaning; that is acceptable because
   the result is only a candidate and Lean alone decides whether it proves the goal.

The native prompt and raw output are recorded next to the Council prompt so the
trace shows exactly what the generator saw and wrote.
"""
import json
import re

from openai import AsyncOpenAI

import models

TEMPLATE = (
    "Complete the following Lean 4 code. Write one tactic per line. Do not use `<;>`, `;`, `all_goals`, "
    "`try`, comments, `sorry` or `native_decide`.\n{context}\n```lean4\nimport Mathlib\n\n"
    "theorem council_goal : {statement} := by\n```")
CODE = re.compile(r"```lean4?\s*\n(.*?)```", re.S)


def native_prompt(payload):
    parts = []
    for hint in (payload.get('retrieval_hints') or {}).get('theorems', [])[:6]:
        parts.append(f"Mathlib declaration (source index, unverified for this goal): {' '.join(hint['declaration'].split())[:400]}")
    for check in (payload.get('name_checks') or {}).get('names', []):
        if check.get('lean_check') == 'unknown':
            parts.append(f"`{check['name']}` does not exist in this Mathlib; do not use it.")
        elif check.get('lean_check') == 'exists':
            parts.append(f"`{check['name']}` exists with type: {check.get('lean_type', '')[:300]}")
    for attempt in payload.get('previous_attempts', []):
        if attempt.get('proof'):
            parts.append(f"A previous attempt ({attempt['status']}):\n```lean4\n{attempt['proof']}\n```\n"
                         f"Lean reported:\n{attempt.get('log', '')[-1500:]}")
    if payload.get('previous_attempts'):
        parts.append("Write a different, corrected proof.")
    context = ('\n' + '\n\n'.join(parts) + '\n') if parts else ''
    return TEMPLATE.format(context=context, statement=payload['fixed_statement'])


def to_council_proof(text):
    """Extract the tactic block after `:= by` and rewrite it into one tactic per line."""
    blocks = CODE.findall(text)
    code = blocks[-1] if blocks else text
    match = re.search(r":=\s*by\b(.*)", code, re.S)
    if not match:
        raise ValueError('no tactic block in prover output')
    lines = []
    for raw in match.group(1).splitlines():
        line = re.sub(r"--.*$", "", raw).rstrip()
        if not line.strip():
            continue
        indent = line[:len(line) - len(line.lstrip())]
        lines += [indent + piece for piece in (p.strip() for p in line.strip().split('<;>')) if piece]
    if not lines:
        raise ValueError('empty tactic block')
    base = min(len(l) - len(l.lstrip()) for l in lines)
    return 'by\n' + '\n'.join('  ' + l[base:] for l in lines)


class ProverWriter:
    """Duck-types models.ModelClient for proof_orchestrator.model_call."""
    is_mock = False
    model_id = 'math'
    name = 'Local prover'

    def __init__(self, base_url, model_label, max_tokens=768):
        self.base_url, self.model_label, self.max_tokens = base_url, model_label, max_tokens
        self.log = []  # (native_prompt, raw_output) per call, in call order

    async def complete(self, system, user):
        prompt = native_prompt(json.loads(user))
        options = models.sampling_options()
        async with AsyncOpenAI(base_url=self.base_url, api_key='local-no-key', max_retries=0,
                               timeout=models.call_timeout()) as client:
            response = await client.chat.completions.create(
                model='default_model', messages=[{'role': 'user', 'content': prompt}],
                max_tokens=self.max_tokens, **options)
        raw = response.choices[0].message.content or ''
        self.log.append({'native_prompt': prompt, 'raw_output': raw, 'sampling': options})
        try:
            proof = to_council_proof(raw)
        except ValueError:
            return raw  # repair_loop records this as invalid_output
        return json.dumps({'proof': proof, 'explanation': '', 'generator': self.model_label}, ensure_ascii=False)
