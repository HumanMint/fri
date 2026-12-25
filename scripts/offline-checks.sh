#!/usr/bin/env bash
# Offline verification shared by maintainers and review agents.
#
#   scripts/offline-checks.sh setup [fri]   # once per Gene commit; the only step that uses the network
#   scripts/offline-checks.sh [check] [LEG...]  # credential-free, network-denied
#   scripts/offline-checks.sh all           # setup, then check
#
# Legs (default: all): unit, state (Gene's controller tests, ported), integration and ruff run in Fri's
# venv and need no Gene checkout. red runs only the tests marked `red` (they need a real Red bot) in a Gene
# venv: the exact Gene commit in docs/integration-pair.json (verified_controller_commit), extracted with
# `git archive` and given its own venv from that commit's uv.lock, with the controller coming from
# fri.state. `setup fri` and `check unit state integration ruff` never touch Gene.
# FRI_SHARD=i/n runs one share of unit, state or integration. Unit and integration shards leave out the timed tests
# (listed in integration/shard.py), which FRI_SHARD=alone runs with nothing beside them; state shards keep theirs.
# FRI_OFFLINE_JOBS=n (default 2) is how many shares of those legs run side by side when FRI_SHARD is unset; 1 runs each leg whole.
# Environment overrides: GENE_SHA, GENE_REPO (default ../gene), FRI_OFFLINE_CACHE, FRI_OFFLINE_KEEP (cached Gene commits kept besides the current one, default 10;
# setup removes older ones unused for 7 days), FRI_VENV (default .venv), FRI_OFFLINE_LEG_TIMEOUT (a coreutils `timeout` duration per leg, default 45m), OFFLINE_ISOLATION=python to accept the Python-only
# guard (best effort) inside an outer network-denied sandbox. Bash 3.2 compatible (macOS /bin/bash).
# Nothing runs Python with the caller's environment before `check` clears it.
set -euo pipefail

FRI=$(cd "$(dirname "$0")/.." && pwd)
MODE=${1:-check}
CACHE_ROOT=${FRI_OFFLINE_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/fri-offline}
GENE_REPO=${GENE_REPO:-$FRI/../gene}
FRI_VENV=${FRI_VENV:-$FRI/.venv}
# Deny outbound IP, and the system resolver's socket: macOS resolves names through mDNSResponder,
# which an IP-only rule does not cover. The localhost allow comes last: the last matching rule wins, so an
# allow before the resolver deny blocked real loopback connects (the embedded controller's tests).
PROFILE='(version 1)(allow default)(deny network-outbound (remote ip "*:*"))(deny network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))(allow network-outbound (remote ip "localhost:*"))'

die() { echo "offline-checks: $*" >&2; exit 1; }

