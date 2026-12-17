; Inno Setup script for the XAG Fixed-Wing Swarm release.
; Compiled by tools/build_release.py:
;   ISCC.exe /DAppVersion=V1-03 /DSourceDir=<release folder> /DOutputDir=<release>
;            /DIconFile=tools\release\icons\icon.ico installer.iss

#ifndef AppVersion
  #define AppVersion "dev"
#endif
#ifndef SourceDir
  #error SourceDir (the assembled release folder) must be given with /DSourceDir=
#endif
#ifndef OutputDir
  #define OutputDir "."
#endif

#define AppName "XAG Fixed-Wing Swarm"
#define LauncherExe "Xag_Swarm_FixedWing_GCS.exe"

[Setup]
AppId={{6F3B8B52-3C1E-4D57-9E0B-2A8F1C7D4E61}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Xagrotor tek
; Not Program Files: the server, swarm and simulator write into their own
; folders (terrain tiles, simulator logs/eeprom), which Program Files blocks.
DefaultDirName=C:\Xag FixedWing Swarm
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir={#OutputDir}
OutputBaseFilename=Xag FixedWing Swarm {#AppVersion} Setup
#ifdef IconFile
SetupIconFile={#IconFile}
#endif
UninstallDisplayIcon={app}\{#LauncherExe}
Compression=lzma2/normal
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "firewall"; Description: "Allow the server and swarm through Windows Firewall"; GroupDescription: "Network:"

[Dirs]
; Every user may write here (terrain cache, simulator logs, edited settings).
Name: "{app}"; Permissions: users-modify
Name: "{app}\terrain"; Permissions: users-modify

[Files]
; Settings: installed once, never overwritten by an upgrade, kept on uninstall.
Source: "{#SourceDir}\xag_swarm_settings.json"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#SourceDir}\server\etc\conf\*.jsonc"; DestDir: "{app}\server\etc\conf"; Flags: onlyifdoesntexist uninsneveruninstall
; Everything else is replaced on upgrade.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "xag_swarm_settings.json,\server\etc\conf\*.jsonc"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#LauncherExe}"; WorkingDir: "{app}"
Name: "{group}\Edit settings"; Filename: "notepad.exe"; Parameters: """{app}\xag_swarm_settings.json"""
Name: "{group}\Read me"; Filename: "{app}\README.txt"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#LauncherExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""XAG Swarm Server"" dir=in action=allow program=""{app}\server\operation_server.exe"" enable=yes"; Flags: runhidden; Tasks: firewall
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""XAG Swarm Program"" dir=in action=allow program=""{app}\swarm_server\medur_fixed_wing.exe"" enable=yes"; Flags: runhidden; Tasks: firewall
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""XAG Swarm Plan Runner"" dir=in action=allow program=""{app}\swarm_server\medur_plan_runner.exe"" enable=yes"; Flags: runhidden; Tasks: firewall
Filename: "{app}\README.txt"; Description: "Open the user guide"; Flags: postinstall shellexec skipifsilent unchecked
Filename: "{app}\{#LauncherExe}"; Description: "Start {#AppName} now"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""XAG Swarm Server"""; Flags: runhidden; RunOnceId: "fwserver"
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""XAG Swarm Program"""; Flags: runhidden; RunOnceId: "fwswarm"
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""XAG Swarm Plan Runner"""; Flags: runhidden; RunOnceId: "fwplanrunner"
