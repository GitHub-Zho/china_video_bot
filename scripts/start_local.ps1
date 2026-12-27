# Native Windows entry point. No WSL, virtual machine or system changes.
param(
    [ValidateSet('workspace','legacy')][string]$Mode = 'workspace',
    [switch]$CheckOnly,
    [Parameter(ValueFromRemainingArguments=$true)][string[]]$AppArguments
)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $Python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        Write-Error 'Project Python environment missing. Create it with: py -3.12 -m venv .venv; then .\.venv\Scripts\python.exe -m pip install -r requirements.txt'
    }
    & $Python scripts/check_environment.py --mode $Mode
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($CheckOnly) { exit 0 }
    $Module = if ($Mode -eq 'workspace') { 'workspace.app' } else { 'launcher.app' }
    & $Python -m $Module @AppArguments
    exit $LASTEXITCODE
} finally { Pop-Location }