# Only the red leg and its setup need Gene; the other legs never read the pin.
need_gene() {
  if [ -z "${GENE_SHA:-}" ]; then
    # Parsed without Python: no interpreter starts before the environment is cleared.
    GENE_SHA=$(sed -n 's/.*"verified_controller_commit"[[:space:]]*:[[:space:]]*"\([0-9a-f]\{40\}\)".*/\1/p' \
      "$FRI/docs/integration-pair.json" | head -n 1)
  fi
  case $GENE_SHA in
    *[!0-9a-f]* | '') die "GENE_SHA must be a full 40-character lowercase hex commit, got: $GENE_SHA" ;;
  esac
  [ ${#GENE_SHA} -eq 40 ] || die "GENE_SHA must be a full 40-character lowercase hex commit, got: $GENE_SHA"
  GENE_DIR=$CACHE_ROOT/$GENE_SHA
  GENE_SRC=$GENE_DIR/src
  GENE_VENV=$GENE_DIR/venv
  READY=$GENE_DIR/.ready
}

setup() {
  echo "setup: may use the network for dependency downloads (uv); no credentials are read."
  command -v uv >/dev/null || die 'uv is required (https://docs.astral.sh/uv/)'
  (cd "$FRI" && UV_PROJECT_ENVIRONMENT="$FRI_VENV" uv sync --frozen)
  [ "${1:-}" != fri ] || return 0
  need_gene
  git -C "$GENE_REPO" cat-file -e "$GENE_SHA^{commit}" 2>/dev/null ||
    die "Gene commit $GENE_SHA is not in $GENE_REPO; fetch it first: git -C $GENE_REPO fetch origin"
  [ ! -L "$READY" ] || die "$READY is a symlink, which setup never makes; check $GENE_DIR and remove it by hand"
  if [ -f "$READY" ] && [ "$(cat "$READY")" = "$GENE_SHA" ] && [ -x "$GENE_VENV/bin/python" ]; then
    echo "setup: Gene $GENE_SHA already prepared in $GENE_DIR"
    touch "$GENE_DIR" 2>/dev/null || :
    prune
    return
  fi
  rm -rf "$GENE_DIR"  # A partial earlier build has no .ready marker; rebuild it in place.
  mkdir -p "$GENE_SRC"
  git -C "$GENE_REPO" archive "$GENE_SHA" | tar -x -C "$GENE_SRC"
  UV_PROJECT_ENVIRONMENT="$GENE_VENV" uv sync --frozen --extra red --project "$GENE_SRC"
  echo "$GENE_SHA" > "$READY"
  echo "setup: Gene $GENE_SHA prepared in $GENE_DIR"
  prune
}

prune() {
  # Each prepared Gene commit is a source copy plus a full venv. Keep the current one and the
  # FRI_OFFLINE_KEEP (default 10) most recently used others (setup and check touch the folder).
  # Only folders setup made (a .ready holding their own commit) unused for 7 days are removed.
  # shortcut: no lock against a check running in another checkout; one that targets a commit
  # unused for 7 days and starts during this prune can fail. Rerun setup; add locking if it bites.
  keep=${FRI_OFFLINE_KEEP:-10}
  case $keep in
    '' | *[!0-9]*) echo "setup: FRI_OFFLINE_KEEP must be a whole number, got: $keep; not pruning" >&2 || :; return 0 ;;
  esac
  [ ${#keep} -le 6 ] || { echo "setup: FRI_OFFLINE_KEEP is too large: $keep; not pruning" >&2 || :; return 0; }
  entries=()
  for dir in "$CACHE_ROOT"/*; do  # A glob, not parsed ls output: odd names stay one path.
    sha=${dir##*/}
    case $sha in *[!0-9a-f]* | '') continue ;; esac
    [ ${#sha} -eq 40 ] && [ "$sha" != "$GENE_SHA" ] && [ -d "$dir" ] && [ ! -L "$dir" ] || continue
    [ -f "$dir/.ready" ] && [ ! -L "$dir/.ready" ] && [ "$(cat "$dir/.ready" 2>/dev/null)" = "$sha" ] || continue
    entries+=("$dir")
  done
  for dir in ${entries[@]+"${entries[@]}"}; do
    newer=0  # Rank by mtime; equal times rank by name, so the cap holds.
    for other in "${entries[@]}"; do
      if [ "$other" -nt "$dir" ] || { [ ! "$dir" -nt "$other" ] && [[ "$other" > "$dir" ]]; }; then
        newer=$((newer + 1))
      fi
    done
    [ "$newer" -ge "$keep" ] || continue
    [ -n "$(find "$dir" -maxdepth 0 -mtime +6 2>/dev/null)" ] || continue
    rm -f "$dir/.ready" 2>/dev/null || continue  # First, so a half-removed folder is never "prepared".
    if rm -rf "$dir" 2>/dev/null; then
      echo "setup: removed cached Gene ${dir##*/} (not among the $keep most recently used)" || :
    else
      echo "setup: could not fully remove cached Gene ${dir##*/}; it will be rebuilt if used" >&2 || :
    fi
  done
}

write_guard() {
  # Loaded via PYTHONPATH by every Python process in the check phase, alongside any OS sandbox.
  cat > "$1/sitecustomize.py" <<'PY'
"""offline-checks guard: deny non-loopback network and name lookups from Python's socket layer.

Best effort: native code and non-Python subprocesses are covered only by an OS-level sandbox.
"""
import functools
import ipaddress
import socket
import sys

_LOCAL = {None, '', 'localhost', '127.0.0.1', '::1', '0.0.0.0', '::'}
_SENDS = ('socket.connect', 'socket.sendto', 'socket.sendmsg')
_LOOKUPS = ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo')


def _host(value):
    if isinstance(value, tuple):
        value = value[0] if value else None
    return value.decode() if isinstance(value, bytes) else value


def _hook(event, args):
    if event in _SENDS:
        sock, address = args[0], args[-1]
        if (getattr(sock, 'family', None) in (socket.AF_INET, socket.AF_INET6) and
                isinstance(address, tuple) and _host(address) not in _LOCAL):
            raise PermissionError(f'offline-checks: outbound network denied ({event}, {address[0]})')
    elif event in _LOOKUPS and _host(args[0]) not in _LOCAL:
        raise PermissionError(f'offline-checks: name lookup denied ({event}, {_host(args[0])})')


sys.addaudithook(_hook)


def _numeric(host):
    try:
        ipaddress.ip_address(str(host).split('%', 1)[0])
        return True
    except ValueError:
        return False


def _address(name, args):
    if name in ('connect', 'connect_ex', 'bind'):
        return args[0] if args else None
    if name == 'sendto':
        return args[-1] if len(args) >= 2 else None
    return args[3] if len(args) >= 4 else None  # sendmsg(buffers, ancdata, flags, address)


def _checked(name):
    """CPython resolves hostnames in C before the audit event; check them in Python first."""
    real = getattr(socket.socket, name)

    @functools.wraps(real)
    def method(self, *args):
        address = _address(name, args)
        if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host = _host(address)
            if host not in _LOCAL and (name != 'bind' or not _numeric(host)):
                raise PermissionError(f'offline-checks: outbound network denied (socket.{name}, {host})')
        return real(self, *args)
    return method


for _name in ('connect', 'connect_ex', 'sendto', 'sendmsg', 'bind'):
    setattr(socket.socket, _name, _checked(_name))
PY
}

choose_isolation() {
  SANDBOX=()
  if [ "${OFFLINE_ISOLATION:-auto}" = python ]; then
    ISOLATION='python-guard only (best effort; relies on an outer OS sandbox for full denial)'
    return
  fi
  if [ "$(uname)" = Darwin ] && /usr/bin/sandbox-exec -p "$PROFILE" /usr/bin/true 2>/dev/null; then
    ISOLATION='sandbox-exec + python-guard'
    SANDBOX=(/usr/bin/sandbox-exec -p "$PROFILE")
  elif [ "$(uname)" = Linux ] && command -v unshare >/dev/null && unshare -rn true 2>/dev/null; then
    ISOLATION='unshare -rn + python-guard'
    # A new netns starts with loopback down; the embedded controller is reached on loopback.
    SANDBOX=(unshare -rn sh -c '/usr/sbin/ip link set lo up 2>/dev/null || /sbin/ip link set lo up 2>/dev/null; exec "$@"' sh)
  else
    die 'no OS-level network sandbox is available here (sandbox-exec / unshare -rn). Run inside an outer
network-denied sandbox and set OFFLINE_ISOLATION=python to accept the Python-only guard as best effort.'
  fi
}

# run PYTHONPATH SANDBOXED(0|1) COMMAND...: cleared environment, temporary home/config. A set RUN_LIMIT stops the
# command after that long: TERM, then KILL 10s later; -v names the signal in the log. --foreground keeps the leg in
# this script's process group, so stopping the script (Ctrl-C, an outer timeout) stops the leg too. Its cost: at the
# limit only the leg's own process is signalled, not processes its tests started; in CI the job's cleanup takes those.
run() {
  local pythonpath=$1 sandboxed=$2
  shift 2
  local prefix=()
  if [ "$sandboxed" = 1 ]; then
    prefix=(${SANDBOX[@]+"${SANDBOX[@]}"})
  fi
  if [ -n "${RUN_LIMIT:-}" ]; then
    prefix=(${prefix[@]+"${prefix[@]}"} timeout --foreground -v --kill-after=10 "$RUN_LIMIT")
  fi
  env -i PATH=/usr/bin:/bin HOME="$WORK/home" TMPDIR="$WORK/tmp" XDG_CONFIG_HOME="$WORK/config" \
    XDG_CACHE_HOME="$WORK/cache" PYTHONDONTWRITEBYTECODE=1 RUFF_NO_CACHE=true PYTHONPATH="$pythonpath" \
    ${prefix[@]+"${prefix[@]}"} "$@"
}

# Targets are RFC 5737/6761 test addresses that never reach a real host.
CANARY='
import errno, socket, sys
layer = sys.argv[1]
TEST_IP, TEST_NAME = "198.51.100.1", "offline-canary.invalid"
def udp():
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
def tcp():
    sock = socket.socket()
    sock.settimeout(3)
    return sock
probes = {"connect": lambda: tcp().connect((TEST_IP, 443))}
if layer == "guard":
    class MissedByGuard(Exception):
        pass
    def backstop(event, args):  # Added after the guard: a miss stops here, before any traffic.
        if event.startswith("socket.") and event not in ("socket.__new__", "socket.bind"):
            raise MissedByGuard(event)
    sys.addaudithook(backstop)
    probes.update({
        "sendto": lambda: udp().sendto(b"x", (TEST_IP, 9)),
        "sendmsg": lambda: udp().sendmsg([b"x"], [], 0, (TEST_IP, 9)),
        "getaddrinfo": lambda: socket.getaddrinfo(TEST_NAME, 443),
        "gethostbyname": lambda: socket.gethostbyname(TEST_NAME),
        "gethostbyname_ex": lambda: socket.gethostbyname_ex(TEST_NAME),
        "gethostbyaddr": lambda: socket.gethostbyaddr(TEST_IP),
        "getnameinfo": lambda: socket.getnameinfo((TEST_IP, 443), 0),
        # Hostnames passed to socket methods are resolved before any audit event fires.
        "connect(name)": lambda: tcp().connect((TEST_NAME, 443)),
        "connect_ex(name)": lambda: tcp().connect_ex((TEST_NAME, 443)),
        "sendto(name)": lambda: udp().sendto(b"x", (TEST_NAME, 9)),
        "sendmsg(name)": lambda: udp().sendmsg([b"x"], [], 0, (TEST_NAME, 9)),
        "bind(name)": lambda: tcp().bind((TEST_NAME, 0)),
    })
for name, probe in probes.items():
    try:
        probe()
    except OSError as exc:
        guard = isinstance(exc, PermissionError) and "offline-checks" in str(exc)
        denied = isinstance(exc, PermissionError) or exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)
        if not (guard if layer == "guard" else denied):
            print(name, "inconclusive, not a denial by this layer:", exc); sys.exit(2)
        print(name, "blocked")
    except Exception as exc:
        print(name, "NOT DENIED by this layer:", type(exc).__name__, exc); sys.exit(1)
    else:
        print(name, "SUCCEEDED: network is not blocked"); sys.exit(1)
'

canaries() {
  # Prove each layer every run: the Python guard alone, then the OS sandbox alone.
  run "$WORK/guard" 0 "$FRI_VENV/bin/python" -c "$CANARY" guard | sed 's/^/canary (python-guard): /' ||
    die 'the Python network guard did not deny an outbound connection'
  case " $LEGS " in  # The red leg runs another interpreter, so the guard is proved on it too.
    *" red "*) run "$WORK/guard" 0 "$GENE_VENV/bin/python" -c "$CANARY" guard | sed 's/^/canary (red python-guard): /' ||
      die 'the Python network guard did not deny an outbound connection in the Gene venv' ;;
  esac
  if [ ${#SANDBOX[@]} -gt 0 ]; then
    run '' 1 "$FRI_VENV/bin/python" -c "$CANARY" os | sed 's/^/canary (os sandbox): /' ||
      die 'the OS sandbox did not deny an outbound connection'
  fi
}

# suite NAME COMMAND...: one leg, its output kept in $WORK/logs/NAME.log and shown only when it ends; sets failed=1.
# A leg past LEG_LIMIT is stopped by run() and reported with a longer tail (the faulthandler dump is in it).
suite() {
  local name=$1 tail_lines=60
  shift
  if RUN_LIMIT=$LEG_LIMIT "$@" > "$WORK/logs/$name.log" 2>&1; then
    printf '%-12s ok      %s\n' "$name" "$(tail -n 1 "$WORK/logs/$name.log")"
    grep '^SKIPPED' "$WORK/logs/$name.log" | sed 's/^/    /' || :  # each skip's reason, from -rs
    if [ "$name" = unit-burst ]; then
      grep '^embedded burst max heartbeat gap:' "$WORK/logs/$name.log" | sed 's/^/    /' || :
    fi
  else
    if [ -n "$LEG_LIMIT" ] && grep -q '^timeout: sending signal' "$WORK/logs/$name.log"; then
      echo "$name TIMED OUT after $LEG_LIMIT"
      tail_lines=300
    else
      printf '%-12s FAILED  %s\n' "$name" "$(tail -n 1 "$WORK/logs/$name.log")"
    fi
    sed 's/^/    /' "$WORK/logs/$name.log" | tail -n "$tail_lines"
    failed=1
  fi
}

# stop STATUS: end split's running step, all of its process group, and leave.
stop() {
  kill -- "-$!" 2>/dev/null || :
  wait || :
  exit "$1"
}

# step COMMAND...: run one step of split and wait for it; sets failed=1. It runs in the background, because bash runs a
# trap only after a foreground command has ended. perl gives it a process group of its own, which stop() ends, and
# undoes bash's ignoring of SIGINT in background commands, which breaks signal tests.
step() {
  local status=0
  perl -e 'setpgrp; $SIG{INT} = $SIG{QUIT} = "DEFAULT"; exec @ARGV or die "$ARGV[0]: $!\n"' "$@" <&0 &
  wait "$!" || status=$?
  [ "$status" -le 128 ] || stop "$status"  # A signal ended it.
  [ "$status" = 0 ] || failed=1
}

# split JOBS LEG...: unit, state and integration as shares, JOBS at a time, then their timed tests with nothing beside
# them, then the other legs. xargs fails when any of its commands fails.
split() {
  local jobs=$1 self=$FRI/scripts/offline-checks.sh leg shares i pieces='' timed='' rest='' failed=0
  shift
  for leg in integration state unit red ruff; do  # The longest leg first.
    case " $* " in *" $leg "*) ;; *) continue ;; esac
    case $leg in
      integration) shares=$((jobs * 2)) timed="$leg" ;;
      state) shares=$jobs ;;
      unit) shares=1 timed="$timed $leg" ;;
      *) rest="$rest $leg"; continue ;;
    esac
    i=0
    while [ "$i" -lt "$shares" ]; do pieces="$pieces$i/$shares $leg "; i=$((i + 1)); done
  done
  trap 'stop 129' HUP
  trap 'stop 130' INT
  trap 'stop 143' TERM
  # A KILL leaves no time to stop the running shares, but 255 keeps xargs from starting more once this script is gone
  # or a zombie.
  # shellcheck disable=SC2016  # $0 to $3 are for the inner shell.
  step xargs -P "$jobs" -n 2 sh -c 'case $(ps -o stat= -p "$1") in "" | Z*) exit 255 ;; esac
    FRI_SHARD=$2 exec "$0" check "$3"' "$self" "$$" <<< "$pieces"
  # shellcheck disable=SC2086  # Words are split on purpose.
  if [ -n "$timed" ]; then FRI_SHARD=alone step "$self" check $timed; fi
  # shellcheck disable=SC2086
  if [ -n "$rest" ]; then step "$self" check $rest; fi
  [ "$failed" = 0 ] || die 'one or more offline checks failed'
  echo 'check: every share passed'
}

