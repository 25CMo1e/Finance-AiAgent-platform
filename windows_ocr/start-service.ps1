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
            # \ufeff tolerates a BOM, which Notepad and PS -Encoding utf8 both add.
            if ($_ -match '^\s*\ufeff?COMPS_OCR_TOKEN\s*=\s*(.+?)\s*$') {
                $env:COMPS_OCR_TOKEN = $Matches[1].Trim('"').Trim("'")
            }
        }
    }
}
if (-not $env:COMPS_OCR_TOKEN) {
    # Ask once and remember it, but only when a human is at the console. A
    # prompt under NSSM / Task Scheduler would hang forever with no stdin.
    $interactive = $false
    try { $interactive = -not [Console]::IsInputRedirected } catch { $interactive = $false }
    if ($interactive) {
        Write-Host "[?] No COMPS_OCR_TOKEN found." -ForegroundColor Cyan
        Write-Host "    Paste a token to require auth, or press Enter to run WITHOUT it." -ForegroundColor Cyan
        Write-Host "    Use ASCII letters/digits. It MUST match the Mac's COMPS_OCR_TOKEN," -ForegroundColor Cyan
        Write-Host "    otherwise the Mac will start getting 401." -ForegroundColor Cyan
        $typed = Read-Host "Token"
        if ($typed) {
            $env:COMPS_OCR_TOKEN = $typed.Trim()
            $envFile = Join-Path $PSScriptRoot ".env"
            try {
                Add-Content -LiteralPath $envFile -Value ("COMPS_OCR_TOKEN=" + $env:COMPS_OCR_TOKEN) -Encoding ascii
                Write-Host "[OK] Saved to $envFile (gitignored) - you won't be asked again." -ForegroundColor Green
            } catch {
                Write-Host "[WARN] Could not write .env: $($_.Exception.Message)" -ForegroundColor Yellow
            }
        }
    }
}
if (-not $env:COMPS_OCR_TOKEN) {
    Write-Host "[WARN] Running WITHOUT authentication - anyone who can reach port 8766" -ForegroundColor Yellow
    Write-Host "       can submit files. Set COMPS_OCR_TOKEN to require it." -ForegroundColor Yellow
}

# Trim sub-modules: formula / chart / seal recognition are useless for financial
# documents and cost both VRAM and time. Defaulted only when not already set;
# set COMPS_OCR_DISABLE=off to keep everything on (unknown names are ignored).
if (-not $env:COMPS_OCR_DISABLE) { $env:COMPS_OCR_DISABLE = "formula,chart,seal" }

Write-Host "cwd      : $PSScriptRoot"
Write-Host "listening: 0.0.0.0:8766"
if ($env:COMPS_OCR_TOKEN) {
    Write-Host "token    : set ($($env:COMPS_OCR_TOKEN.Length) chars)" -ForegroundColor Green
} else {
    Write-Host "token    : NOT SET - the service will not authenticate callers" -ForegroundColor Yellow
}
Write-Host "disabled : $env:COMPS_OCR_DISABLE  (COMPS_OCR_DISABLE=off keeps all on)"
Write-Host "note     : first start loads models into VRAM (tens of seconds);"
Write-Host "           closing this window stops the service."
Write-Host ""

& $python -m uvicorn app.main:app --host 0.0.0.0 --port 8766
