#!/usr/bin/env bash
# Commit and push pipeline state from a workflow.
# Usage: save_state.sh "<commit message>" <file>...
set -euo pipefail
message="$1"; shift

# Recent writes can sit in pod.db-wal, which is not committed. Fold them in.
python - <<'PY'
import os, sqlite3
if os.path.exists("pod.db"):
    conn = sqlite3.connect("pod.db")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
PY

git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
for f in "$@"; do
  if [ -e "$f" ]; then git add -- "$f"; fi
done
if git diff --cached --quiet; then
  echo "No state changes to save."
  exit 0
fi
git commit -m "$message [skip ci]"
git push
