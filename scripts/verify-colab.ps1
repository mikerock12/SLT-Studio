[CmdletBinding()]
param(
    [switch]$OpenBrowser,
    [switch]$InteractiveLogin
)

$ErrorActionPreference = "Continue"
$Root = (Split-Path -Parent $PSScriptRoot)
$ColabBin = "$Root\tools\bin\colab.exe"
$SessionsCfg = "$Root\state\colab\sessions.json"

if (-not (Test-Path $ColabBin)) {
    Write-Error "colab.exe não encontrado em $ColabBin. Execute .\bootstrap.ps1."
    exit 1
}

Write-Host "=== Verificação Google Colab (Sem Alocar GPU) ===" -ForegroundColor Cyan
& $ColabBin version

if ($OpenBrowser) {
    Write-Host "Abrindo páginas oficiais no navegador padrão (Chrome autenticado)..." -ForegroundColor Yellow
    Start-Process "https://one.google.com/"
    Start-Process "https://colab.research.google.com/"
}

if ($InteractiveLogin) {
    Write-Host "`nIniciando consulta não faturável `colab usage` com fluxo OAuth2 oficial..." -ForegroundColor Cyan
    Write-Host "1. Abra a URL exibida abaixo no seu Google Chrome já autenticado na conta Google AI Pro."
    Write-Host "2. Autorize o acesso e cole o código gerado de volta neste terminal.`n"
    & $ColabBin --config $SessionsCfg usage
    & $ColabBin --config $SessionsCfg sessions
    exit $LASTEXITCODE
}

Write-Host "`nConsultando `colab usage` e `colab sessions` (somente leitura)..."
$usageOut = "" | & $ColabBin --config $SessionsCfg usage 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Host "Autenticação OAuth2 interativa necessária no terminal humano:" -ForegroundColor Yellow
    Write-Host "Execute: pwsh -File D:\SLT-Studio\scripts\verify-colab.ps1 -OpenBrowser -InteractiveLogin" -ForegroundColor Green
    exit 2
}

$usageOut | ForEach-Object { Write-Host $_ }
"" | & $ColabBin --config $SessionsCfg sessions
