#!/usr/bin/env bash
set -euo pipefail
# Refuses a direct push to main, and a force-push to main even with the override.
# Deliberate human override: FANOPS_ALLOW_MAIN_PUSH=1 git push ...
# pre-commit describes the push in PRE_COMMIT_*: the remote branch, its commit (FROM_REF) and the pushed one (TO_REF).
[[ "${PRE_COMMIT_REMOTE_BRANCH:-}" == "refs/heads/main" ]] || exit 0
if [[ "${FANOPS_ALLOW_MAIN_PUSH:-0}" != "1" ]]; then
  echo "REFUSED: direct push to main is blocked. Open a PR and merge on green CI." >&2
  echo "(deliberate human override: FANOPS_ALLOW_MAIN_PUSH=1 git push ...)" >&2
  exit 1
fi
if ! git merge-base --is-ancestor "$PRE_COMMIT_FROM_REF" "$PRE_COMMIT_TO_REF"; then
  echo "REFUSED: force-push to main (non-fast-forward) is blocked." >&2
  exit 1
fi
