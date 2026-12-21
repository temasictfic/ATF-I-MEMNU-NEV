; Inno Setup 6 script for Atf-ı Memnu (Kaynakça Kontrol Sistemi).
; Replaces electron-builder's NSIS target.
;
; Built by scripts/build.ps1, which first generates:
;   packaging/build/app.iss              version + NER model manifest (#defines)
;   packaging/build/MicrosoftEdgeWebview2Setup.exe   Evergreen bootstrapper
;   packaging/dist/KaynakcaKontrolSistemi/          PyInstaller one-folder build
;
; Install behaviour:
;   * Per-user install (no admin) into %LOCALAPPDATA%\Programs, with a
;     changeable directory. Same model as the old NSIS installer.
;   * Installs the WebView2 Runtime if it is missing. It ships with
;     Windows 11 and current Windows 10, so this is normally a no-op.
;   * Keeps setup fast and offline-friendly: missing citation NER and exclusion
;     models (~95 MB total) are downloaded in the background by the app on
;     first launch into %LOCALAPPDATA%\atfi-memnu-app\models\... and reused by
;     every later update. Obsolete model directories and old installer files
;     from previous versions are cleaned up during setup.
;   * Offers to remove an old Electron-based install. Settings, API keys and
;     caches in %APPDATA%\atfi-memnu-app are kept.
;   * /SILENT /RELAUNCH (used by the in-app updater) restarts the app after
;     installing.

#if VER < EncodeVer(6, 5, 0)
  #error Inno Setup 6.5 or newer is required (CopyFile, current Pascal Script API).
#endif

#include "build\app.iss"

#define AppName "Kaynakça Kontrol Sistemi"
#define AppExe "KaynakcaKontrolSistemi.exe"
#define AppPublisher "temasictfic"
#define AppURL "https://github.com/temasictfic/ATF-I-MEMNU-NEV"
#define WebView2ClientKey "Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

[Setup]
AppId={{6E9B3C1A-5B8E-4E8B-9F0A-7A3C2D1E4F50}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}/issues
DefaultDirName={localappdata}\Programs\Kaynakca Kontrol Sistemi
DisableProgramGroupPage=yes
DisableDirPage=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=Kaynakca-Kontrol-Sistemi-Setup-{#AppVersion}
SetupIconFile=..\resources\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
MinVersion=10.0

[Languages]
Name: "turkish"; MessagesFile: "compiler:Languages\Turkish.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
turkish.DesktopIcon=Masaüstü kısayolu oluştur
english.DesktopIcon=Create a desktop shortcut
turkish.WebView2Installing=Microsoft Edge WebView2 Runtime kuruluyor...
english.WebView2Installing=Installing the Microsoft Edge WebView2 Runtime...
turkish.RemoveLegacy=Bilgisayarda uygulamanın eski (Electron tabanlı) sürümü kurulu. Kaldırılsın mı?%n%nAyarlarınız, API anahtarlarınız ve kayıtlarınız korunur.
english.RemoveLegacy=An older (Electron-based) version of the app is installed. Remove it?%n%nYour settings, API keys and records are kept.
turkish.RemovingLegacy=Eski sürüm kaldırılıyor...
english.RemovingLegacy=Removing the old version...
turkish.UninstallRemoveSettings=Uygulama ayarları, API anahtarları, önbellek ve tarayıcı oturumu da silinsin mi?%n%nYeniden kurmayı planlıyorsanız "Hayır" seçeneğini seçin.
english.UninstallRemoveSettings=Also remove app settings, API keys, cache, and browser session?%n%nChoose "No" if you plan to reinstall.
turkish.UninstallRemoveModels=İndirilen kaynakça modelleri (~{#ModelsTotalMB} MB) de silinsin mi?%n%nYeniden kurmayı planlıyorsanız tekrar indirmemek için "Hayır" seçeneğini seçin.
english.UninstallRemoveModels=Also remove the downloaded citation models (~{#ModelsTotalMB} MB)?%n%nChoose "No" if you plan to reinstall so they don't have to be downloaded again.

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; Flags: unchecked

[Files]
Source: "dist\KaynakcaKontrolSistemi\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "build\MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: ShouldRelaunch

[UninstallDelete]
; Machine-local, re-creatable data removed unconditionally. The NER model,
; WebView2 profile, and roaming settings in %APPDATA% are kept unless the user
; chooses to remove them in CurUninstallStepChanged below.
Type: filesandordirs; Name: "{localappdata}\atfi-memnu-app\updates"
Type: filesandordirs; Name: "{localappdata}\atfi-memnu-app\logs"

[Code]
function ShouldRelaunch(): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/RELAUNCH') = 0 then
      Result := True;
end;

{ ---------------- WebView2 runtime ---------------- }

function WebView2Installed(): Boolean;
var
  Version: String;
begin
  Result :=
    (RegQueryStringValue(HKLM64, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0'))
    or (RegQueryStringValue(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0'))
    or (RegQueryStringValue(HKCU, '{#WebView2ClientKey}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0'));
end;

procedure EnsureWebView2();
var
  ResultCode: Integer;
begin
  if WebView2Installed() then
    Exit;
  WizardForm.StatusLabel.Caption := CustomMessage('WebView2Installing');
  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Log('WebView2 bootstrapper failed to start');
end;

{ ---------------- Obsolete model & old installer cleanup ---------------- }

function ModelsRootDir(): String;
begin
  Result := ExpandConstant('{localappdata}\atfi-memnu-app\models');
end;

procedure CleanupOldModelVersions(const ModelRoot, ActiveVersion: String);
var
  FindRec: TFindRec;
begin
  if not DirExists(ModelRoot) then
    Exit;
  if FindFirst(ModelRoot + '\*', FindRec) then
  try
    repeat
      if ((FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
         (FindRec.Name <> '.') and (FindRec.Name <> '..') and
         (CompareText(FindRec.Name, ActiveVersion) <> 0) then
        DelTree(ModelRoot + '\' + FindRec.Name, True, True, True);
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

procedure CleanupObsoleteModels();
var
  ModelsRoot: String;
  FindRec: TFindRec;
begin
  ModelsRoot := ModelsRootDir();
  if not DirExists(ModelsRoot) then
    Exit;
  if FindFirst(ModelsRoot + '\*', FindRec) then
  try
    repeat
      if ((FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
         (FindRec.Name <> '.') and (FindRec.Name <> '..') and
         (CompareText(FindRec.Name, '{#ModelName}') <> 0) and
         (CompareText(FindRec.Name, '{#ExclusionModelName}') <> 0) then
        DelTree(ModelsRoot + '\' + FindRec.Name, True, True, True);
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
  CleanupOldModelVersions(ModelsRoot + '\{#ModelName}', '{#ModelVersion}');
  CleanupOldModelVersions(ModelsRoot + '\{#ExclusionModelName}', '{#ExclusionModelVersion}');
end;

function EndsWithText(const S, Suffix: String): Boolean;
begin
  Result := (Length(S) >= Length(Suffix)) and
    (CompareText(Copy(S, Length(S) - Length(Suffix) + 1, Length(Suffix)), Suffix) = 0);
end;

procedure CleanupOldInstallers();
var
  UpdatesDir, CurrentExe, FullPath, Name: String;
  FindRec: TFindRec;
begin
  UpdatesDir := ExpandConstant('{localappdata}\atfi-memnu-app\updates');
  if not DirExists(UpdatesDir) then
    Exit;
  CurrentExe := ExpandConstant('{srcexe}');
  if FindFirst(UpdatesDir + '\*', FindRec) then
  try
    repeat
      if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0 then
      begin
        Name := FindRec.Name;
        if (Pos('kaynakca-kontrol-sistemi-setup-', LowerCase(Name)) = 1) and
           (EndsWithText(Name, '.exe') or EndsWithText(Name, '.exe.part')) then
        begin
          FullPath := UpdatesDir + '\' + Name;
          if CompareText(FullPath, CurrentExe) <> 0 then
            DeleteFile(FullPath);
        end;
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
  RemoveDir(UpdatesDir);
end;

{ ---------------- Old Electron install ---------------- }

{ The uninstall string's executable: the first quoted token, or up to the first space. }
function UninstallerPath(const Command: String): String;
var
  S: String;
  P: Integer;
begin
  S := Trim(Command);
  if (Length(S) > 0) and (S[1] = '"') then
  begin
    Delete(S, 1, 1);
    P := Pos('"', S);
  end
  else
    P := Pos(' ', S);
  if P > 0 then
    Result := Copy(S, 1, P - 1)
  else
    Result := S;
end;

{ electron-builder's NSIS uninstaller copies itself to %TEMP%, starts the copy
  and returns at once, so ewWaitUntilTerminated does not wait for the actual
  uninstall. The copy then deleted the old desktop and Start menu shortcuts,
  which have the same names as ours, after we had created them. Wait until
  it is done: its uninstall key and uninstaller are gone (at most 2 min). }
procedure WaitForLegacyUninstall(const Key, Uninstaller: String);
var
  Waited: Integer;
begin
  Waited := 0;
  while (Waited < 120000) and (RegKeyExists(HKCU, Key) or ((Uninstaller <> '') and FileExists(Uninstaller))) do
  begin
    Sleep(250);
    Waited := Waited + 250;
  end;
  { Let it finish removing the install folder. }
  Sleep(1000);
end;

{ Safety net: recreate our shortcuts if anything removed them during setup. }
procedure EnsureShortcuts();
var
  Exe: String;
begin
  Exe := ExpandConstant('{app}\{#AppExe}');
  try
    if not FileExists(ExpandConstant('{autoprograms}\{#AppName}.lnk')) then
      CreateShellLink(ExpandConstant('{autoprograms}\{#AppName}.lnk'), '', Exe, '', ExpandConstant('{app}'), '', 0, SW_SHOWNORMAL);
    if WizardIsTaskSelected('desktopicon') and not FileExists(ExpandConstant('{autodesktop}\{#AppName}.lnk')) then
      CreateShellLink(ExpandConstant('{autodesktop}\{#AppName}.lnk'), '', Exe, '', ExpandConstant('{app}'), '', 0, SW_SHOWNORMAL);
  except
    Log('Could not create a shortcut: ' + GetExceptionMessage);
  end;
end;

procedure OfferLegacyUninstall();
var
  Keys: TArrayOfString;
  I, ResultCode: Integer;
  Root, DisplayName, Publisher, Quiet, Uninstall: String;
begin
  Root := 'Software\Microsoft\Windows\CurrentVersion\Uninstall';
  if not RegGetSubkeyNames(HKCU, Root, Keys) then
    Exit;
  for I := 0 to GetArrayLength(Keys) - 1 do
  begin
    if CompareText(Keys[I], '{6E9B3C1A-5B8E-4E8B-9F0A-7A3C2D1E4F50}_is1') = 0 then
      Continue;
    if not RegQueryStringValue(HKCU, Root + '\' + Keys[I], 'DisplayName', DisplayName) then
      Continue;
    RegQueryStringValue(HKCU, Root + '\' + Keys[I], 'Publisher', Publisher);
    if (Pos('{#AppName}', DisplayName) <> 1) or (CompareText(Publisher, '{#AppPublisher}') <> 0) then
      Continue;
    if not RegQueryStringValue(HKCU, Root + '\' + Keys[I], 'QuietUninstallString', Quiet) then
      Continue;
    if WizardSilent or (MsgBox(CustomMessage('RemoveLegacy'), mbConfirmation, MB_YESNO) <> IDYES) then
      Exit;
    if not RegQueryStringValue(HKCU, Root + '\' + Keys[I], 'UninstallString', Uninstall) then
      Uninstall := Quiet;
    WizardForm.StatusLabel.Caption := CustomMessage('RemovingLegacy');
    { electron-builder's per-user uninstaller keeps %APPDATA% data by default. }
    Exec(ExpandConstant('{cmd}'), '/C "' + Quiet + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    WaitForLegacyUninstall(Root + '\' + Keys[I], UninstallerPath(Uninstall));
    Exit;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    OfferLegacyUninstall();
    EnsureWebView2();
  end;
  if CurStep = ssPostInstall then
  begin
    CleanupObsoleteModels();
    CleanupOldInstallers();
    EnsureShortcuts();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  LocalDataDir, RoamingDataDir, ModelsDir, WebView2Dir, WindowStateFile: String;
begin
  if (CurUninstallStep = usPostUninstall) and (not UninstallSilent()) then
  begin
    LocalDataDir := ExpandConstant('{localappdata}\atfi-memnu-app');
    RoamingDataDir := ExpandConstant('{userappdata}\atfi-memnu-app');
    ModelsDir := LocalDataDir + '\models';
    WebView2Dir := LocalDataDir + '\WebView2';
    WindowStateFile := LocalDataDir + '\window.json';

    if (DirExists(RoamingDataDir) or DirExists(WebView2Dir) or FileExists(WindowStateFile)) and
       (MsgBox(CustomMessage('UninstallRemoveSettings'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
    begin
      if DirExists(RoamingDataDir) then
        DelTree(RoamingDataDir, True, True, True);
      if DirExists(WebView2Dir) then
        DelTree(WebView2Dir, True, True, True);
      if FileExists(WindowStateFile) then
        DeleteFile(WindowStateFile);
    end;

    if DirExists(ModelsDir) and
       (MsgBox(CustomMessage('UninstallRemoveModels'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
      DelTree(ModelsDir, True, True, True);

    RemoveDir(LocalDataDir);
  end;
end;
