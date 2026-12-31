#!/usr/bin/env bash
# One-command macOS/Linux installer for mergen (uses uv global editable tool install).
# Author: Yasin Durak | https://github.com/yasindev9/mergen
set -euo pipefail

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Install it first: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "Installing mergen from ${REPO_ROOT}..."

uv tool install --force --editable "${REPO_ROOT}[parse-html,parse-pdf,parse-xlsx,parse-ocr,ml]"
uv tool update-shell >/dev/null 2>&1 || true

echo ""
echo "Done! (Yasin Durak · github.com/yasindev9/mergen)"
echo "For EVDS3 series, copy .env.example to .env at the repo root and set TCMB_EVDS_API_KEY."
echo "Open a new terminal and run from any directory:"
echo "  mergen          -> open interactive mergen> shell"
echo "  mergen shell    -> open interactive mergen> shell"
echo "  mergen help     -> list commands"
