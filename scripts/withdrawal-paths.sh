#!/bin/bash
set -euo pipefail
git diff --name-only --no-renames -z "$1...$2" | {
selected=1
while IFS= read -r -d '' path; do
  case "$path" in
    integration/replay/*|src/fri/state/*|src/fri/kernel/*|src/fri/fri.py|src/fri/fri_agent.py|src/fri/fri_actions.py|src/fri/fri_chat.py|src/fri/fri_image_share.py|src/fri/fri_turn_withdrawal.py|src/fri/fri_channel_withdrawal.py|docs/integration-pair.json|.github/workflows/withdrawal.yml|scripts/withdrawal-paths.sh|scripts/offline-checks.sh|pyproject.toml|uv.lock|.python-version)
      selected=0 ;;
  esac
done
exit "$selected"
}
