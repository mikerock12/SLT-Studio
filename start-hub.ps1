[CmdletBinding()]
param(
    [switch]$Desktop,
    [switch]$Background,
    [switch]$NoGateway
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot

$env:AIHUB_ROOT = $Root
$env:TEMP = "$Root\state\tmp"
$env:TMP = "$Root\state\tmp"
$env:OLLAMA_MODELS = "$Root\models\ollama"
$env:HF_HOME = "$Root\cache\huggingface"
$env:UV_CACHE_DIR = "$Root\cache\uv"
$env:UV_TOOL_DIR = "$Root\tools\uv-tools"
$env:UV_TOOL_BIN_DIR = "$Root\tools\bin"
$env:NPM_CONFIG_CACHE = "$Root\cache\npm"
$env:NPM_CONFIG_PREFIX = "$Root\tools\npm-global"
$env:PATH = "$Root\tools\bin;$Root\tools\npm-global;$Root\.venv\Scripts;$env:PATH"

$AihubExe = "$Root\.venv\Scripts\aihub.exe"
if (-not (Test-Path $AihubExe)) {
    throw "Executável $AihubExe não encontrado. Execute .\bootstrap.ps1 primeiro."
}

if ($Desktop) {
    if (Test-Path "$Root\.venv\Scripts\SmellsLikeTech-AIHub.exe") {
        Start-Process "$Root\.venv\Scripts\SmellsLikeTech-AIHub.exe"
        Write-Host "Smells Like Tech AI Hub Studio (Desktop) aberto!" -ForegroundColor Green
    } else {
        & $AihubExe desktop
    }
    exit 0
}

$ArgsList = @("dashboard")
if ($NoGateway) {
    $ArgsList += "--no-gateway"
}

if ($Background) {
    $OutLog = "$Root\state\logs\dashboard-stdout.log"
    $ErrLog = "$Root\state\logs\dashboard-stderr.log"
    $proc = Start-Process -FilePath $AihubExe -ArgumentList $ArgsList -WorkingDirectory $Root -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -PassThru -WindowStyle Hidden
    Write-Host "AI Hub iniciado em background (PID: $($proc.Id)) — Painel: http://127.0.0.1:8765 | Gateway: http://127.0.0.1:11435/v1" -ForegroundColor Green
} else {
    & $AihubExe @ArgsList
}
