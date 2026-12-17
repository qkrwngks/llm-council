"""Versioned source-backed premise search; search hits are hints, never certificates.

Build an index with:
  PYTHONPATH=backend python backend/theorem_retrieval.py index --mathlib /path/mathlib4 --output /path/index.json
The source extractor is deliberately not a Lean elaborator. It preserves the
source declaration and context for inspection; the proof runner checks actual use.
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

PINNED_TOOLCHAIN = 'leanprover/lean4:v4.19.0'
PINNED_MATHLIB = 'v4.19.0'
DEFAULT_INDEX = Path(__file__).with_name('lean') / 'theorem-index.json'


def _tokens(text):
    aliases = {'ℕ': 'nat', 'ℤ': 'int', 'ℝ': 'real', '∣': 'dvd', '≤': 'le', '≥': 'le',
               '<': 'lt', '>': 'lt', '+': 'add', '*': 'mul', '^': 'pow', '-': 'sub', '=': 'eq'}
    for symbol, word in aliases.items():
        text = text.replace(symbol, ' ' + word + ' ')
    return re.findall(r'[a-z][a-z0-9]*', text.lower().replace('_', ' ').replace('.', ' '))


def statement_key(statement):
    return hashlib.sha256(''.join(statement.split()).encode()).hexdigest()


def strip_comments(text):
    """Remove nested Lean comments while preserving line numbers."""
    output, i, depth, string = [], 0, 0, False
    while i < len(text):
        pair = text[i:i + 2]
        if depth:
            if pair == '/-': depth += 1; output.extend('  '); i += 2; continue
            if pair == '-/': depth -= 1; output.extend('  '); i += 2; continue
            output.append('\n' if text[i] == '\n' else ' '); i += 1; continue
        if not string and pair == '/-': depth = 1; output.extend('  '); i += 2; continue
        if not string and pair == '--':
            end = text.find('\n', i)
            end = len(text) if end == -1 else end
            output.extend(' ' * (end - i)); i = end; continue
        if text[i] == '"' and (i == 0 or text[i - 1] != '\\'):
            string = not string
        output.append(text[i]); i += 1
    return ''.join(output)


DECL = re.compile(r'^\s*(?:@\[[^\]]*\]\s*)*(?:(?:protected|noncomputable|private)\s+)*(theorem|lemma)\s+([A-Za-z_][A-Za-z0-9_\'.]*)\b(.*)$')


def extract_file(path, root, revision):
    raw = path.read_text(errors='replace')
    lines = strip_comments(raw).splitlines()
    scopes, variables, records = [], [], []
    file_hash = hashlib.sha256(raw.encode()).hexdigest()
    relative = path.relative_to(root).as_posix()
    for index, line in enumerate(lines):
        stripped = line.strip()
        namespace = re.match(r'^namespace\s+([A-Za-z_][A-Za-z0-9_\'.]*)\s*$', stripped)
        section = re.match(r'^(?:noncomputable\s+)?section(?:\s+\w+)?\s*$', stripped)
        if namespace:
            scopes.append(('namespace', namespace[1], len(variables))); continue
        if section:
            scopes.append(('section', '', len(variables))); continue
        if re.match(r'^end(?:\s+[A-Za-z_][A-Za-z0-9_\'.]*)?\s*$', stripped):
            if scopes:
                _, _, count = scopes.pop(); variables = variables[:count]
            continue
        if re.match(r'^variables?\s', stripped):
            variables.append(stripped[:2000]); continue
        match = DECL.match(line)
        if not match or re.search(r'\bprivate\b', line[:line.find(match[1])]):
            continue
        name = match[2]
        if name.startswith('_root_.'):
            name = name[7:]
        else:
            prefix = '.'.join(s[1] for s in scopes if s[0] == 'namespace')
            name = prefix + '.' + name if prefix else name
        header = [match[3].strip()]
        for continuation in lines[index + 1:index + 33]:
            if ':=' in '\n'.join(header) or re.search(r'\bwhere\b', '\n'.join(header)):
                break
            if DECL.match(continuation) or re.match(r'^\s*(?:namespace|end|section)\b', continuation):
                break
            header.append(continuation.strip())
        signature = '\n'.join(header).split(':=', 1)[0].strip()
        if not signature or len(signature) > 8000 or ':' not in signature:
            continue
        records.append({'name': name, 'declaration': f'{match[1]} {match[2]} {signature}',
                        'context': variables[-12:], 'kind': 'mathlib_source', 'source_file': relative,
                        'source_line': index + 1, 'source_sha256': file_hash,
                        'source_url': f'https://github.com/leanprover-community/mathlib4/blob/{revision}/{relative}#L{index + 1}',
                        'mathlib_version': PINNED_MATHLIB, 'revision': revision,
                        'evidence': 'source_extracted_not_elaborated'})
    return records


def build_index(root, output):
    root = Path(root).resolve()
    toolchain = (root / 'lean-toolchain').read_text().strip()
    if toolchain != PINNED_TOOLCHAIN:
        raise ValueError(f'Expected {PINNED_TOOLCHAIN}, found {toolchain}')
    def git(*args):
        result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None
    revision = git('rev-parse', 'HEAD') or PINNED_MATHLIB
    tag_revision = git('rev-list', '-n', '1', PINNED_MATHLIB)
    if tag_revision and revision != tag_revision:
        raise ValueError('mathlib HEAD must match pinned v4.19.0 tag.')
    if git('status', '--porcelain', '--', 'Mathlib', 'lean-toolchain'):
        raise ValueError('Source files have local changes; index the unmodified pinned source.')
    records = []
    for path in sorted((root / 'Mathlib').rglob('*.lean')):
        records.extend(extract_file(path, root, revision))
    if not records:
        raise ValueError('No theorem declarations found in Mathlib/.')
    payload = {'format_version': 1, 'toolchain': toolchain, 'mathlib_version': PINNED_MATHLIB,
               'revision': revision, 'source_root': str(root), 'records': records}
    target = Path(output); target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False))
    return {'records': len(records), 'revision': revision, 'output': str(target)}


# Small bootstrap references, explicitly labeled as hand-authored type hints.
# These are existing Lean core names, not model-generated search results. Every
# actual use still goes through Lean. A generated source index supersedes them.
_BOOTSTRAP = [
    ('Nat.add_comm', '∀ a b : ℕ, a + b = b + a'),
    ('Nat.add_assoc', '∀ a b c : ℕ, (a + b) + c = a + (b + c)'),
    ('Nat.zero_add', '∀ n : ℕ, 0 + n = n'),
    ('Nat.add_zero', '∀ n : ℕ, n + 0 = n'),
    ('Nat.mul_comm', '∀ a b : ℕ, a * b = b * a'),
    ('Nat.mul_assoc', '∀ a b c : ℕ, (a * b) * c = a * (b * c)'),
    ('Nat.mul_add', '∀ a b c : ℕ, a * (b + c) = a * b + a * c'),
    ('Nat.add_mul', '∀ a b c : ℕ, (a + b) * c = a * c + b * c'),
    ('Nat.mul_one', '∀ n : ℕ, n * 1 = n'),
    ('Nat.one_mul', '∀ n : ℕ, 1 * n = n'),
    ('Nat.mul_zero', '∀ n : ℕ, n * 0 = 0'),
    ('Nat.zero_mul', '∀ n : ℕ, 0 * n = 0'),
]
_CACHE = {}


def _prepare(records):
    """Tokenize every record once at load; per-query scoring reuses these."""
    prepared = []
    for record in records:
        name = Counter(_tokens(record.get('name', '')))
        body = Counter(_tokens(record.get('declaration', '') + ' ' + record.get('statement', '')))
        prepared.append((name, body, max(1., math.log2(2 + sum(body.values())) / 3)))
    return prepared


def _library_records():
    path = Path(os.getenv('COUNCIL_THEOREM_INDEX', str(DEFAULT_INDEX)))
    if path.is_file():
        cache_key = (str(path.resolve()), path.stat().st_mtime_ns)
        if cache_key not in _CACHE:
            document = json.loads(path.read_text())
            if document.get('format_version') != 1 or document.get('toolchain') != PINNED_TOOLCHAIN or document.get('mathlib_version') != PINNED_MATHLIB:
                raise ValueError('Theorem index does not match the verifier toolchain.')
            _CACHE.clear(); _CACHE[cache_key] = (document['records'], _prepare(document['records']))
        return *_CACHE[cache_key], 'source_index'
    records = [{'name': name, 'declaration': statement, 'context': [], 'kind': 'lean_core_hint',
                'source_url': f'https://github.com/leanprover/lean4/tree/v4.19.0/src/Init/Data/Nat',
                'toolchain': PINNED_TOOLCHAIN, 'evidence': 'curated_type_hint_requires_lean_check'}
               for name, statement in _BOOTSTRAP]
    return records, _prepare(records), 'bootstrap_hints'


def _score_prepared(prepared, query_terms):
    # Common bound variable names provide little retrieval signal.
    name, body, length_norm = prepared
    return sum((2 * min(name[t], 1) + min(body[t], 2)) * (0.1 if len(t) == 1 else 1)
               for t in query_terms) / length_norm


def _score(record, query_terms):
    return _score_prepared(_prepare([record])[0], query_terms)


def search(statement, diagnostic='', *, project_id=None, limit=6, include_projects=True):
    """Return bounded, inspectable hints. Does not execute any retrieved proof."""
    records, prepared, mode = _library_records()
    # Diagnostic names (unknown identifier Nat.xyz) help find near-miss names.
    terms = set(_tokens(statement + ' ' + diagnostic[-3000:]))
    ranked = sorted(((round(_score_prepared(s, terms), 4), r) for r, s in zip(records, prepared)),
                    key=lambda pair: (-pair[0], pair[1]['name']))
    hits = [{**record, 'score': score} for score, record in ranked[:limit] if score > 0]
    proof_hits = []
    if include_projects:
        import storage
        for summary in storage.list_projects():
            if summary['id'] == project_id: continue
            project = storage.get_project(summary['id'])
            if not project or project.get('status') == 'running': continue
            for node in project.get('nodes', []):
                if node.get('status') != 'verified' or not node.get('confirmed') or not node.get('proof'): continue
                exact = statement_key(node['statement']) == statement_key(statement)
                record = {'name': node['id'], 'statement': node['statement'], 'proof': node['proof'],
                          'kind': 'project_proof', 'project_id': project['id'], 'node_id': node['id'],
                          'project_version': project['version'], 'exact_statement': exact,
                          'evidence': 'previously_verified_requires_reverification',
                          'depends_on': node.get('depends_on', [])}
                score = _score(record, terms) + (100 if exact else 0)
                if score > 0: proof_hits.append({**record, 'score': score})
    proof_hits.sort(key=lambda r: (-r['score'], r['project_id'], r['node_id']))
    return {'mode': mode, 'toolchain': PINNED_TOOLCHAIN, 'query': statement,
            'theorems': hits, 'past_proofs': proof_hits[:3],
            'notice': 'Search results are hints. They do not establish the current proposition.'}


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    commands = p.add_subparsers(dest='command', required=True)
    index = commands.add_parser('index'); index.add_argument('--mathlib', required=True); index.add_argument('--output', default=str(DEFAULT_INDEX))
    query = commands.add_parser('search'); query.add_argument('statement'); query.add_argument('--limit', type=int, default=6)
    args = p.parse_args()
    if args.command == 'index': print(json.dumps(build_index(args.mathlib, args.output), ensure_ascii=False))
    else: print(json.dumps(search(args.statement, limit=args.limit, include_projects=False), ensure_ascii=False, indent=2))
