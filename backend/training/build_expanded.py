"""Build the expanded dataset with resumable, actually checked per-source cache."""
import argparse
import asyncio
import json
from pathlib import Path
import time
import lean_runner
from build_curriculum import build, digest, statement_key, validate_partitions, bad_candidate
import crossdomain_curriculum
import expanded_curriculum
from batch_verify import verify_many
from proof_orchestrator import PROOF_SYSTEM


CURRICULA={
    'expanded':(expanded_curriculum.curriculum,'Expanded elementary proof and compiler-error repair curriculum',
                'Original template-generated data. Variants share family splits; not 500 independent proof strategies. Synthetic errors were actually checked, not collected from natural model failures. No research-level claim.'),
    'crossdomain':(crossdomain_curriculum.curriculum,'Multi-step proofs paired with hand-written views from another field',
                   'Original template-generated data; each family shares one proof idea. Views are human-written, not model-found. Mistakes are authored and Lean-checked to fail, not natural model failures. No research-level claim.'),
}


def mix_previous(path,count):
    """Replay a deterministic sample of an earlier verified train split so old skills
    are kept. The system prompt is refreshed to the current PROOF_SYSTEM."""
    rows=[json.loads(l) for l in (Path(path)/'train.jsonl').read_text().splitlines()]
    rows=sorted(rows,key=lambda r:digest(json.dumps(r,sort_keys=True)))[:count]
    for r in rows:
        r['prompt'][0]['content']=PROOF_SYSTEM
        r['metadata']={**r['metadata'],'replayed_from':str(path)}
    return rows


async def main(args):
    output=Path(args.output)
    if (output/'manifest.json').exists():
        raise ValueError('Completed dataset is immutable; choose a new path.')
    benchmarks=sorted((Path(__file__).resolve().parents[1]/'benchmarks').glob('*.json'))
    reserved={statement_key(r['statement']) for f in benchmarks for r in json.loads(f.read_text())}
    rows=CURRICULA[args.curriculum][0](reserved)
    validate_partitions(rows,reserved)
    for r in rows:
        lean_runner.source_for(r['statement'],r['proof'],[])
    output.mkdir(parents=True,exist_ok=True)
    cachefile=output/'verification-cache.jsonl'
    cache={}
    if cachefile.exists():
        for line in cachefile.read_text().splitlines():
            row=json.loads(line); cache[row['key']]=row['result']
    groups=[[(r['statement'],r['proof']) for r in rows], [(r['statement'],bad_candidate(r)) for r in rows]]
    def key(s,p): return digest(lean_runner.source_for(s,p,[]))
    groups=[[(s,p) for s,p in group if key(s,p) not in cache] for group in groups]
    total=sum(map(len,groups)); checked=0
    chunks=[group[i:i+args.batch_size] for group in groups for i in range(0,len(group),args.batch_size)]
    for chunk in chunks:
        results=await verify_many(chunk)
        with cachefile.open('a') as stream:
            for (s,p),result in zip(chunk,results):
                if result['status'] not in ('verified','failed'):
                    raise RuntimeError(json.dumps(result))
                k=key(s,p); cache[k]=result
                stream.write(json.dumps({'key':k,'result':result},ensure_ascii=False)+'\n')
        checked+=len(chunk)
        print(f'Lean checked {checked}/{total} new candidates',flush=True)
    async def cached(s,p): return cache[key(s,p)]
    data,heldout,audit=await build(rows,cached)
    mixed=mix_previous(args.mix_from,args.mix_count) if args.mix_from else []
    data['train']+=mixed
    hashes={}
    for split,records in data.items():
        name=split+'.jsonl'; content=''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in records)
        (output/name).write_text(content); hashes[name]=digest(content)
    (output/'heldout.json').write_text(json.dumps(heldout,ensure_ascii=False,indent=2))
    manifest=dict(format_version=1,created_at=time.time(),counts={s:len(v) for s,v in data.items()},
                  files_sha256=hashes,heldout_sha256=digest((output/'heldout.json').read_text()),
                  family_splits={r['family']:r['split'] for r in rows},audit=audit,
                  curriculum=args.curriculum,reserved_benchmarks=[f.name for f in benchmarks],
                  mixed_from=dict(path=args.mix_from,count=len(mixed),
                                  manifest_sha256=digest((Path(args.mix_from)/'manifest.json').read_text())) if mixed else None,
                  purpose=CURRICULA[args.curriculum][1],limitations=CURRICULA[args.curriculum][2])
    (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    print(json.dumps({'counts':manifest['counts'],'heldout':len(heldout),'families':{s:len({r['family'] for r in rows if r['split']==s}) for s in ('train','validation','test')}}))

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--output',required=True);p.add_argument('--batch-size',type=int,default=24)
    p.add_argument('--curriculum',choices=sorted(CURRICULA),default='expanded')
    p.add_argument('--mix-from',help='earlier dataset whose train split is partly replayed')
    p.add_argument('--mix-count',type=int,default=200)
    asyncio.run(main(p.parse_args()))
