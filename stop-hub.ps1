[CmdletBinding()]
param(
    [switch]$KeepColabSession
)

$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
$AihubExe = "$Root\.venv\Scripts\aihub.exe"

if (-not $KeepColabSession -and (Test-Path $AihubExe)) {
    Write-Host "Verificando e encerrando sessões gerenciadas do Google Colab..." -ForegroundColor Yellow
    & $AihubExe session stop
}

$PidFile = "$Root\state\hub.pid"
if (Test-Path $PidFile) {
    $TargetPid = (Get-Content $PidFile -Raw).Trim()
    if ($TargetPid -match "^\d+$") {
        $proc = Get-Process -Id ([int]$TargetPid) -ErrorAction SilentlyContinue
        if ($proc) {
            Stop-Process -Id ([int]$TargetPid) -Force
            Write-Host "Servidor local AI Hub (PID $TargetPid) encerrado." -ForegroundColor Green
        }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "Nenhum arquivo state\hub.pid ativo encontrado."
}
