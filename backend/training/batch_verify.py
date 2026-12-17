"""Offline dataset verification with batched Lean imports and per-goal audits.

Same fragment policy and container sandbox as the interactive runner. A failed
batch never certifies an unaffected goal: goals whose own lines carry an error
fail, and the rest are checked again without them. A batch that exceeds its
time limit is split in half; a single goal that still times out gets status
'timeout' (never verified, never a mathematical failure).
"""
import hashlib
import re

import lean_runner

ERROR_LINE = re.compile(r'/tmp/Main\.lean:(\d+):\d+: error:')
CHUNK = re.compile(r'(?=/tmp/Main\.lean:\d+:\d+:)')


def build_batch(sources):
    """One Lean file holding each goal in its own namespace -> (text, line spans)."""
    lines, parts, spans = [lean_runner.HEADER], [], []
    line = lean_runner.HEADER.count('\n') + 1
    for i, source in enumerate(sources):
        body = source[source.index('theorem council_goal'):]
        part = f'namespace batch_{i}\n{body}\nend batch_{i}\n'
        parts.append(part)
        spans.append((line, line + part.count('\n') - 1))
        line += part.count('\n')
    return ''.join(lines + parts), spans


async def verify_many(pairs, timeout=120):
    sources = [lean_runner.source_for(s, p, []) for s, p in pairs]
    text, spans = build_batch(sources)
    _, image = await lean_runner._command('docker', 'image', 'inspect', '--format', '{{.Id}}', lean_runner.IMAGE)
    batch_sha256 = hashlib.sha256(text.encode()).hexdigest()

    def meta(i):
        return dict(source=sources[i], source_sha256=hashlib.sha256(sources[i].encode()).hexdigest(),
                    image=lean_runner.IMAGE, image_id=image.strip(), toolchain=lean_runner.TOOLCHAIN,
                    mathlib=lean_runner.MATHLIB, batch_sha256=batch_sha256, batch_goal=f'batch_{i}.council_goal')

    try:
        code, log = await lean_runner.run_in_container(text, timeout=timeout)
    except TimeoutError:
        if len(pairs) == 1:
            return [{**meta(0), 'status': 'timeout', 'axioms': [], 'log': f'Batch time limit ({timeout}s) exceeded.'}]
        half = len(pairs) // 2
        return await verify_many(pairs[:half], timeout) + await verify_many(pairs[half:], timeout)
    if code in (125, 126, 127):
        raise RuntimeError('Lean batch infrastructure unavailable: ' + log)
    if code == 0:
        results = []
        for i in range(len(pairs)):
            match = re.search(r"'batch_" + str(i) + r"\.council_goal' (?:does not depend on any axioms|depends on axioms:\s*\[[^\]]*\])", log, re.S)
            results.append({**meta(i), **lean_runner.parse_result(
                0, match.group().replace(f'batch_{i}.council_goal', 'council_goal') if match else '')})
        return results

    error_lines = [int(n) for n in ERROR_LINE.findall(log)]
    failed = {i for i, (a, b) in enumerate(spans) if any(a <= n <= b for n in error_lines)}
    chunks = [(int(m.group(1)), c) for c in CHUNK.split(log) if (m := re.match(r'/tmp/Main\.lean:(\d+):', c))]
    results = [None] * len(pairs)
    for i in failed:
        a, b = spans[i]
        # Keep this goal's diagnostics only; no other target is leaked into prompts.
        own = [c.split("'batch_", 1)[0].strip() for n, c in chunks if a <= n <= b]
        results[i] = {**meta(i), 'status': 'failed', 'axioms': [], 'log': '\n'.join(own)}
    rest = [i for i in range(len(pairs)) if i not in failed]
    if failed and len(rest) > 1:
        # Re-check the unaffected goals together; the batch is strictly smaller.
        for i, result in zip(rest, await verify_many([pairs[i] for i in rest], timeout)):
            results[i] = result
    else:
        # Unattributable failure or a single survivor: check each goal on its own.
        for i in rest:
            results[i] = {**meta(i), **await lean_runner.verify(*pairs[i])}
    return results
