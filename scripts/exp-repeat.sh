#!/usr/bin/env bash
# Experiment only. exp-repeat.sh load LEGS SHARD: runs a leg over and over until the repeats are done.
# exp-repeat.sh repeat COPY: 5 rounds of the real-time tests, then of the tests that normally run alone.
set -uo pipefail
cd "$(dirname "$0")/.."; out=${RUNNER_TEMP:?}/repeats; mkdir -p "$out"
stamp() { echo "$(date +%s.%1N) $*" | tee -a "$out/times.txt"; }
if [ "$1" = load ]; then
  n=0
  while [ ! -e "$out/done" ]; do
    n=$((n + 1)); stamp "load $2 ${3:-} start $n"
    FRI_SHARD=${3:-} scripts/offline-checks.sh check "$2"; stamp "load $2 ${3:-} end $n exit $?"
  done
  exit 0
fi
J=tests/jpcall I=integration/compat_tests
sleep 20  # Lets the load get past its imports.
for n in 1 2 3 4 5; do
  export EXP_OUT=$out/timed-$2-$n
  export EXP_INTEGRATION="$I/test_fri_timing.py $I/test_fri_model_deadline.py $I/test_fri_controls.py $I/test_fri_attention_stalls.py $I/test_fri_mentions.py"
  export EXP_UNIT="$J/test_engine_flow.py $J/test_engine_greeting.py $J/test_engine_transport.py $J/test_engine_permission.py $J/test_engine_closing.py $J/test_engine_speech_regressions.py"
  stamp "timed start $n"; FRI_SHARD=0/1 scripts/offline-checks.sh check repeat-integration repeat-unit; stamp "timed end $n exit $?"
  export EXP_OUT=$out/alone-$2-$n EXP_INTEGRATION=$I/test_fri_conversation.py
  export EXP_UNIT="tests/test_state_embedded.py tests/test_turn_latency.py tests/test_model_text.py tests/test_public_metadata.py tests/test_main_signals.py $J/test_engine_closing.py $J/test_discord_devbot.py $J/test_discord_regressions.py $J/test_engine_flow.py $J/test_owner_recording.py $J/test_discord_command.py"
  stamp "alone start $n"; FRI_SHARD=alone scripts/offline-checks.sh check repeat-integration repeat-unit; stamp "alone end $n exit $?"
done
touch "$out/done"
