; Inno Setup script for the LightSync Windows installer.
;
; Build the app first (pyinstaller packaging/lightsync.spec), then:
;   iscc /DMyAppVersion=0.2.0 /DMyNumericVersion=0.2.0 packaging\installer.iss
; The installer is written to dist\LightSync-Setup-<version>.exe.

#define MyAppName "LightSync"
#define MyAppExe "light-sync.exe"
#ifndef MyAppVersion
  #define MyAppVersion "0.1.0"
#endif
#ifndef MyNumericVersion
  #define MyNumericVersion "0.1.0"
#endif
#ifndef SourceDir
  #define SourceDir AddBackslash(SourcePath) + "..\dist\LightSync"
#endif

[Setup]
; Never change AppId: it is how upgrades find the existing installation.
; Up to 0.6 the app was called EspSync. An update from it keeps its install folder
; (%LOCALAPPDATA%\Programs\EspSync by default) and swaps the EspSync exe names and
; shortcuts for the LightSync ones (see [InstallDelete]).
AppId={{70B4A519-FC75-4D17-8C39-674B00CAF0C4}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=LightSync
AppPublisherURL=https://github.com/Alli1223/light-sync
AppSupportURL=https://github.com/Alli1223/light-sync/issues
VersionInfoVersion={#MyNumericVersion}
VersionInfoProductName={#MyAppName}
VersionInfoDescription={#MyAppName} installer
; Per-user install by default (no admin prompt); the wizard offers all users.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
; Not the remembered "EspSync" Start menu folder from before the rename.
UsePreviousGroup=no
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#SourcePath}\..\dist
OutputBaseFilename=LightSync-Setup-{#MyAppVersion}
SetupIconFile={#SourcePath}\lightsync.ico
UninstallDisplayIcon={app}\{#MyAppExe}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Close a running LightSync (it restores the lights on exit) before replacing files.
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startup"; Description: "Start LightSync when I sign in (in the system tray)"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
; The app folder, including the bundled WoW addon (_internal\integrations\wow\LightSync)
; that Settings -> Game effects -> Install WoW addon copies into the game.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; The same addon where people can find it to copy by hand (integrations\wow\README.md).
; No skipifsourcedoesntexist: a build without the addon should fail here.
Source: "{#SourceDir}\_internal\integrations\wow\LightSync\*"; DestDir: "{app}\WoW addon\LightSync"; Flags: ignoreversion

[InstallDelete]
; Clear the previous version's bundled runtime so stale libraries never linger.
Type: filesandordirs; Name: "{app}\_internal"
; ...and the previous hand-copy addon, so files a newer addon dropped don't linger.
Type: filesandordirs; Name: "{app}\WoW addon"
; EspSync (0.6 and older): its exes and shortcuts. The tasks (desktop icon, start
; when I sign in) are remembered, so [Icons] makes LightSync ones in their place.
Type: files; Name: "{app}\EspSync.exe"
Type: files; Name: "{app}\espsync-cli.exe"
Type: files; Name: "{autoprograms}\EspSync\EspSync.lnk"
Type: files; Name: "{autoprograms}\EspSync\Uninstall EspSync.lnk"
Type: dirifempty; Name: "{autoprograms}\EspSync"
Type: files; Name: "{autodesktop}\EspSync.lnk"
Type: files; Name: "{userstartup}\EspSync.lnk"

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon
Name: "{userstartup}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Parameters: "--minimized"; Tasks: startup

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runasoriginaluser
; Self-update: LightSync runs this installer with /SILENT /relaunch=1, then exits; start it again afterwards.
Filename: "{app}\{#MyAppExe}"; Flags: nowait runasoriginaluser; Check: ShouldRelaunch

; Settings in %LOCALAPPDATA%\LightSync are kept on uninstall so a reinstall keeps your room layout.
; (The app copies them there from %LOCALAPPDATA%\EspSync on its first run after the rename.)

[Code]
function ShouldRelaunch: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:relaunch|0}') = '1');
end;
