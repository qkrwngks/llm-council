#!/bin/zsh
# Paid collection with Claude Opus 5.5 at effort high (approved by the user, 2026-11-16).
# Validation first. Each set's run stops once its estimated spend reaches
# MAX_USD_PER_SET (enforced per problem by run_repair_loop --max-usd; an unpriced
# result counts as unbounded). Rerun to resume.
source ${0:A:h}/collect_common.sh
export CLAUDE_MODEL=claude-opus-5-5 CLAUDE_EFFORT=high
MAX_USD_PER_SET=${MAX_USD_PER_SET:-10}
for set in validation40 train150 train-rest; do
  run --seat claude --concurrency 2 --seconds-per-problem 900 --call-timeout 900 --max-usd $MAX_USD_PER_SET \
    --problems ${SET[$set]} --skip-done-in $(others $set claude-o55-$set) --output $T/claude-o55-$set
done
