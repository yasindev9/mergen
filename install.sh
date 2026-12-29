#!/usr/bin/env bash
# One-command macOS/Linux installer for mergen (uses uv global editable tool install).
set -euo pipefail

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Install it first: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "Installing mergen from ${REPO_ROOT}..."

uv tool install --force --editable "${REPO_ROOT}[parse-html,parse-pdf,parse-ocr,ml]"
uv tool update-shell >/dev/null 2>&1 || true

echo ""
echo "Done! Open a new terminal and run from any directory:"
echo "  mergen          -> open interactive mergen> shell"
echo "  mergen shell    -> open interactive mergen> shell"
echo "  mergen help     -> list commands"
