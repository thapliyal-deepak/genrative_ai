; AIGenesis — one installer executable.
;
; Built by build.py, which passes the payload folder and the version in. The
; payload is the ordinary distribution *minus* comfyui\: ~840 MB of exes and
; runtime, against ~29 GB of engine. ComfyUI cannot live inside a Setup.exe at
; that size and does not need to — comfyui-installer.exe fetches it, and this
; installer's ComfyUI component decides whether that runs.
;
; Compile:  ISCC.exe /DPayload=<dist> /DAppVersion=<v> /DOutDir=<dir> aigenesis.iss

#define AppName      "AIGenesis"
#define AppPublisher "Mihira Studios"

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Payload
  #error Payload must be defined (the built distribution folder)
#endif
#ifndef OutDir
  #define OutDir "."
#endif

; VersionInfoVersion must be numeric — "0.3.4-beta" is not. Keep the marketing
; string for display and hand the file-version field the numeric part only.
#define NumericVersion StringChange(AppVersion, "-beta", "")

[Setup]
AppId={{7C4B2E91-3A6D-4F18-9E52-1D8A0C6B4F73}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#NumericVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
; The app is 64-bit; without this {autopf} is Program Files (x86).
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Machine-wide: AIGENESIS_CLI and BLENDER_SYSTEM_SCRIPTS are machine variables,
; and Program Files is not user-writable.
PrivilegesRequired=admin
ChangesEnvironment=yes
OutputDir={#OutDir}
OutputBaseFilename={#AppName}-Setup-{#AppVersion}
UninstallDisplayIcon={app}\{#AppName}.exe
UninstallDisplayName={#AppName} {#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; ~840 MB in, so the extraction estimate is worth showing.
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Types]
Name: "full";   Description: "Everything — app, ComfyUI engine and the Blender addon"
Name: "cloud";  Description: "Cloud only — no local GPU generation"
Name: "custom"; Description: "Choose what to install"; Flags: iscustom

[Components]
Name: "app"; Description: "{#AppName} application"; \
    Types: full cloud custom; Flags: fixed
Name: "comfyui"; Description: "ComfyUI engine — needed for local GPU generation (downloads ~23 GB, per user)"; \
    Types: full
Name: "blender"; Description: "Blender addon — for every user of this machine, Blender 4.2 and newer"; \
    Types: full cloud

[Files]
; Everything except the engine and the logs a test run leaves behind.
Source: "{#Payload}\*"; DestDir: "{app}"; Components: app; \
    Flags: recursesubdirs createallsubdirs ignoreversion; \
    Excludes: "\comfyui,\comfyui\*,*.log,metrics.jsonl,.env,.env.deploy"

; Config, on its own terms. Installed under its own name and refreshed every
; time, NOT renamed to .env with onlyifdoesntexist: config.py reads .env and
; .env.deploy as layers, so a value the user set still wins without this file
; having to stand aside for it. Renaming it was how a machine ended up with no
; HuggingFace token at all — the app writes LAST_OUT_DIR to .env the first time
; someone picks an output folder, that made .env exist, and every later install
; then skipped deploying the endpoints and the token. ComfyUI's setup got no
; token, passed over the gated model repos, and Trellis failed an hour later
; with a missing DINOv3.
Source: "{#Payload}\.env.deploy"; DestDir: "{app}"; Components: app; \
    Flags: ignoreversion skipifsourcedoesntexist

; The addon, placed machine-wide rather than per user. One copy, every account.
; A user's own copy in their roaming profile still shadows this, which is the
; right precedence: an artist testing a build should not be overridden by IT.
Source: "{#Payload}\aigenesis_bridge.py"; DestDir: "{app}\blender-scripts\addons"; \
    Components: blender; Flags: ignoreversion
Source: "{#Payload}\aigenesis_autoenable.py"; DestDir: "{app}\blender-scripts\startup"; \
    Components: blender; Flags: ignoreversion

[Dirs]
Name: "{app}\blender-scripts\addons";  Components: blender
Name: "{app}\blender-scripts\startup"; Components: blender

[Registry]
; The anchor the addon checks before the path stamped in at build time, so a
; relocated install still resolves the right exe.
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\Session Manager\Environment"; \
    ValueType: expandsz; ValueName: "AIGENESIS_CLI"; ValueData: "{app}\aigenesis-cli.exe"; \
    Flags: preservestringtype uninsdeletevalue; Components: app

[Icons]
; The web tray is what the name now opens. It is the same job service the
; desktop app runs, so both see the same runs and the same results folder --
; this changes which face of it you get first, not what it does.
;
; runminimized because the console it holds is the service's log, not
; something to look at: the browser is the interface. It stays on the taskbar
; because closing it is how you stop the service, and a server you cannot see
; is a server nobody remembers to stop.
;
; IconFilename points at the app exe: aigenesis-cli.exe is a console build and
; would otherwise put a terminal glyph on the Start Menu entry people think of
; as the product.
Name: "{group}\{#AppName}"; Filename: "{app}\AIGenesis-Web.exe"; \
    WorkingDir: "{app}"; Components: app; \
    IconFilename: "{app}\{#AppName}.exe"; Flags: runminimized; \
    Comment: "Generate in your browser"
; The node editor is still here, and still the only way to reach the graph,
; the batch queue and the rig nodes. Renamed rather than removed: taking it
; off the Start Menu would strand every one of those.
Name: "{group}\{#AppName} node editor"; Filename: "{app}\{#AppName}.exe"; \
    Components: app; Comment: "The node graph, batch queue and rig tools"
Name: "{group}\System requirements"; Filename: "{app}\SYSTEM_REQUIREMENTS.md"; Components: app
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[Run]
; Not postinstall: a postinstall entry is skipped under /VERYSILENT, and an
; unattended rollout that ticked the engine should still get one. IT suppresses
; it by leaving the component out: /VERYSILENT /COMPONENTS="app,blender"
; waituntilterminated, so Setup does not report success while a 23 GB
; download is still running. --setup-only stops the launcher going on to
; start AIGenesis when it finishes, which would leave a running app behind
; and a wait that never returns.
;
; runasoriginaluser because the engine is installed per user, under
; %LOCALAPPDATA%. Setup itself is elevated, and an elevated child expands that
; to the *administrator's* profile — so without this the 23 GB would land in
; the account that happened to run Setup and every artist would download it
; again on first launch. Dropped privileges also mean it writes only where the
; engine actually goes, which is the account's own profile and needs none.
;
; It follows that a deployment running as SYSTEM with no interactive user has
; nowhere to put an engine. That is not a failure: leave the component out of
; /COMPONENTS for those, and the app downloads it on the first real login.
Filename: "{app}\comfyui-installer.exe"; Parameters: "--setup-only"; \
    StatusMsg: "Installing the ComfyUI engine for you — this downloads about 23 GB and takes a while..."; \
    Components: comfyui; Flags: waituntilterminated skipifdoesntexist runasoriginaluser

[UninstallDelete]
; Written after install, so Inno does not track them.
Type: filesandordirs; Name: "{app}\blender-scripts"
Type: files;          Name: "{app}\*.log"
; Ours to remove, unlike a hand-placed {app}\.env or the per-user one.
Type: files;          Name: "{app}\.env.deploy"
; A legacy engine, from a build that installed it beside the exe. The per-user
; one is deliberately NOT listed: uninstall runs elevated, so {localappdata}
; would expand to the administrator's profile and delete the wrong account's
; engine while leaving every real one behind. Removing 23 GB the user may want
; to keep, from a profile that is not theirs, is worse than leaving it — the
; uninstaller says where it is instead.
Type: filesandordirs; Name: "{app}\comfyui"

[Code]
{ BLENDER_SYSTEM_SCRIPTS is a LIST — semicolon-separated, and Blender scans every
  entry. A studio that already points it at its own pipeline scripts must keep
  them, so this appends rather than writes, and on uninstall removes only our own
  segment. Setting it outright would have silently unhooked whatever was there,
  and the symptom — a pipeline's addons quietly missing from Blender — would not
  obviously lead back to installing this. }

const
  EnvKey = 'SYSTEM\CurrentControlSet\Control\Session Manager\Environment';
  VarName = 'BLENDER_SYSTEM_SCRIPTS';

function OurScriptsDir(): String;
begin
  Result := ExpandConstant('{app}' + #92 + 'blender-scripts');
end;

function HasSegment(List, One: String): Boolean;
begin
  Result := (Pos(';' + Lowercase(One) + ';', ';' + Lowercase(List) + ';') > 0);
end;

procedure AddScriptsPath();
var
  Cur, Ours: String;
begin
  Ours := OurScriptsDir();
  Cur := '';
  RegQueryStringValue(HKLM, EnvKey, VarName, Cur);
  if Cur = '' then
    RegWriteExpandStringValue(HKLM, EnvKey, VarName, Ours)
  else if not HasSegment(Cur, Ours) then
    RegWriteExpandStringValue(HKLM, EnvKey, VarName, Cur + ';' + Ours);
end;

procedure RemoveScriptsPath();
var
  Cur, Ours, Rebuilt, Part: String;
  P: Integer;
begin
  Ours := OurScriptsDir();
  Cur := '';
  if not RegQueryStringValue(HKLM, EnvKey, VarName, Cur) then
    Exit;
  Rebuilt := '';
  Cur := Cur + ';';
  repeat
    P := Pos(';', Cur);
    Part := Trim(Copy(Cur, 1, P - 1));
    Cur := Copy(Cur, P + 1, Length(Cur));
    if (Part <> '') and (Lowercase(Part) <> Lowercase(Ours)) then
      if Rebuilt = '' then Rebuilt := Part else Rebuilt := Rebuilt + ';' + Part;
  until Cur = '';
  if Rebuilt = '' then
    RegDeleteValue(HKLM, EnvKey, VarName)
  else
    RegWriteExpandStringValue(HKLM, EnvKey, VarName, Rebuilt);
end;


{ ── an existing ComfyUI ──────────────────────────────────────────────────────
  Someone who already has a portable ComfyUI should not be made to download a
  second copy of 23 GB, and the app has no way to guess where the first one is.
  This asks, and writes the answer where config.py already looks for it. }

var ComfyPage: TInputDirWizardPage;

procedure InitializeWizard();
begin
  ComfyPage := CreateInputDirPage(wpSelectComponents,
    'Existing ComfyUI', 'Point AI Genesis at a ComfyUI you already have',
    'Leave this empty unless you already have a portable ComfyUI on this ' +
    'machine or a share. Choose the folder that contains both ComfyUI' + #92 +
    ' and python_embeded' + #92 + '.' + #13#10#13#10 +
    'When set, AI Genesis starts that installation and never downloads, ' +
    'installs into, or modifies it.',
    False, '');
  ComfyPage.Add('');
  ComfyPage.Values[0] := GetPreviousData('ComfyUIPath',
                                         ExpandConstant('{param:comfyuipath|}'));
end;

procedure RegisterPreviousData(PreviousDataKey: Integer);
begin
  { So a repair or upgrade does not silently forget where the engine was. }
  SetPreviousData(PreviousDataKey, 'ComfyUIPath', ComfyPage.Values[0]);
end;

function LooksLikeComfyUI(Path: String): Boolean;
begin
  Result := DirExists(Path + '\ComfyUI') and DirExists(Path + '\python_embeded');
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var Chosen: String;
begin
  Result := True;
  if CurPageID <> ComfyPage.ID then Exit;
  Chosen := Trim(ComfyPage.Values[0]);
  if Chosen = '' then Exit;              { empty is the normal case }
  if not LooksLikeComfyUI(Chosen) then
  begin
    { Refused rather than accepted-and-broken: a wrong path here surfaces much
      later as an engine that will not start, with nothing pointing back here. }
    MsgBox('That folder does not look like a portable ComfyUI.' + #13#10#13#10 +
           'It should contain both a ComfyUI folder and a python_embeded ' +
           'folder. Leave the box empty to let AI Genesis manage its own ' +
           'engine instead.', mbError, MB_OK);
    Result := False;
  end;
end;

procedure WriteComfyPath();
var
  Chosen, EnvFile: String;
  Lines: TArrayOfString;
begin
  Chosen := Trim(ComfyPage.Values[0]);
  if Chosen = '' then Exit;
  { .env.deploy, not .env: config.py reads .env first and .env.deploy beneath
    it, so a value an artist sets for themselves still wins over this one.
    Machine-wide setting, lowest layer — which is exactly what it is. }
  EnvFile := ExpandConstant('{app}\.env.deploy');
  SetArrayLength(Lines, 2);
  Lines[0] := '';
  Lines[1] := 'COMFYUI_CUSTOM_PATH=' + Chosen;
  SaveStringsToFile(EnvFile, Lines, True);   { True = append }
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsComponentSelected('blender') then
      AddScriptsPath();
    WriteComfyPath();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RemoveScriptsPath();

  { The engine is installed per user and this uninstaller is elevated, so the
    localappdata constant resolves to the administrator's profile here, not the
    artist's. It cannot reliably find the copies that matter, and deleting 23 GB
    out of the wrong account is worse than leaving it. Name the location instead.

    No braces in this comment: Pascal comments do not nest, so an Inno constant
    written out in full would close it early and the rest would be compiled. }
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent then
    MsgBox('The ComfyUI engine is installed per user and has been left in place:'
           + #13#10#13#10
           + '    %LOCALAPPDATA%' + #92 + 'AIGenesis'
           + #13#10#13#10
           + 'Delete that folder in each account that used AIGenesis to recover '
           + 'the disk space — about 23 GB per account.', mbInformation, MB_OK);
end;
