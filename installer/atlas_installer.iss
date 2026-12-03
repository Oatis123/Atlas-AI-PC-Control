; Inno Setup script for Atlas AI PC Control Windows Installer
; Compile with: iscc installer\atlas_installer.iss

#define MyAppName "Atlas AI PC Control"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Atlas AI"
#define MyAppExeName "AtlasSetupWizard.exe"

[Setup]
AppId={{8F6D4A1E-5B1D-4D72-9C7C-3B9E7B6A1D22}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Atlas-AI-PC-Control
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=Atlas-AI-PC-Control-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "dist\AtlasSetupWizard.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\agent\*"; DestDir: "{app}\agent"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "__pycache__,*.pyc"
Source: "..\assets\*"; DestDir: "{app}\assets"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\gui\*"; DestDir: "{app}\gui"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "__pycache__,*.pyc"
Source: "..\utils\*"; DestDir: "{app}\utils"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "__pycache__,*.pyc"
Source: "..\main.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\server.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\mcp_server.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\vivion_client.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\requirements.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\installer\setup_wizard.py"; DestDir: "{app}\installer"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\Atlas Setup Wizard"; Filename: "{app}\{#MyAppExeName}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Atlas Setup Wizard to configure API key, voice & MCP"; Flags: nowait postinstall skipifsilent
