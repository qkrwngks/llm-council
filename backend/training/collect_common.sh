# Shared by collect_free_loop.sh and collect_claude.sh (source it; zsh).
# One definition of the problem sets, the trace directory layout, and "already done".
cd "${0:A:h}" || exit 1
export DOCKER_HOST=unix://$HOME/.colima/default/docker.sock
T=../../training-data/repair-004/traces
I=../../training-data/repair-004/inputs
typeset -A SET
SET[validation40]=../../training-data/problems-004/validation.json
SET[train150]=$I/train-short150.json
SET[train-rest]=$I/train-rest.json

# Every writer's trace dir for a set except $2 (pilots excluded). run_repair_loop's
# --skip-done-in also checks each dir's manifest, so incompatible runs are refused.
others() {
  local dirs=( $T/*-$1(N/) )
  dirs=( ${dirs:#$T/$2} ); dirs=( ${dirs:#$T/pilot-*} )
  print -l -- $dirs
}

# Problems of all sets that no writer has recorded yet.
remaining() {
  PYTHONPATH=.. ../.venv/bin/python - "$T" ${SET[validation40]} ${SET[train150]} ${SET[train-rest]} <<'PY'
import json, sys
from pathlib import Path
from run_repair_loop import read_jsonl  # tolerates a torn last line
T = Path(sys.argv[1])
done = {r['id'] for f in T.glob('*/results.jsonl') if not f.parent.name.startswith('pilot') for r in read_jsonl(f)}
print(sum(p['id'] not in done for a in sys.argv[2:] for p in json.loads(Path(a).read_text())))
PY
}

# run_repair_loop with the shared attempt budget; prints only progress and summary lines.
run() {
  PYTHONPATH=.. ../.venv/bin/python run_repair_loop.py --max-attempts 4 "$@" 2>&1 \
    | grep -vE "Warning|tracemalloc" | grep -E "STOPPED|COST CAP|not recorded|verified|completed|time_limit|^\{"
}
