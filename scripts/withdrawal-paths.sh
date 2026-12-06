#!/bin/bash
set -euo pipefail
if [ "$#" -ne 2 ]; then exit 2; fi
if ! paths=$(mktemp "${TMPDIR:-/tmp}/withdrawal-paths.XXXXXXXX"); then exit 2; fi
trap 'rm -f -- "$paths" || exit 2' EXIT
if ! git diff --name-only --no-renames -z "$1...$2" > "$paths"; then exit 2; fi
exec 3< "$paths" || exit 2
selected=1
while IFS= read -r -d '' path; do
  case "$path" in
    integration/replay/*|src/fri/state/*|src/fri/kernel/*|src/fri/fri.py|src/fri/fri_agent.py|src/fri/fri_actions.py|src/fri/fri_chat.py|src/fri/fri_image_share.py|src/fri/fri_turn_withdrawal.py|src/fri/fri_channel_withdrawal.py|src/fri/discord_out.py|src/fri/fri_conversation.py|docs/integration-pair.json|.github/workflows/withdrawal.yml|scripts/withdrawal-paths.sh|scripts/offline-checks.sh|pyproject.toml|uv.lock|.python-version)
      selected=0 ;;
  esac
done <&3
exit "$selected"
