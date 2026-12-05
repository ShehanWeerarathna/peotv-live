; Inno Setup script for the PEO Live TV Windows installer.
; Built by windows/build.ps1, which passes /DAppVersion=<version from peolive_core.py>.
; Input: dist\PEOLiveTV\ (PyInstaller output). Output: dist\PEO-Live-TV-Setup-<version>.exe

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "PEO Live TV"
#define AppExe "PEOLiveTV.exe"
#define WebView2Url "https://go.microsoft.com/fwlink/p/?LinkId=2124703"

[Setup]
; Keep AppId the same across versions so upgrades replace the old install.
AppId={{0832BF1A-B255-42F7-9471-44353ADD5E34}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; Per-user install by default (no admin prompt); the user can choose "all users".
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
SetupIconFile=..\icons\peotv-live.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
OutputDir=..\dist
OutputBaseFilename=PEO-Live-TV-Setup-{#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
AppMutex=PEOLiveTV.AppMutex
CloseApplications=yes
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
VersionInfoDescription={#AppName} Setup

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Drop files left by an older version before copying the new build.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\PEOLiveTV\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WebView2Key = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasVersion(RootKey: Integer; SubKey: String): Boolean;
var
  V: String;
begin
  Result := RegQueryStringValue(RootKey, SubKey, 'pv', V) and (V <> '') and (V <> '0.0.0.0');
end;

function WebView2Installed: Boolean;
begin
  Result := HasVersion(HKLM32, 'SOFTWARE\' + WebView2Key) or
            HasVersion(HKLM64, 'SOFTWARE\' + WebView2Key) or
            HasVersion(HKCU, 'Software\' + WebView2Key);
end;

function DotNetRelease: Cardinal;
begin
  if not RegQueryDWordValue(HKLM, 'SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full',
                            'Release', Result) then
    Result := 0;
end;

function InitializeSetup: Boolean;
var
  Missing: String;
  ErrorCode: Integer;
begin
  Result := True;
  Missing := '';
  if not WebView2Installed then
    Missing := Missing + '  - Microsoft Edge WebView2 Runtime' + #13#10;
  { pythonnet, used by the app to host WebView2, needs .NET Framework 4.7.2+ (release 461808). }
  if DotNetRelease < 461808 then
    Missing := Missing + '  - .NET Framework 4.7.2 or later' + #13#10;
  if (Missing = '') or WizardSilent then
    Exit;
  case MsgBox('PEO Live TV needs these Windows components, which were not found:' + #13#10#13#10 +
              Missing + #13#10 +
              'Choose Yes to install PEO Live TV anyway (install the components before you start it), ' +
              'No to open the WebView2 download page and quit setup, or Cancel to quit.',
              mbConfirmation, MB_YESNOCANCEL) of
    IDYES: Result := True;
    IDNO:
      begin
        ShellExec('open', '{#WebView2Url}', '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
        Result := False;
      end;
  else
    Result := False;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;
  DataDir := ExpandConstant('{localappdata}\peotv-live');
  if not DirExists(DataDir) then
    Exit;
  { Silent uninstalls (scripts) keep the data; otherwise ask. }
  if (not UninstallSilent) and
     (MsgBox('Also delete your saved PEO TV sign-in, settings and browser data?' + #13#10 +
             '(' + DataDir + ')', mbConfirmation, MB_YESNO) = IDYES) then
    DelTree(DataDir, True, True, True);
end;
