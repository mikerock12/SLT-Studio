[CmdletBinding()]
param(
    [switch]$IncludeP1,
    [switch]$IncludeCline
)

$ErrorActionPreference = "Stop"
$Root = (Split-Path -Parent $PSScriptRoot)

$env:AIHUB_ROOT = $Root
$env:TEMP = "$Root\state\tmp"
$env:TMP = "$Root\state\tmp"
$env:UV_CACHE_DIR = "$Root\cache\uv"
$env:UV_TOOL_DIR = "$Root\tools\uv-tools"
$env:UV_TOOL_BIN_DIR = "$Root\tools\bin"
$env:UV_PYTHON_INSTALL_DIR = "$Root\tools\python"
$env:PIP_CACHE_DIR = "$Root\cache\pip"
$env:NPM_CONFIG_CACHE = "$Root\cache\npm"
$env:NPM_CONFIG_PREFIX = "$Root\tools\npm-global"
$env:PATH = "$Root\tools\bin;$Root\tools\npm-global;$env:PATH"

Write-Host "=== Instalação Incremental de Agentes em D:\SLT-Studio ===" -ForegroundColor Cyan

# P0.1: OpenCode (via npm prefix isolado em D:\SLT-Studio\tools\npm-global)
$OpenCodeCmd = "$Root\tools\npm-global\opencode.cmd"
$ExistingOpenCode = Get-Command opencode -ErrorAction SilentlyContinue
if (Test-Path $OpenCodeCmd) {
    Write-Host "[P0] OpenCode já instalado em D:: $(& $OpenCodeCmd --version)" -ForegroundColor Green
} elseif ($ExistingOpenCode) {
    Write-Host "[P0] OpenCode existente detectado e reutilizado: $($ExistingOpenCode.Source)" -ForegroundColor Green
} else {
    Write-Host "[P0] Instalando opencode-ai em $Root\tools\npm-global ..." -ForegroundColor Yellow
    & "C:\Program Files\nodejs\npm.cmd" install -g opencode-ai --prefix "$Root\tools\npm-global" --cache "$Root\cache\npm" --no-audit --no-fund
    if (Test-Path $OpenCodeCmd) {
        Write-Host "[P0] OpenCode instalado com sucesso: $(& $OpenCodeCmd --version)" -ForegroundColor Green
    }
}

# P0.2: Codex CLI (preservar instalação global existente intacta)
$ExistingCodex = Get-Command codex -ErrorAction SilentlyContinue
if ($ExistingCodex) {
    Write-Host "[P0] Codex CLI existente preservado intacto: $($ExistingCodex.Source) ($(& $ExistingCodex.Source --version))" -ForegroundColor Green
} else {
    Write-Host "[P0] Codex CLI não encontrado globalmente; instalando @openai/codex em D:\SLT-Studio\tools\npm-global..." -ForegroundColor Yellow
    & "C:\Program Files\nodejs\npm.cmd" install -g @openai/codex --prefix "$Root\tools\npm-global" --cache "$Root\cache\npm"
}

if ($IncludeP1) {
    # P1.1: Aider (via uv tool isolado em D:\SLT-Studio\tools com Python 3.11/3.12)
    $AiderExe = "$Root\tools\bin\aider.exe"
    if (Test-Path $AiderExe) {
        Write-Host "[P1] Aider já instalado em D:: $(& $AiderExe --version)" -ForegroundColor Green
    } else {
        Write-Host "[P1] Instalando aider-chat em $Root\tools\uv-tools ..." -ForegroundColor Yellow
        $Py311 = "$env:USERPROFILE\.local\bin\python3.11.exe"
        if (Test-Path $Py311) {
            & "$Root\tools\bin\uv.exe" tool install aider-chat --python $Py311
        } else {
            & "$Root\tools\bin\uv.exe" tool install aider-chat --python 3.12
        }
    }

    # P1.2: Goose CLI oficial Windows release em D:\SLT-Studio\tools\goose
    $GooseDir = "$Root\tools\goose"
    $GooseExe = "$GooseDir\goose.exe"
    if (Test-Path $GooseExe) {
        Write-Host "[P1] Goose já instalado em D:: $GooseExe" -ForegroundColor Green
    } else {
        Write-Host "[P1] Baixando release oficial Windows do Goose (aaif-goose/goose) em $GooseDir ..." -ForegroundColor Yellow
        New-Item -ItemType Directory -Force -Path $GooseDir | Out-Null
        $ZipPath = "$Root\state\tmp\goose-windows.zip"
        try {
            Invoke-WebRequest -Uri "https://github.com/aaif-goose/goose/releases/latest/download/goose-x86_64-pc-windows-msvc.zip" -UseBasicParsing -OutFile $ZipPath
            Expand-Archive -Path $ZipPath -DestinationPath $GooseDir -Force
            $FoundGoose = Get-ChildItem -Path $GooseDir -Recurse -Filter "goose.exe" | Select-Object -First 1
            if ($FoundGoose -and ($FoundGoose.FullName -ne $GooseExe)) {
                Copy-Item $FoundGoose.FullName $GooseExe -Force
            }
            Write-Host "[P1] Goose extraído em $GooseDir" -ForegroundColor Green
        } catch {
            Write-Warning "[P1] Não foi possível baixar asset binário Windows direto do Goose ($($_.Exception.Message))."
        }
    }
}

if ($IncludeCline) {
    $CodeCmd = Get-Command code.cmd -ErrorAction SilentlyContinue
    if ($CodeCmd) {
        $ExtDir = "$Root\tools\vscode-extensions"
        Write-Host "[P1] Instalando extensão oficial Cline em diretório isolado $ExtDir ..." -ForegroundColor Yellow
        & $CodeCmd.Source --extensions-dir $ExtDir --install-extension saoudrizwan.claude-dev
    } else {
        Write-Warning "[P1] VS Code (code.cmd) não encontrado para instalar Cline."
    }
}

Write-Host "`nResumo atualizado de agentes:" -ForegroundColor Cyan
& "$Root\.venv\Scripts\aihub.exe" agents list
