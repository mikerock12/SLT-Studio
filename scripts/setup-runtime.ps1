# Instalação isolada, sem alterar Python, PATH ou perfis globais.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$env:AIHUB_ROOT = $Root
$env:UV_HTTP_TIMEOUT = "180"
$env:UV_HTTP_RETRIES = "3"
$env:UV_CACHE_DIR = "$Root\cache\uv"
$env:UV_TOOL_DIR = "$Root\tools\uv-tools"
$env:UV_TOOL_BIN_DIR = "$Root\tools\bin"
$env:UV_PYTHON_DOWNLOADS = "never"
$env:UV_LINK_MODE = "copy"
$env:UV_PROJECT_ENVIRONMENT = "$Root\.venv"
$env:TEMP = "$Root\state\tmp"
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
$uv = "$Root\tools\bin\uv.exe"

function Invoke-StudioSetupStep([string]$Name, [string]$Program, [string]$Arguments) {
    $log = "$Root\state\setup.log"
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $Program
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $Root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardError = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardInput = $true
    for ($attempt=1; $attempt -le 2; $attempt++) {
        $process = [System.Diagnostics.Process]::Start($info)
        $process.StandardInput.Close()
        $errors = $process.StandardError.ReadToEndAsync()
        $output = $process.StandardOutput.ReadToEndAsync()
        $process.WaitForExit()
        $result = $process.ExitCode
        $errorText = $errors.Result
        $process.Dispose()
        "$Name ($attempt) exit $result" | Add-Content -LiteralPath $log
        if ($result -eq 0) { return }
        # No setup, guarde somente diagnósticos de instalação sem URLs ou credenciais.
        $errorText -split "\r?\n" | Where-Object {$_ -match 'error|failed|caused by|denied|timeout' -and $_ -notmatch 'https?://|token|password|secret|authorization|@'} |
            Select-Object -First 8 | Add-Content -LiteralPath $log
        Start-Sleep -Seconds 2
    }
    throw "Falha na etapa $Name (código $result)"
}

trap {
    "Falha na linha $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.GetType().Name)" | Add-Content -LiteralPath "$Root\state\setup.log"
    exit 1
}
Invoke-StudioSetupStep "Studio" $uv 'sync --frozen --no-dev --python .\tools\python\python.exe'
if (-not (Test-Path "$Root\tools\bin\colab.exe")) {
    Invoke-StudioSetupStep "Colab" $uv 'tool install google-colab-cli==0.8.1 --python .\tools\python\python.exe'
}
if (-not (Test-Path "$Root\.venv\Scripts\SmellsLikeTech-AIHub.exe")) { exit 3 }
Invoke-StudioSetupStep "Import" "$Root\.venv\Scripts\python.exe" '-c "from aihub.settings import load_settings; from aihub.desktop import main; import webview; s=load_settings(init_local_configs=True); assert s.storage.state_dir.parent == s.root_dir and s.models"'
exit 0
