; Inno Setup 6 Script for Spider Manager
; Modeled on XiaoYouChR/Ghost-Downloader-3 (scripts/Ghost-Downloader-3.iss)

#ifndef MyAppVersion
  #define MyAppVersion "1.1.0"
#endif

#ifndef MySourceDir
  #define MySourceDir "..\dist\main.dist"
#endif

#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

#ifndef MyArch
  #define MyArch "x86_64"
#endif

#define MyAppName "Spider Manager"
#define MyAppPublisher "Spider Manager Team"
#define MyAppURL "https://github.com/yourusername/spider-manager"
#define MyAppExeName "SpiderManager.exe"
#define MyHostName "com.spidermanager.bridge"

[Setup]
AppId={{7D5E2C8A-49B1-4F36-9B8A-8F34E21C94B2}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\README.md
OutputDir={#MyOutputDir}
OutputBaseFilename=SpiderManager-v{#MyAppVersion}-Windows-{#MyArch}-Setup
SetupIconFile=..\resources\icons\brand\spider_logo.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ChangesAssociations=yes
ChangesEnvironment=yes
DisableProgramGroupPage=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startmenuicon"; Description: "Create Start Menu shortcuts (including Uninstaller)"; GroupDescription: "{cm:AdditionalIcons}"
Name: "associateprotocols"; Description: "Register magnet: URI and .torrent / .spider file associations"; GroupDescription: "System Integration:"
Name: "browserhost"; Description: "Install Browser Extension Native Messaging Host (Chrome, Edge, Firefox)"; GroupDescription: "System Integration:"
Name: "addtopath"; Description: "Add Spider Manager installation folder to user PATH"; GroupDescription: "System Integration:"
Name: "autostart"; Description: "Startup minimized to system tray"; GroupDescription: "Startup Options:"; Flags: unchecked

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\resources\icons\brand\spider_logo.ico"; DestDir: "{app}\resources\icons\brand"; Flags: ignoreversion
Source: "..\resources\icons\brand\spider_logo.svg"; DestDir: "{app}\resources\icons\brand"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\resources\icons\brand\spider_logo.ico"; Tasks: startmenuicon
Name: "{autoprograms}\{#MyAppName}\Setup & Integrations"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--install"; IconFilename: "{app}\resources\icons\brand\spider_logo.ico"; Tasks: startmenuicon
Name: "{autoprograms}\{#MyAppName}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"; Tasks: startmenuicon
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\resources\icons\brand\spider_logo.ico"; Tasks: desktopicon

[Registry]
; Application metadata
Root: HKCU; Subkey: "Software\SpiderManager"; ValueType: string; ValueName: "InstallLocation"; ValueData: "{app}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\SpiderManager"; ValueType: string; ValueName: "DisplayVersion"; ValueData: "{#MyAppVersion}"; Flags: uninsdeletekey

; Autostart entry
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "SpiderManager"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Tasks: autostart; Flags: uninsdeletevalue

; magnet: URI scheme & .torrent / .spider file associations
Root: HKCU; Subkey: "Software\Classes\magnet"; ValueType: string; ValueName: ""; ValueData: "URL:Magnet Protocol"; Tasks: associateprotocols; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\magnet"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""; Tasks: associateprotocols
Root: HKCU; Subkey: "Software\Classes\magnet\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyAppExeName},0"; Tasks: associateprotocols
Root: HKCU; Subkey: "Software\Classes\magnet\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: associateprotocols

Root: HKCU; Subkey: "Software\Classes\.spider"; ValueType: string; ValueName: ""; ValueData: "SpiderManager.Assoc"; Tasks: associateprotocols; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\.torrent"; ValueType: string; ValueName: ""; ValueData: "SpiderManager.Assoc"; Tasks: associateprotocols; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SpiderManager.Assoc"; ValueType: string; ValueName: ""; ValueData: "Spider Manager Download"; Tasks: associateprotocols; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SpiderManager.Assoc\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyAppExeName},0"; Tasks: associateprotocols
Root: HKCU; Subkey: "Software\Classes\SpiderManager.Assoc\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: associateprotocols

; Browser Native Messaging Host manifests
Root: HKCU; Subkey: "Software\Google\Chrome\NativeMessagingHosts\{#MyHostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyHostName}.chrome.json"; Tasks: browserhost; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Microsoft\Edge\NativeMessagingHosts\{#MyHostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyHostName}.chrome.json"; Tasks: browserhost; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Chromium\NativeMessagingHosts\{#MyHostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyHostName}.chrome.json"; Tasks: browserhost; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Mozilla\NativeMessagingHosts\{#MyHostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyHostName}.firefox.json"; Tasks: browserhost; Flags: uninsdeletekey

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
function EscJson(const S: String): String;
begin
  Result := S;
  StringChangeEx(Result, '\', '\\', True);
  StringChangeEx(Result, '"', '\"', True);
end;

procedure WriteBrowserHostManifests();
var
  HostBat, ChromeJson, FirefoxJson: String;
  AppPath: String;
begin
  AppPath := ExpandConstant('{app}');
  HostBat := AppPath + '\host_wrapper.bat';
  SaveStringToFile(
    HostBat,
    '@echo off' + #13#10 + '"' + AppPath + '\{#MyAppExeName}" --native-host %*' + #13#10,
    False
  );

  ChromeJson :=
    '{' + #13#10 +
    '  "name": "{#MyHostName}",' + #13#10 +
    '  "description": "Spider Manager Native Messaging Host",' + #13#10 +
    '  "path": "' + EscJson(HostBat) + '",' + #13#10 +
    '  "type": "stdio",' + #13#10 +
    '  "allowed_origins": [' + #13#10 +
    '    "chrome-extension://lbampahbmaohjdjblbligfadnlcnpamk/",' + #13#10 +
    '    "chrome-extension://hbplanmncgfdccnogmhkckfoffnjfjje/",' + #13#10 +
    '    "chrome-extension://cmcnkkdahkeilbaacamplefpmmfekddh/",' + #13#10 +
    '    "chrome-extension://eikhgepojebokcbcjgdecjgagekgjage/",' + #13#10 +
    '    "chrome-extension://hlodigcdclpkhahckihhggoogofljjif/"' + #13#10 +
    '  ]' + #13#10 +
    '}' + #13#10;
  SaveStringToFile(AppPath + '\{#MyHostName}.chrome.json', ChromeJson, False);

  FirefoxJson :=
    '{' + #13#10 +
    '  "name": "{#MyHostName}",' + #13#10 +
    '  "description": "Spider Manager Native Messaging Host",' + #13#10 +
    '  "path": "' + EscJson(HostBat) + '",' + #13#10 +
    '  "type": "stdio",' + #13#10 +
    '  "allowed_extensions": [' + #13#10 +
    '    "spidermanager@spidermanager.app",' + #13#10 +
    '    "{e7f4a21c-6c9f-4e43-8a74-5e2e033c7c88}"' + #13#10 +
    '  ]' + #13#10 +
    '}' + #13#10;
  SaveStringToFile(AppPath + '\{#MyHostName}.firefox.json', FirefoxJson, False);
end;

procedure UpdateUserPath(Add: Boolean);
var
  PathVal, Target, UpperPath, UpperTarget: String;
  P: Integer;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', PathVal) then
    PathVal := '';
  Target := ExpandConstant('{app}');
  UpperPath := UpperCase(';' + PathVal + ';');
  UpperTarget := UpperCase(';' + Target + ';');

  if Add then
  begin
    if Pos(UpperTarget, UpperPath) = 0 then
    begin
      if (PathVal <> '') and (PathVal[Length(PathVal)] <> ';') then
        PathVal := PathVal + ';';
      PathVal := PathVal + Target;
      RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', PathVal);
    end;
  end
  else
  begin
    P := Pos(UpperCase(Target), UpperCase(PathVal));
    if P > 0 then
    begin
      Delete(PathVal, P, Length(Target));
      StringChangeEx(PathVal, ';;', ';', True);
      if (Length(PathVal) > 0) and (PathVal[1] = ';') then
        Delete(PathVal, 1, 1);
      if (Length(PathVal) > 0) and (PathVal[Length(PathVal)] = ';') then
        Delete(PathVal, Length(PathVal), 1);
      RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', PathVal);
    end;
  end;
end;

procedure CloseRunningSpiderManager();
var
  ResultCode: Integer;
begin
  Exec('taskkill.exe', '/F /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function InitializeSetup(): Boolean;
begin
  CloseRunningSpiderManager();
  Result := True;
end;

function InitializeUninstall(): Boolean;
begin
  CloseRunningSpiderManager();
  Result := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsTaskSelected('browserhost') then
      WriteBrowserHostManifests();
    if WizardIsTaskSelected('addtopath') then
      UpdateUserPath(True);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  StateDir, CfgDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    UpdateUserPath(False);
    if not UninstallSilent then
    begin
      if MsgBox(
        'Do you want to remove Spider Manager user preferences, saved queue, and download history?' + #13#10 +
        '(Your downloaded files will NOT be deleted.)',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2
      ) = IDYES then
      begin
        StateDir := ExpandConstant('{userprofile}\.spider_manager');
        CfgDir := ExpandConstant('{userappdata}\SpiderManager');
        if DirExists(StateDir) then
          DelTree(StateDir, True, True, True);
        if DirExists(CfgDir) then
          DelTree(CfgDir, True, True, True);
      end;
    end;
  end;
end;
