<#
.SYNOPSIS
  Gera e assina o APK do SLT Studio com Gradle e o Android SDK.

.DESCRIPTION
  Usa JDK 17, Gradle 8.14.3 e Android SDK local (build-tools 35, platform android-35).
  A chave de assinatura fica em state\android (fora do Git); a senha é gerada na
  primeira execução e guardada cifrada com DPAPI para este usuário do Windows.
  Guarde uma cópia da pasta state\android: sem ela, atualizações do app exigem
  desinstalar a versão anterior.

  Use -AndroidOAuth após registrar o pacote e o SHA-1 da assinatura no Google Cloud.
  O Google Play Services identifica o cliente Android. O JSON do PC nunca entra no APK.
#>
param(
  [string]$Sdk = "",
  [string]$Gradle = "",
  [switch]$AndroidOAuth,
  [switch]$Offline,
  [string]$Out = "",
  # Caderno aberto pelo botão "Usar no Colab sem o PC". Vazio = deduz do remoto "origin" do GitHub.
  [string]$NotebookUrl = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Android = Join-Path $Root "android"

function Find-Sdk {
  $candidates = @($Sdk, $env:ANDROID_HOME, $env:ANDROID_SDK_ROOT, "$env:LOCALAPPDATA\Android\Sdk") | Where-Object { $_ }
  foreach ($c in $candidates) {
    if ((Test-Path "$c\build-tools\35.0.0\lib\d8.jar") -and (Test-Path "$c\platforms\android-35\android.jar")) {
      return @{ Tools = "$c\build-tools\35.0.0"; Root = $c }
    }
  }
  throw "Android SDK com build-tools 35.0.0 e platform android-35 não encontrado. Informe -Sdk."
}

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
  & $Exe @Arguments
  if ($LASTEXITCODE -ne 0) { throw "$([IO.Path]::GetFileName($Exe)) falhou com código $LASTEXITCODE." }
}

$sdkInfo = Find-Sdk
$tools = $sdkInfo.Tools
if (-not $Gradle) {
  $Gradle = (Get-Command gradle -ErrorAction SilentlyContinue).Source
  if (-not $Gradle) {
    $Gradle = Get-ChildItem "$env:USERPROFILE\.gradle\wrapper\dists\gradle-8.14.3-bin" -Filter gradle.bat -Recurse -ErrorAction SilentlyContinue |
      Select-Object -First 1 -ExpandProperty FullName
  }
}
if (-not $Gradle) { throw "Informe -Gradle com o caminho do Gradle 8.14.3." }
$java = (Get-Command java -ErrorAction Stop).Source
$keytool = Join-Path (Split-Path $java) "keytool.exe"

[xml]$manifest = Get-Content (Join-Path $Android "AndroidManifest.xml") -Raw
$ns = "http://schemas.android.com/apk/res/android"
$version = $manifest.manifest.GetAttribute("versionName", $ns)
if (-not $Out) { $Out = Join-Path $Root "dist\SLT-Studio-$version.apk" }

$work = Join-Path $Root "build\apk"
$assets = Join-Path $work "generated"
foreach ($dir in @("$Root\build", $work, $assets)) {
  if ((Test-Path -LiteralPath $dir) -and (Get-Item -LiteralPath $dir).LinkType) { throw "Destino inválido." }
}
$null = New-Item -ItemType Directory -Force $assets
if ((Get-ChildItem -LiteralPath $assets -Force | Where-Object Name -notin 'studio.json', 'shared.js') -or
    (Get-ChildItem "$Android\assets" -Recurse -Force -Filter '*oauth*')) { throw "Arquivos inesperados nos assets." }
