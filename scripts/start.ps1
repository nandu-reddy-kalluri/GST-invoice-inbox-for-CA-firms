[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$envPython = Join-Path $projectRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $envPython -PathType Leaf)) {
    throw 'Run scripts\setup.ps1 before starting the invoice inbox.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $envPython -m scripts.boot_demo --check-staff
    if ($LASTEXITCODE -ne 0) {
        throw 'The configured database is not ready for staff sign-in.'
    }
    Write-Host "Invoice Inbox address: http://127.0.0.1:$Port/"
    & $envPython -m uvicorn app.main:app --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) {
        throw "The server exited with code $LASTEXITCODE."
    }
} finally {
    Pop-Location
}

