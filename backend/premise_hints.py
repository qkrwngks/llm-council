"""Source-backed name resolution for proof prompts, never a Lean certificate."""
import re

import theorem_retrieval
from lean_runner import TACTICS

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
MAX_HINT_CHARS = 6000
_NAME_CACHE = None


def _name_maps(records):
    # Keep one snapshot only; the source loader replaces the list on index reload.
    global _NAME_CACHE
    if _NAME_CACHE is not None and _NAME_CACHE[0] is records:
        return _NAME_CACHE[1:]
    exact, short = {}, {}
    for record in records:
        name = record['name']
        exact.setdefault(name, []).append(record)
        short.setdefault(name.rsplit('.', 1)[-1], []).append(record)
    _NAME_CACHE = (records, exact, short)
    return exact, short


def build_hints(statement, diagnostic='', *, suggested_names=(), limit=6):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 12:
        raise ValueError('limit must be between 1 and 12')
    if isinstance(suggested_names, str):
        raise TypeError('suggested_names must be a sequence of names')
    names = list(suggested_names)
    if len(names) > 32:
        raise ValueError('At most 32 suggested names are supported')
    records, _, mode = theorem_retrieval._library_records()
    exact, short = _name_maps(records)
    checks, preferred = [], []
    for requested in names:
        if not isinstance(requested, str) or len(requested) > 160 or not _NAME.fullmatch(requested):
            checks.append({'requested': str(requested)[:160], 'status': 'invalid', 'matches': []})
            continue
        if requested in TACTICS:
            checks.append({'requested': requested, 'status': 'tactic', 'matches': []})
            continue
        matches = exact.get(requested, [])
        if not matches and '.' not in requested:
            matches = short.get(requested, [])
        status = 'found' if len(matches) == 1 else 'ambiguous' if matches else 'missing'
        checks.append({'requested': requested, 'status': status,
                       'matches': sorted({r['name'] for r in matches})})
        if status == 'found':
            preferred.append(matches[0])
    selected, omitted, seen = [], [], set()
    def add_candidates(candidates):
        for record in candidates:
            name = record['name']
            if name in seen:
                continue
            seen.add(name)
            if len(exact.get(name, [])) != 1:
                omitted.append({'name': name, 'reason': 'ambiguous_source_declaration'})
                continue
            declaration = record.get('declaration', '')
            context = record.get('context', [])
            if not declaration or len(declaration) + sum(len(s) for s in context) > MAX_HINT_CHARS:
                omitted.append({'name': name, 'reason': 'missing_or_oversized_declaration'})
                continue
            selected.append({**record, 'context': list(context)})
            if len(selected) == limit:
                break
    add_candidates(preferred)
    # Exact usable names take priority; avoid a full lexical scan when already full.
    if len(selected) < limit:
        fallback = theorem_retrieval.search(statement, diagnostic, limit=limit, include_projects=False)
        add_candidates(fallback['theorems'])
    return {'mode': mode, 'toolchain': theorem_retrieval.PINNED_TOOLCHAIN,
            'theorems': selected, 'name_checks': checks, 'omitted': omitted,
            'notice': 'Names and declarations come from a source index or labeled bootstrap hints. '
                      'A missing index entry does not prove a name is absent from Lean. '
                      'Source extraction is not Lean elaboration; hypotheses and applicability '
                      'must be checked by Lean. These are not verified dependencies.'}
