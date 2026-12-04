; Inno Setup script for Echo.
; Build: ISCC.exe /DSrcDir=<folder with Echo.exe, _internal and ffmpeg.exe> /DOutDir=<output folder> Echo.iss

#define AppName "Echo"
#define AppVersion "Beta V40"
#ifndef SrcDir
  #error Pass /DSrcDir=<folder with Echo.exe>
#endif
#ifndef OutDir
  #define OutDir "..\release"
#endif

[Setup]
AppId={{B6E8F0D2-3C1A-4F7E-9A55-6D2E1C7B4A90}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppName}
AppPublisherURL=https://github.com/Echocapture/echo
AppSupportURL=https://github.com/Echocapture/echo/issues
AppUpdatesURL=https://github.com/Echocapture/echo/releases
DefaultDirName={localappdata}\Programs\{#AppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir={#OutDir}
OutputBaseFilename=Echo-Setup
SetupIconFile=echo.ico
UninstallDisplayIcon={app}\Echo.exe
UninstallDisplayName={#AppName}
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes
; Look: Echo's dark style. Artwork comes from make_art.py (run it after changing the design).
WizardStyle=modern dark includetitlebar hidebevels
WizardBackColor=#0d0e13
WizardBackImageFile=art\background.png
WizardImageFile=art\banner_100.png,art\banner_125.png,art\banner_150.png,art\banner_200.png,art\banner_250.png
WizardSmallImageFile=art\icon_100.png,art\icon_125.png,art\icon_150.png,art\icon_200.png,art\icon_250.png
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Windows 10 version 2004 or newer (needed to keep Echo's own menus out of recordings)
MinVersion=10.0.19041
CloseApplications=force
RestartApplications=no

[Messages]
WelcomeLabel1=Welcome to Echo
FinishedHeadingLabel=You're all set
WelcomeLabel2=This will install [name] on your computer.%n%nEcho quietly keeps the last 15 minutes of your screen and sound, so you can save a great moment after it happens.%n%nPress Ctrl+Alt+C at any time to open its menu.
FinishedLabel=Echo is installed.%n%nPress Ctrl+Alt+C at any time to open the menu: take a screenshot, save recent gameplay, or start a recording.%n%nYour videos and screenshots are saved in the folder you picked. Open Settings (the gear) to change anything.

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "autostart"; Description: "Start Echo automatically when I sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "{#SrcDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "README.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "ffmpeg-LICENSE.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Echo"; Filename: "{app}\Echo.exe"
Name: "{autodesktop}\Echo"; Filename: "{app}\Echo.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Echo"; ValueData: """{app}\Echo.exe"""; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\Echo.exe"; Description: "Start Echo now"; Flags: nowait postinstall skipifsilent
; after an update that Echo started itself (silent, /UPDATED=1): start the new Echo
Filename: "{app}\Echo.exe"; Flags: nowait; Check: CameFromEcho

[InstallDelete]
; the start sound that 1.9.7 shipped with (removed)
Type: files; Name: "{app}\_internal\start-sound.wav"

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM Echo.exe /T"; Flags: runhidden; RunOnceId: "StopEcho"

[UninstallDelete]
; Echo's temporary recording buffer, settings and logs. Saved videos and screenshots are kept.
Type: filesandordirs; Name: "{localappdata}\Echo"

[Code]
var
  FolderPage: TInputDirWizardPage;

function ShellFolder(Name, Fallback: String): String;
begin
  { The user's real Videos folder (it may have been moved, e.g. to OneDrive) }
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders',
                             Name, Result) then
    Result := AddBackslash(ExpandConstant('{%USERPROFILE}')) + Fallback;
end;

procedure InitializeWizard;
var
  V: String;
begin
  FolderPage := CreateInputDirPage(wpSelectTasks,
    'Where should Echo save your captures?',
    'Pick one folder for your videos and screenshots.',
    'You can change it any time in Echo''s Settings (the gear in the menu).',
    False, 'Echo');
  FolderPage.Add('Videos and screenshots:');
  { On an update, keep the folder chosen last time }
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Software\Echo', 'VideosFolder', V) then
    V := ShellFolder('My Video', 'Videos') + '\Echo';
  FolderPage.Values[0] := V;
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo,
  MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := '';
  if MemoDirInfo <> '' then
    Result := MemoDirInfo + NewLine + NewLine;
  Result := Result + 'Save videos and screenshots to:' + NewLine +
            Space + FolderPage.Values[0];
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    ForceDirectories(FolderPage.Values[0]);
    RegWriteStringValue(HKEY_CURRENT_USER, 'Software\Echo', 'VideosFolder', FolderPage.Values[0]);
    { Screenshots now share the videos folder: the old separate setting is no longer used }
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Echo', 'ScreenshotsFolder');
  end;
end;

function CameFromEcho: Boolean;
begin
  Result := ExpandConstant('{param:UPDATED|0}') = '1';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  { Close a running copy first, so an update can replace its files. }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM Echo.exe /T', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { "Start with Windows" can also be switched on from Echo's tray menu: remove it either way. }
  if CurUninstallStep = usPostUninstall then
  begin
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Echo');
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Echo');
  end;
end;
