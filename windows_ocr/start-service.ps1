<#
Start the OCR service (PowerShell).

Usage: run this file, or double-click start-service.cmd in the same folder.

NOTE: this script is deliberately ASCII-only. Windows PowerShell 5.1 decodes
scripts without a BOM using the system ANSI code page, so UTF-8 Chinese text in
a .ps1 shows up as mojibake. The Chinese docs live in README.md instead.

Token resolution order:
  1. $env:COMPS_OCR_TOKEN already set in this session
  2. COMPS_OCR_TOKEN=... in a .env file next to this script (gitignored)
  3. neither -> the service accepts unauthenticated requests (a warning is shown)
#>

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Host "[ERROR] Virtualenv not found: $python" -ForegroundColor Red
    Write-Host "        Create .venv and install deps first (README section 1)." -ForegroundColor Red
    exit 1
}

# Token: env var first, then a .env file next to this script.
if (-not $env:COMPS_OCR_TOKEN) {
    $envFile = Join-Path $PSScriptRoot ".env"
    if (Test-Path $envFile) {
        Get-Content -LiteralPath $envFile | ForEach-Object {
            if ($_ -match '^\s*COMPS_OCR_TOKEN\s*=\s*(.+?)\s*$') {
                $env:COMPS_OCR_TOKEN = $Matches[1].Trim('"').Trim("'")
            }
        }
    }
}
if (-not $env:COMPS_OCR_TOKEN) {
    Write-Host "[WARN] COMPS_OCR_TOKEN is not set - anyone who can reach port 8766" -ForegroundColor Yellow
    Write-Host "       can submit files without authentication." -ForegroundColor Yellow
}

# Trim sub-modules: formula / chart / seal recognition are useless for financial
# documents and cost both VRAM and time. Defaulted only when not already set;
# set COMPS_OCR_DISABLE=off to keep everything on (unknown names are ignored).
if (-not $env:COMPS_OCR_DISABLE) { $env:COMPS_OCR_DISABLE = "formula,chart,seal" }

Write-Host "cwd      : $PSScriptRoot"
Write-Host "listening: 0.0.0.0:8766"
Write-Host "disabled : $env:COMPS_OCR_DISABLE  (COMPS_OCR_DISABLE=off keeps all on)"
Write-Host "note     : first start loads models into VRAM (tens of seconds);"
Write-Host "           closing this window stops the service."
Write-Host ""

& $python -m uvicorn app.main:app --host 0.0.0.0 --port 8766
