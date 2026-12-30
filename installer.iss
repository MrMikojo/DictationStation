; Builds DictationStation-Setup.exe: double-click it, and the app installs and opens. No admin rights needed.
#ifndef Version
  #define Version "0.0.0"
#endif

[Setup]
AppId=DictationStation
AppName=DictationStation
AppVersion={#Version}
AppPublisher=MrMikojo
AppPublisherURL=https://github.com/MrMikojo/DictationStation
DefaultDirName={autopf}\DictationStation
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
AppMutex=DictationStation
DisableWelcomePage=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\DictationStation.exe
OutputDir=dist
OutputBaseFilename=DictationStation-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\DictationStation\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\DictationStation"; Filename: "{app}\DictationStation.exe"; AppUserModelID: "MrMikojo.DictationStation"
Name: "{autodesktop}\DictationStation"; Filename: "{app}\DictationStation.exe"; AppUserModelID: "MrMikojo.DictationStation"

[Run]
Filename: "{app}\DictationStation.exe"; Flags: nowait skipifsilent

[Code]
// Inno Setup always shows "Ready to install" when no page came before it. The user already chose to
// install by opening this file, so press Install for them.
procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpReady then
    PostMessage(WizardForm.NextButton.Handle, $BC00 + $0111, 0, 0);     // CN_COMMAND with BN_CLICKED
end;