if (-not $NotebookUrl) {
  $origin = (& git -C $Root remote get-url origin 2>$null)
  if ($origin -match "github\.com[:/](?<repo>[^/]+/[^/.]+?)(\.git)?$") {
    $branch = (& git -C $Root rev-parse --abbrev-ref HEAD 2>$null)
    if (-not $branch -or $branch -eq "HEAD") { $branch = "master" }
    $NotebookUrl = "https://colab.research.google.com/github/$($Matches.repo)/blob/$branch/colab/mobile.ipynb"
  }
}
if ($NotebookUrl -and -not $NotebookUrl.StartsWith("https://colab.research.google.com/")) {
  throw "O endereço do caderno precisa começar com https://colab.research.google.com/"
}
@{ colab_notebook_url = $NotebookUrl; android_oauth = $AndroidOAuth.IsPresent } |
  ConvertTo-Json | Set-Content -Encoding utf8NoBOM (Join-Path $assets "studio.json")
# Mesmas regras de andamento e de anexos do painel do PC.
Copy-Item -LiteralPath (Join-Path $Root "src\aihub\web\shared.js") -Destination (Join-Path $assets "shared.js") -Force

Write-Host "Compilando o aplicativo Android…"
$oldHome = $env:ANDROID_HOME
try {
  $env:ANDROID_HOME = $sdkInfo.Root
  $flags = @("-p", $Android, "--max-workers=2", "--console=plain", "assembleRelease")
  if ($Offline) { $flags += "--offline" }
  Invoke-Checked $Gradle $flags
} finally { $env:ANDROID_HOME = $oldHome }
$unsigned = @(Get-ChildItem "$Android\build\outputs\apk\release" -Filter "*-unsigned.apk")
if ($unsigned.Count -ne 1) { throw "APK não assinado ausente ou ambíguo." }
Invoke-Checked "$tools\zipalign.exe" @("-f", "-P", "16", "4", $unsigned[0].FullName, "$work\aligned.apk")

Write-Host "Assinando…"
$keyDir = Join-Path $Root "state\android"
$null = New-Item -ItemType Directory -Force $keyDir
$keystore = Join-Path $keyDir "slt-studio-release.jks"
$passFile = Join-Path $keyDir "keystore.pass.dpapi"
if ((Test-Path $keystore) -ne (Test-Path $passFile)) { throw "A chave e a senha local devem ser preservadas juntas." }
if ($AndroidOAuth -and -not (Test-Path $keystore)) { throw "O cliente Android exige a chave já registrada." }
if (-not (Test-Path $passFile)) {
  $bytes = New-Object byte[] 24
  [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
  $plain = [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "A").Replace("/", "B")
  ConvertTo-SecureString $plain -AsPlainText -Force | ConvertFrom-SecureString | Set-Content -Encoding ascii $passFile
}
$secure = Get-Content $passFile | ConvertTo-SecureString
$env:SLT_KS_PASS = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
try {
  if (-not (Test-Path $keystore)) {
    Invoke-Checked $keytool @("-genkeypair", "-keystore", $keystore, "-storetype", "PKCS12", "-alias", "slt-studio",
      "-keyalg", "RSA", "-keysize", "3072", "-validity", "10000", "-storepass:env", "SLT_KS_PASS",
      "-dname", "CN=Smells Like Tech Studio, O=Smells Like Tech, C=BR")
  }
  $null = New-Item -ItemType Directory -Force (Split-Path $Out)
  Invoke-Checked $java @("-jar", "$tools\lib\apksigner.jar", "sign", "--ks", $keystore, "--ks-key-alias", "slt-studio",
    "--ks-pass", "env:SLT_KS_PASS", "--out", $Out, "$work\aligned.apk")
} finally {
  Remove-Item Env:SLT_KS_PASS -ErrorAction SilentlyContinue
}

Write-Host "Verificando assinatura…"
Invoke-Checked $java @("-jar", "$tools\lib\apksigner.jar", "verify", "--min-sdk-version", "29", "--print-certs", $Out)
$hash = (Get-FileHash -Algorithm SHA256 $Out).Hash.ToLower()
Set-Content -Encoding ascii "$Out.sha256" "$hash  $([IO.Path]::GetFileName($Out))"
Write-Host "APK: $Out"
Write-Host "SHA-256: $hash"