check() {
  local legs=${*:-unit state integration red ruff} leg jobs=${FRI_OFFLINE_JOBS:-2}
  LEGS=$legs
  for leg in $legs; do
    case $leg in unit | state | integration | red | ruff) ;; *) die "unknown leg: $leg (use unit, state, integration, red, ruff)" ;; esac
  done
  case $jobs in '' | *[!0-9]* | 0*) die "FRI_OFFLINE_JOBS must be a whole number from 1, got: $jobs" ;; esac
  case " $legs " in
    *" red "*)
      need_gene
      [ -f "$READY" ] && [ "$(cat "$READY")" = "$GENE_SHA" ] ||
        die "Gene $GENE_SHA is not prepared; run: scripts/offline-checks.sh setup"
      # Without Red the red tests would skip and the leg would pass having run nothing. -I ignores the caller's
      # PYTHONPATH and user site, as the leg's own cleared environment does.
      "$GENE_VENV/bin/python" -I -c 'import redbot' 2>/dev/null ||
        die "the Gene environment $GENE_VENV cannot import redbot, so the red leg would run nothing; run: scripts/offline-checks.sh setup"
      touch "$GENE_DIR" 2>/dev/null || :  # Marks it recently used for prune.
      ;;
  esac
  [ -x "$FRI_VENV/bin/python" ] || die "no Fri environment at $FRI_VENV; run: scripts/offline-checks.sh setup"
  case " $legs " in
    *" unit "* | *" state "* | *" integration "*)
      # shellcheck disable=SC2086
      if [ "$jobs" -gt 1 ] && [ -z "${FRI_SHARD:-}" ]; then split "$jobs" $legs; return; fi ;;
  esac
  WORK=$(mktemp -d "${TMPDIR:-/tmp}/fri-offline.XXXXXX")
  trap 'rm -rf "$WORK"' EXIT
  mkdir -p "$WORK/home" "$WORK/tmp" "$WORK/config" "$WORK/cache" "$WORK/guard" "$WORK/logs"
  write_guard "$WORK/guard"
  choose_isolation
  echo "check: legs: $legs, isolation: $ISOLATION, no credentials in environment"
  LEG_LIMIT=${FRI_OFFLINE_LEG_TIMEOUT:-45m}
  if [ ! -x /usr/bin/timeout ] && [ ! -x /bin/timeout ]; then
    echo 'check: no timeout command here, so the legs have no time limit'
    LEG_LIMIT=
  fi
  canaries
  cd "$FRI"
  failed=0
  # Every test is in exactly one leg: tests marked `red` need a real Red bot and run only in the red leg.
  for leg in $legs; do
    case $leg in
      unit)
        case ${FRI_SHARD:-} in
          '' | alone) suite unit-burst run "$WORK/guard" 1 "$FRI_VENV/bin/python" -m pytest -q -s -o faulthandler_timeout=600 -p no:cacheprovider tests/test_state_embedded.py::test_the_loop_keeps_turning_through_a_burst ;;
          *) echo "unit: shard $FRI_SHARD leaves out the burst test and the other timed tests; FRI_SHARD=alone runs them" ;;
        esac
        suite unit run "$WORK/guard:$FRI/integration" 1 env FRI_SHARD="${FRI_SHARD:-}" \
          "$FRI_VENV/bin/python" -m pytest -q -o faulthandler_timeout=600 -p no:cacheprovider -p shard --deselect=tests/test_state_embedded.py::test_the_loop_keeps_turning_through_a_burst tests ;;
      state) suite state run "$WORK/guard:$FRI/src:$FRI/integration" 1 env FRI_SHARD="${FRI_SHARD:-}" \
        "$FRI_VENV/bin/python" -m pytest -q -o faulthandler_timeout=600 -p no:cacheprovider -p shard -rs -m 'not red' integration/state ;;
      integration) suite integration run "$WORK/guard:$FRI/src:$FRI/integration" 1 env FRI_SHARD="${FRI_SHARD:-}" \
        "$FRI_VENV/bin/python" -m pytest -q -o faulthandler_timeout=600 -p no:cacheprovider -p shard -m 'not red' integration/compat_tests integration/replay ;;
      red) suite red run "$WORK/guard:$FRI/src:$FRI/integration:$GENE_SRC/src:$GENE_SRC" 1 \
        env FRI_RED_LEG=1 "$GENE_VENV/bin/python" -m pytest -q -o faulthandler_timeout=600 -p no:cacheprovider -m red integration/compat_tests integration/state ;;
      ruff) suite ruff run '' 1 "$FRI_VENV/bin/ruff" check --no-cache . ;;
    esac
  done
  [ "$failed" = 0 ] || die 'one or more offline checks failed'
  echo 'check: all offline checks passed'
}

case "$MODE" in
  setup) setup "${2:-}" ;;
  check) shift || :; check "$@" ;;
  all) setup; check ;;
  *) die "unknown mode: $MODE (use setup, check or all)" ;;
esac
