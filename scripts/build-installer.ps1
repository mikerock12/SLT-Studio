[CmdletBinding()]
param([string]$ISCC = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    if (-not (Test-Path $ISCC)) { $ISCC = (Get-Command ISCC.exe).Source }
    $stage = Join-Path $Root "build\stage"
    if (Test-Path $stage) {
        $resolved = (Resolve-Path -LiteralPath $stage).Path
        if ($resolved -ne "$Root\build\stage" -or (Get-Item $stage).LinkType -or (Get-Item "$Root\build").LinkType) { throw "Destino inválido" }
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
    New-Item -ItemType Directory -Force "$stage\tools\bin" | Out-Null
    # Somente arquivos rastreados e o gerenciador uv.
    $files = git ls-files -- src config colab scripts tests/fixtures/sample_workspace README.md pyproject.toml uv.lock start-hub.ps1 stop-hub.ps1
    if ($LASTEXITCODE -or -not $files) { throw "Falha ao listar arquivos" }
    foreach ($file in $files) {
        $dest = Join-Path $stage $file
        New-Item -ItemType Directory -Force (Split-Path -Parent $dest) | Out-Null
        Copy-Item -LiteralPath $file -Destination $dest
    }
    Copy-Item .\tools\bin\uv.exe "$stage\tools\bin"
    $archive = "$Root\build\python312.tar.gz"
    $url = 'https://releases.astral.sh/github/python-build-standalone/releases/download/20261211/cpython-3.12.16%2B20261211-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
    if (-not (Test-Path $archive)) { Invoke-WebRequest -Uri $url -OutFile $archive }
    $sha = '7e10570ab4d0c7b21560f86ddf8b2214f4192a9ec4428c57b8250adab68755cd'
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $sha) { throw "SHA-256 do Python incorreto" }
    & "$env:WINDIR\System32\tar.exe" -xf $archive -C "$stage\tools"
    if ($LASTEXITCODE -or -not (Test-Path "$stage\tools\python\python.exe")) { throw "Falha ao extrair Python" }
    & $ISCC /Qp .\scripts\Studio.iss
    if ($LASTEXITCODE) { throw "Compilação do instalador falhou" }
} finally { Pop-Location }
