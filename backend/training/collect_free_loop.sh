#!/bin/zsh
# Free-only trace collection. Each round: free API seats (Gemini hydrogen, then Groq)
# until their quotas stop them, then the local prover on this machine for a bounded
# number of problems. Every writer has its own output dir and skips problems any
# other writer already recorded, so no problem is traced twice. Rerun to resume.
source ${0:A:h}/collect_common.sh
PROVER=${PWD:h:h}/.cache/huggingface/hub/models--mlx-community--DeepSeek-Prover-V2-7B-4bit/snapshots/851514b69bf4bfbc326c55120d805e1e5146745e
LOCAL_PER_SET=${LOCAL_PER_SET:-4}

api() {  # $1 seat, $2 set
  local dir=$( [[ $1 == gemini ]] && echo gemini-h-$2 || echo $1-$2 )
  GEMINI_MODEL=gemini-4-hydrogen run --seat $1 --concurrency 3 --seconds-per-problem 900 --call-timeout 600 \
    --problems ${SET[$2]} --skip-done-in $(others $2 $dir) --output $T/$dir
}
local_prover() {  # $1 set; bounded so a round ends and the APIs get another turn
  run --prover-model $PROVER --retry-temperature 1.0 --max-tokens 768 --concurrency 1 --seconds-per-problem 360 \
    --max-new $LOCAL_PER_SET --problems ${SET[$1]} --skip-done-in $(others $1 prover-$1) --output $T/prover-$1
}

for round in {1..200}; do
  left=$(remaining); echo "== round $round $(date +%m-%d\ %H:%M) remaining=$left"
  (( left == 0 )) && { echo "ALL DONE"; break; }
  for set in validation40 train150 train-rest; do
    for seat in gemini groq; do api $seat $set; done
  done
  # API quotas exhausted (or sets finished): spend the wait on the free local prover.
  for set in validation40 train150 train-rest; do local_prover $set; done
  sleep 60  # guard: never spin if a writer fails instantly
done
