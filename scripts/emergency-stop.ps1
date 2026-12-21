[CmdletBinding()]
param(
    [string]$SessionName = "",
    [switch]$ForceAllHubLeases
)

$ErrorActionPreference = "Continue"
$Root = (Split-Path -Parent $PSScriptRoot)
$ColabBin = "$Root\tools\bin\colab.exe"
$SessionsCfg = "$Root\state\colab\sessions.json"
$LeasesDir = "$Root\state\leases"

Write-Host "=== PARADA DE EMERGÊNCIA — SMELLS LIKE TECH AI HUB ===" -ForegroundColor Red
Write-Host "Esta rotina funciona mesmo sem o servidor Python/painel local e encerra SOMENTE sessões do AI Hub (slt-aihub-*)."

if (-not (Test-Path $ColabBin)) {
    Write-Warning "Binário $ColabBin não encontrado!"
} else {
    Write-Host "`n1. Consultando sessões ativas no servidor (`colab sessions`)..." -ForegroundColor Yellow
    $rawSessions = "" | & $ColabBin --config $SessionsCfg sessions 2>&1
    $rawSessions | ForEach-Object { Write-Host "   $_" }

    $Targets = New-Object System.Collections.Generic.HashSet[string]
    if ($SessionName) {
        if (-not $SessionName.StartsWith("slt-aihub-")) {
            Write-Error "Segurança: recusado encerrar '$SessionName' pois não possui prefixo 'slt-aihub-'."
            exit 1
        }
        [void]$Targets.Add($SessionName)
    } else {
        # Coleta sessões slt-aihub-* listadas pelo CLI
        foreach ($line in $rawSessions) {
            if ($line -match "^\[(slt-aihub-[^\]]+)\]\s+(\S+)") {
                [void]$Targets.Add($Matches[1])
            }
        }
        # Coleta também leases locais não encerrados (nome ou endpoint gravado pelo Hub)
        if (Test-Path $LeasesDir) {
            Get-ChildItem -Path $LeasesDir -Filter "*.lease.json" | ForEach-Object {
                try {
                    $doc = Get-Content $_.FullName -Raw | ConvertFrom-Json
                    if ($doc.owner -eq "slt-aihub" -and $doc.status -in @("leased", "active", "stopping", "unknown")) {
                        if ($doc.session_name) { [void]$Targets.Add([string]$doc.session_name) }
                        if ($ForceAllHubLeases -and $doc.endpoint) { [void]$Targets.Add([string]$doc.endpoint) }
                    }
                } catch {}
            }
        }
    }

    if ($Targets.Count -eq 0) {
        Write-Host "`nNenhuma sessão ativa do AI Hub (slt-aihub-*) encontrada." -ForegroundColor Green
    } else {
        foreach ($t in $Targets) {
            Write-Host "`nEncerrando sessão do Hub: $t ..." -ForegroundColor Yellow
            "" | & $ColabBin --config $SessionsCfg stop -s $t
        }
        Write-Host "`n2. Revalidando `colab sessions` e `colab usage` após parada..." -ForegroundColor Cyan
        "" | & $ColabBin --config $SessionsCfg sessions
        "" | & $ColabBin --config $SessionsCfg usage
    }
}

Write-Host "`n=== PROCEDIMENTO MANUAL DE CONTINGÊNCIA NO NAVEGADOR ===" -ForegroundColor Yellow
Write-Host "Caso a internet ou o CLI falhem e o estado permaneça desconhecido:"
Write-Host "  1. Abra https://colab.research.google.com/ no Google Chrome autenticado."
Write-Host "  2. No menu superior, clique em 'Ambiente de execução' (Runtime) -> 'Gerenciar sessões' (Manage sessions)."
Write-Host "  3. Localize qualquer runtime ativo indesejado e clique em 'Encerrar' (Terminate) / 'Desconectar e excluir ambiente de execução'."
Write-Host "  4. Confirme que não há mais runtimes listados consumindo CCUs."
