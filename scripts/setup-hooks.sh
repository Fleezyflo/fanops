#!/usr/bin/env bash
set -euo pipefail
# setup-hooks.sh — point git at .githooks (pre-commit + pre-push). Run once per clone; idempotent.
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
if [[ "$(git config --local core.hooksPath || true)" == ".githooks" ]]; then
  echo "[setup-hooks] already wired (core.hooksPath=.githooks)"
else
  git config --local core.hooksPath .githooks
  echo "[setup-hooks] wired core.hooksPath -> .githooks (pre-commit + pre-push)"
fi
