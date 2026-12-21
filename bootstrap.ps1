[CmdletBinding()]
param(
    [switch]$SkipColabCli
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot

Write-Host "=== Smells Like Tech AI Hub — Bootstrap (Armazenamento em D:) ===" -ForegroundColor Cyan

# 1. Verificação obrigatória de espaço em C: e D:
foreach ($driveName in @("C", "D")) {
    $drv = Get-PSDrive -Name $driveName -PSProvider FileSystem -ErrorAction SilentlyContinue
    if (-not $drv) {
        throw "Unidade ${driveName}: não encontrada."
    }
    $freeGB = [math]::Round($drv.Free / 1GB, 2)
    $usedGB = [math]::Round($drv.Used / 1GB, 2)
    Write-Host ("Disco {0}: Livre = {1} GB | Usado = {2} GB" -f $driveName, $freeGB, $usedGB)
    if ($driveName -eq "D" -and $freeGB -lt 10) {
        throw "Espaço livre insuficiente no disco D: ($freeGB GB)."
    }
}

# 2. Criação de toda a hierarquia local em D:\SLT-Studio
$Dirs = @(
    "$Root\tools\bin",
    "$Root\tools\uv-tools",
    "$Root\tools\python",
    "$Root\tools\npm-global",
    "$Root\tools\vscode-extensions",
    "$Root\cache\uv",
    "$Root\cache\pip",
    "$Root\cache\npm",
    "$Root\cache\huggingface",
    "$Root\models\ollama",
    "$Root\state\db",
    "$Root\state\logs",
    "$Root\state\leases",
    "$Root\state\colab",
    "$Root\state\ssh",
    "$Root\state\tmp",
    "$Root\state\agents",
    "$Root\reports"
)
foreach ($d in $Dirs) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

# 3. Variáveis de ambiente direcionando caches, modelos e temporários para D:
$env:AIHUB_ROOT = $Root
$env:TEMP = "$Root\state\tmp"
$env:TMP = "$Root\state\tmp"
$env:OLLAMA_MODELS = "$Root\models\ollama"
$env:HF_HOME = "$Root\cache\huggingface"
$env:HUGGINGFACE_HUB_CACHE = "$Root\cache\huggingface\hub"
$env:UV_CACHE_DIR = "$Root\cache\uv"
$env:UV_TOOL_DIR = "$Root\tools\uv-tools"
$env:UV_TOOL_BIN_DIR = "$Root\tools\bin"
$env:UV_PYTHON_INSTALL_DIR = "$Root\tools\python"
$env:PIP_CACHE_DIR = "$Root\cache\pip"
$env:NPM_CONFIG_CACHE = "$Root\cache\npm"
$env:NPM_CONFIG_PREFIX = "$Root\tools\npm-global"
$env:PATH = "$Root\tools\bin;$Root\tools\npm-global;$Root\.venv\Scripts;$env:PATH"

# 4. Copia configurações iniciais sem sobrescrever arquivos existentes do usuário
if (-not (Test-Path "$Root\config\settings.toml")) {
    Copy-Item "$Root\config\settings.example.toml" "$Root\config\settings.toml"
    Write-Host "Criado config\settings.toml a partir do template."
}
if (-not (Test-Path "$Root\config\budget.toml")) {
    Copy-Item "$Root\config\budget.example.toml" "$Root\config\budget.toml"
    Write-Host "Criado config\budget.toml a partir do template."
}

# 5. Reutiliza Python existente para ambiente virtual e uv
$PyExe = $null
foreach ($candidate in @(
    "$env:USERPROFILE\.local\bin\python3.11.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe",
    "python"
)) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd) {
        $PyExe = $cmd.Source
        break
    }
}
if (-not $PyExe) {
    throw "Python 3.11+ não encontrado no host."
}
Write-Host "Reutilizando Python existente: $PyExe"

if (-not (Test-Path "$Root\tools\bin\uv.exe")) {
    if (-not (Test-Path "$Root\.venv\Scripts\python.exe")) {
        & $PyExe -m venv "$Root\.venv"
    }
    & "$Root\.venv\Scripts\python.exe" -m pip install --upgrade pip uv --cache-dir "$Root\cache\pip"
    Copy-Item "$Root\.venv\Scripts\uv.exe" "$Root\tools\bin\uv.exe" -Force
    Copy-Item "$Root\.venv\Scripts\uvx.exe" "$Root\tools\bin\uvx.exe" -Force
}

# 6. Sincroniza dependências travadas (uv.lock) em D:\SLT-Studio\.venv
Push-Location $Root
try {
    & "$Root\tools\bin\uv.exe" sync --frozen --python $PyExe
} finally {
    Pop-Location
}

# 7. Verifica / instala google-colab-cli em D:\SLT-Studio\tools\bin
if (-not $SkipColabCli) {
    if (Test-Path "$Root\tools\bin\colab.exe") {
        $ver = & "$Root\tools\bin\colab.exe" version
        Write-Host "google-colab-cli já instalado em D:: $ver" -ForegroundColor Green
    } else {
        $Py314 = "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"
        if (Test-Path $Py314) {
            & "$Root\tools\bin\uv.exe" tool install google-colab-cli --python $Py314
        } else {
            & "$Root\tools\bin\uv.exe" tool install google-colab-cli --python 3.12
        }
    }
}

# Entrada GUI padrão de Python e atalho com identidade própria.
& "$Root\scripts\create-shortcut.ps1"
Write-Host "Bootstrap concluído com sucesso em $Root!" -ForegroundColor Green
