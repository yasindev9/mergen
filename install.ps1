# One-command Windows installer for mergen (uses uv global editable tool install).
# Author: Yasin Durak | https://github.com/yasindev9/mergen
$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "uv bulunamadi. Once yukleyin: https://docs.astral.sh/uv/getting-started/installation/"
    exit 1
}

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "mergen kuruluyor ($RepoRoot)..." -ForegroundColor Cyan

uv tool install --force --editable "${RepoRoot}[parse-html,parse-pdf,parse-xlsx,parse-ocr,ml]"
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

uv tool update-shell | Out-Null

Write-Host ""
Write-Host "Kurulum tamamlandi! (Yasin Durak · github.com/yasindev9/mergen)" -ForegroundColor Green
Write-Host "EVDS3 verisi icin repo kokunde .env.example dosyasini .env olarak kopyalayip anahtarinizi yazabilirsiniz."
Write-Host "Yeni bir terminal acip herhangi bir klasorde su komutlari yazabilirsiniz:"
Write-Host "  mergen          -> etkilesimli konsolu acar (mergen>)"
Write-Host "  mergen shell    -> etkilesimli konsolu acar"
Write-Host "  mergen help     -> komut listesini gosterir"
