[CmdletBinding()]
param([string]$Uv = "uv", [string]$Python = "3.12")
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true
$env:AIHUB_ROOT = Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8 = "1"
Set-Location -LiteralPath $env:AIHUB_ROOT
$env:UV_PROJECT_ENVIRONMENT = "$PWD\build\ci-env"
$env:UV_CACHE_DIR = "$PWD\cache\uv"
$env:UV_HTTP_TIMEOUT = "180"
$env:TEMP = "$PWD\build\ci-temp"
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Force $env:TEMP | Out-Null
& $Uv sync --frozen --python $Python
node --check src/aihub/web/app.js
node --check android/assets/app.js
node --test tests/catalog.test.cjs tests/app_boot.test.cjs tests/shared.test.cjs
& "$env:UV_PROJECT_ENVIRONMENT\Scripts\python.exe" -m pytest -p no:cacheprovider --basetemp "$env:TEMP\run-$([guid]::NewGuid().ToString('N'))"
if (-not (Test-Path "$env:UV_PROJECT_ENVIRONMENT\Scripts\SmellsLikeTech-AIHub.exe")) { throw "Ponto de entrada do Studio ausente" }
