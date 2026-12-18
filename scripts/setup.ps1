[CmdletBinding()]
param(
    [string]$PythonCommand = 'python',
    [string]$Wheelhouse,
    [switch]$SystemSitePackages,
    [switch]$Start,
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $projectRoot '.venv'
$envPython = Join-Path $envPath 'Scripts/python.exe'

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code $LASTEXITCODE. $Executable $($Arguments -join ' ')"
    }
}

if ($Wheelhouse) {
    $Wheelhouse = (Resolve-Path -LiteralPath $Wheelhouse).Path
    if (-not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) {
        throw 'Pass a directory containing Python wheel files to -Wheelhouse.'
    }
}

Push-Location -LiteralPath $projectRoot
try {
    if (-not (Test-Path -LiteralPath $envPython -PathType Leaf)) {
        if (-not (Get-Command $PythonCommand -ErrorAction SilentlyContinue)) {
            throw 'Install Python 3.10 or newer and make it available on PATH, or pass its path to -PythonCommand.'
        }
        Invoke-Checked $PythonCommand @('-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)')
        $venvArguments = @('-m', 'venv')
        if ($SystemSitePackages) { $venvArguments += '--system-site-packages' }
        Invoke-Checked $PythonCommand ($venvArguments + $envPath)
    }

    $bundledWheels = Join-Path $projectRoot 'wheels'
    if (-not $Wheelhouse -and (Test-Path -LiteralPath $bundledWheels -PathType Container)) {
        & $envPython -c 'import platform,struct,sys; sys.exit(0 if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 10) and sys.platform == "win32" and struct.calcsize("P") == 8 and platform.machine().lower() in {"amd64", "x86_64"} else 1)'
        if ($LASTEXITCODE -eq 0) { $Wheelhouse = $bundledWheels }
    }

    $pipArguments = @('-m', 'pip', '--disable-pip-version-check', 'install', '-r', 'requirements.txt')
    if ($Wheelhouse) { $pipArguments += @('--no-index', '--find-links', $Wheelhouse) }
    Invoke-Checked $envPython $pipArguments

    if (-not (Test-Path -LiteralPath '.env')) {
        Copy-Item -LiteralPath '.env.example' -Destination '.env'
    }
    Invoke-Checked $envPython @('-m', 'scripts.boot_demo')
    if ($Start) {
        & (Join-Path $PSScriptRoot 'start.ps1') -Port $Port
    } else {
        Write-Host 'Setup complete. Run .\scripts\start.ps1 to launch the invoice inbox.'
    }
} finally {
    Pop-Location
}

