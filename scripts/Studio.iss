[Setup]
AppId=SmellsLikeTech.AIHub.Studio
AppName=Smells Like Tech AI Hub Studio
AppVersion=1.6.1
AppPublisher=Smells Like Tech
DefaultDirName={code:DefaultDir}
DisableDirPage=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=studio.ico
UninstallDisplayIcon={app}\scripts\studio.ico
OutputDir=..\dist
OutputBaseFilename=SmellsLikeTech-AIHub-Setup-1.6.1
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
UsePreviousAppDir=no
Uninstallable=not TestMode
[Languages]
Name: "ptbr"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
[Files]
Source: "..\build\stage\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
[Icons]
Name: "{userprograms}\Smells Like Tech AI Hub Studio"; Filename: "{app}\.venv\Scripts\SmellsLikeTech-AIHub.exe"; WorkingDir: "{app}"; IconFilename: "{app}\scripts\studio.ico"; AppUserModelID: "SmellsLikeTech.AIHub.Studio"; Check: not TestMode
Name: "{userdesktop}\Smells Like Tech AI Hub Studio"; Filename: "{app}\.venv\Scripts\SmellsLikeTech-AIHub.exe"; WorkingDir: "{app}"; IconFilename: "{app}\scripts\studio.ico"; AppUserModelID: "SmellsLikeTech.AIHub.Studio"; Check: not TestMode
[Run]
Filename: "{app}\.venv\Scripts\SmellsLikeTech-AIHub.exe"; WorkingDir: "{app}"; Description: "Abrir o Studio"; Flags: nowait postinstall skipifsilent; Check: RuntimeReady
; Atualização feita pelo próprio Studio (Sobre → Atualizar): instala em silêncio e reabre o app.
Filename: "{app}\.venv\Scripts\SmellsLikeTech-AIHub.exe"; WorkingDir: "{app}"; Flags: nowait; Check: RuntimeReady and RestartRequested
[Code]
var RuntimeFailed: Boolean;

function RestartRequested: Boolean;
begin
  Result := ExpandConstant('{param:RESTARTAPP|0}') = '1';
end;

function GetCustomSetupExitCode: Integer;
begin
  if RuntimeFailed then Result := 10 else Result := 0;
end;

function RuntimeReady: Boolean;
begin
  Result := not RuntimeFailed;
end;

// Usa D:\ quando existir (pesos e caches são grandes); senão, a pasta de programas do usuário.
function DefaultDir(Param: String): String;
begin
  if DirExists('D:\') then Result := 'D:\SmellsLikeTech-AIHub-Studio'
  else Result := ExpandConstant('{localappdata}\Programs\SmellsLikeTech-AIHub-Studio');
end;

function TestMode: Boolean;
begin
  Result := ExpandConstant('{param:TESTMODE|0}') = '1';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var Dir: String;
begin
  Dir := ExpandConstant('{app}');
  if (Length(Dir) <= 3) or DirExists(Dir + '\.git') then
    Result := 'Use uma pasta dedicada, fora da raiz do disco e de um checkout Git.'
  else if DirExists(Dir) and not FileExists(Dir + '\scripts\setup-runtime.ps1') and
    (DirExists(Dir + '\src') or DirExists(Dir + '\.venv') or FileExists(Dir + '\README.md')) then
    Result := 'Pasta ocupada. Escolha outro destino.';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var Code: Integer;
begin
  if CurStep = ssPostInstall then begin
    WizardForm.StatusLabel.Caption := 'Configurando Python e Colab CLI (requer internet)...';
    if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      ExpandConstant('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{app}\scripts\setup-runtime.ps1"'),
      ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then begin
      RuntimeFailed := True;
      RaiseException('Falha ao configurar dependências. Consulte state\setup.log e execute o instalador de novo. Código ' + IntToStr(Code));
    end;
  end;
end;
