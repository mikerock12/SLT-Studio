[CmdletBinding()]
param(
    [switch]$Json
)

$ErrorActionPreference = "Stop"
$Root = (Split-Path -Parent $PSScriptRoot)
$AihubExe = "$Root\.venv\Scripts\aihub.exe"

if (-not (Test-Path $AihubExe)) {
    throw "AI Hub ainda não inicializado. Execute .\bootstrap.ps1 primeiro."
}

if ($Json) {
    & $AihubExe doctor --json
} else {
    & $AihubExe doctor
}
