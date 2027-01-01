# One-command Windows installer for mergen (uses uv global editable tool install).
# Author: Yasin Durak | https://github.com/yasindev9/mergen
$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "uv not found. Install it first: https://docs.astral.sh/uv/getting-started/installation/"
    exit 1
}

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "Installing mergen from $RepoRoot..." -ForegroundColor Cyan

uv tool install --force --editable "${RepoRoot}[parse-html,parse-pdf,parse-xlsx,parse-ocr,ml]"
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

uv tool update-shell | Out-Null

Write-Host ""
Write-Host "Done! (Yasin Durak · github.com/yasindev9/mergen)" -ForegroundColor Green
Write-Host "For EVDS3 series, copy .env.example to .env at the repo root and set TCMB_EVDS_API_KEY."
Write-Host "Open a new terminal and run from any directory:"
Write-Host "  mergen          -> open interactive mergen> shell"
Write-Host "  mergen shell    -> open interactive mergen> shell"
Write-Host "  mergen help     -> list commands"
