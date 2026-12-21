$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Exe = "$Root\.venv\Scripts\SmellsLikeTech-AIHub.exe"
if (-not (Test-Path $Exe)) { throw "Entrada gráfica ausente em $Exe" }
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut("$Root\SmellsLikeTech-AIHub.lnk")
$shortcut.TargetPath = $Exe
$shortcut.IconLocation = "$Root\scripts\studio.ico,0"
$shortcut.WorkingDirectory = $Root
$shortcut.Save()
