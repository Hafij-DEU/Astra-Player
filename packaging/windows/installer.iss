; Inno Setup script: turns dist\ReeforaPlayer\ into Reefora-Player-<version>-Setup.exe.
; Installs per user, without an administrator prompt.
#ifndef AppVersion
  #error Pass /DAppVersion=x.y.z
#endif

[Setup]
AppId={{5E0C7E0B-6A0B-4B77-9C0F-3B7E5A1D9F42}
AppName=Reefora Player
AppVersion={#AppVersion}
AppPublisher=Md. Hafijur Rahman
AppPublisherURL=https://github.com/Hafij-DEU/Astra-Player
AppCopyright=© 2026 Md. Hafijur Rahman
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Reefora Player
DefaultGroupName=Reefora Player
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist
OutputBaseFilename=Reefora-Player-{#AppVersion}-Setup
SetupIconFile=..\..\data\reefora-player.ico
UninstallDisplayIcon={app}\ReeforaPlayer.exe
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
MinVersion=10.0.17763
ChangesAssociations=yes
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "openwith"; Description: "Offer Reefora Player under ""Open with"" for video and music files"; GroupDescription: "Files:"

[InstallDelete]
; An update must not leave libraries or a plugin list of the old version behind.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\ReeforaPlayer\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Reefora Player"; Filename: "{app}\ReeforaPlayer.exe"
Name: "{autodesktop}\Reefora Player"; Filename: "{app}\ReeforaPlayer.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Classes\ReeforaPlayer.Media"; ValueType: string; ValueName: ""; ValueData: "Media file"; Tasks: openwith; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\ReeforaPlayer.Media\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ReeforaPlayer.exe,0"; Tasks: openwith
Root: HKCU; Subkey: "Software\Classes\ReeforaPlayer.Media\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\ReeforaPlayer.exe"" ""%1"""; Tasks: openwith
Root: HKCU; Subkey: "Software\Reefora Player\Capabilities"; ValueType: string; ValueName: "ApplicationName"; ValueData: "Reefora Player"; Tasks: openwith; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Reefora Player\Capabilities"; ValueType: string; ValueName: "ApplicationDescription"; ValueData: "Media player with every codec built in"; Tasks: openwith
Root: HKCU; Subkey: "Software\RegisteredApplications"; ValueType: string; ValueName: "Reefora Player"; ValueData: "Software\Reefora Player\Capabilities"; Tasks: openwith; Flags: uninsdeletevalue

[Run]
Filename: "{app}\ReeforaPlayer.exe"; Parameters: "--prepare"; StatusMsg: "Preparing the codecs…"; Flags: runhidden waituntilterminated
Filename: "{app}\ReeforaPlayer.exe"; Description: "Start Reefora Player"; Flags: nowait postinstall skipifsilent
Filename: "{app}\ReeforaPlayer.exe"; Flags: nowait; Check: IsUpdate

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Code]
const
  Extensions = '3gp,asf,avi,divx,flv,m2ts,m4v,mkv,mov,mp4,mpeg,mpg,mts,ogv,rmvb,ts,vob,webm,wmv,aac,ac3,aiff,ape,dts,flac,m4a,mka,mp3,ogg,opus,wav,wma,wv,m3u,m3u8,pls';

function IsUpdate: Boolean;
begin
  Result := ExpandConstant('{param:UPDATE|0}') = '1';
end;

procedure EachExtension(Add: Boolean);
var
  Rest, Ext: String;
  P: Integer;
begin
  Rest := Extensions + ',';
  while Rest <> '' do begin
    P := Pos(',', Rest);
    Ext := '.' + Copy(Rest, 1, P - 1);
    Delete(Rest, 1, P);
    if Add then begin
      RegWriteStringValue(HKCU, 'Software\Classes\' + Ext + '\OpenWithProgids', 'ReeforaPlayer.Media', '');
      RegWriteStringValue(HKCU, 'Software\Reefora Player\Capabilities\FileAssociations', Ext, 'ReeforaPlayer.Media');
    end else
      RegDeleteValue(HKCU, 'Software\Classes\' + Ext + '\OpenWithProgids', 'ReeforaPlayer.Media');
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('openwith') then
    EachExtension(True);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    EachExtension(False);
end;
