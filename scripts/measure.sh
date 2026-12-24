#!/usr/bin/env bash
# Experiment only: one matrix entry's measurements, one after the other. Results go to $OUT; a failing test never
# stops the later ones (its exit code is recorded in walls.tsv).
set -u
cd "$(dirname "$0")/.."
BURST=tests/test_state_embedded.py::test_the_loop_keeps_turning_through_a_burst
FULL='--durations=0 --durations-min=0.05 -vv'
export PYTEST_ADDOPTS=$FULL

now() { date +%s.%N; }

# finish LABEL START EXIT_CODES: the wall time ends here.
finish() {
  local end
  end=$(now)
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$end" "$3" | tee -a "$OUT/walls.tsv"
}

# one LABEL LEG...: one invocation of the offline checks.
one() {
  local label=$1 start code=0
  shift
  start=$(now)
  MEASURE_LABEL=$label scripts/offline-checks.sh check "$@" > "$OUT/$label.out" 2>&1 || code=$?
  finish "$label" "$start" "$code"
}

# together LABEL SPEC...: every SPEC (LEG or LEG:N shards) started at once, all waited for.
together() {
  local label=$1 start spec leg count i pid code codes='' pids=()
  shift
  start=$(now)
  for spec in "$@"; do
    leg=${spec%:*} count=${spec#*:}
    if [ "$leg" = "$count" ]; then
      MEASURE_LABEL=$label scripts/offline-checks.sh check "$leg" > "$OUT/$label-$leg.out" 2>&1 &
      pids+=($!)
      continue
    fi
    for ((i = 0; i < count; i++)); do
      if [ "$leg" = unit ]; then  # The burst test ran alone before; keep it out of the shards.
        FRI_OFFLINE_BURST=skip PYTEST_ADDOPTS="$FULL --deselect=$BURST" FRI_STATE_SHARD=$i/$count \
          MEASURE_LABEL=$label.$i scripts/offline-checks.sh check unit > "$OUT/$label.$i-unit.out" 2>&1 &
      else
        FRI_STATE_SHARD=$i/$count MEASURE_LABEL=$label.$i \
          scripts/offline-checks.sh check "$leg" > "$OUT/$label.$i-$leg.out" 2>&1 &
      fi
      pids+=($!)
    done
  done
  for pid in "${pids[@]}"; do
    code=0
    wait "$pid" || code=$?
    codes="$codes $code"
  done
  finish "$label" "$start" "${codes# }"
}

compile() {
  local start code=0
  start=$(now)
  .venv/bin/python -m compileall -q .venv/lib/python3.11/site-packages src > "$OUT/compile.out" 2>&1 || code=$?
  finish compile "$start" "$code"
}

variants() {
  one "$1-today" "$1"
  TMPDIR=/dev/shm one "$1-shm" "$1"
  compile
  one "$1-compiled" "$1"
}

nproc; grep -m 1 'model name' /proc/cpuinfo; df -h /tmp /dev/shm; free -h
case $1 in
  base)
    one base unit integration red
    PYTEST_ADDOPTS=--collect-only one collect unit integration red ;;
  state-base)
    one state-today state
    PYTEST_ADDOPTS=--collect-only one collect state
    TMPDIR=/dev/shm one state-shm state ;;
  integration-variants) variants integration ;;
  unit-variants) variants unit ;;
  integration-par)
    together integration-par4 integration:4
    together integration-par8 integration:8 ;;
  state-par)
    together state-par4 state:4
    TMPDIR=/dev/shm together state-par4-shm state:4 ;;
  unit-par)
    FRI_OFFLINE_BURST=only one burst-before-par2 unit
    together unit-par2 unit:2
    FRI_OFFLINE_BURST=only one burst-before-par4 unit
    together unit-par4 unit:4 ;;
  all-in-one)
    for round in a b; do
      FRI_OFFLINE_BURST=only one "burst-before-all-$round" unit
      together "all-$round" integration:6 unit:3 red
    done ;;
  *) echo "unknown entry: $1" >&2; exit 2 ;;
esac
grep -hE '^(unit|unit-burst|state|integration|red) +(ok|FAILED)|TIMED OUT|^offline-checks:' "$OUT"/*.out
exit 0
