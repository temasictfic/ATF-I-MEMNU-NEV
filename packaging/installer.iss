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
;   * Downloads the citation NER and exclusion models (~95 MB total) once into
;     %LOCALAPPDATA%\atfi-memnu-app\models\..., outside the install dir, so
;     every later update reuses them. Obsolete model directories from older
;     versions are cleaned up automatically. A failed download is not fatal:
;     the app retries in the background.
;   * Offers to remove an old Electron-based install. Settings, API keys and
;     caches in %APPDATA%\atfi-memnu-app are kept.
;   * /SILENT /RELAUNCH (used by the in-app updater) restarts the app after
;     installing.

#if VER < EncodeVer(6, 5, 0)
  #error Inno Setup 6.5 or newer is required (CopyFile, current Pascal Script API).
#endif

#include "build\app.iss"

#if ModelFileCount != 3
  #error The [Code] section below handles exactly 3 NER model files; update ModelFileName/ModelFileSha/ModelFileUrl.
#endif
#if ExclusionModelFileCount != 3
  #error The [Code] section below handles exactly 3 exclusion model files; update ExclusionModelFileName/ExclusionModelFileSha/ExclusionModelFileUrl.
#endif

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
turkish.ModelCaption=Kaynakça modelleri indiriliyor
english.ModelCaption=Downloading citation models
turkish.ModelDescription=Kaynakça ayrıştırma ve hariç tutma modelleri (yaklaşık {#ModelsTotalMB} MB) yalnızca bir kez indirilir; sonraki güncellemeler aynı modelleri kullanır.
english.ModelDescription=The citation parser and exclusion models (about {#ModelsTotalMB} MB) are downloaded only once; later updates reuse them.
turkish.ModelFailed=Modeller şu anda indirilemedi. Uygulama ilk açılışta indirmeyi arka planda yeniden deneyecek.%n%n%1
english.ModelFailed=The models could not be downloaded right now. The app will retry in the background on first launch.%n%n%1
turkish.WebView2Installing=Microsoft Edge WebView2 Runtime kuruluyor...
english.WebView2Installing=Installing the Microsoft Edge WebView2 Runtime...
turkish.RemoveLegacy=Bilgisayarda uygulamanın eski (Electron tabanlı) sürümü kurulu. Kaldırılsın mı?%n%nAyarlarınız, API anahtarlarınız ve kayıtlarınız korunur.
english.RemoveLegacy=An older (Electron-based) version of the app is installed. Remove it?%n%nYour settings, API keys and records are kept.
turkish.RemovingLegacy=Eski sürüm kaldırılıyor...
english.RemovingLegacy=Removing the old version...
turkish.UninstallRemoveData=İndirilen kaynakça modelleri (~{#ModelsTotalMB} MB) ve uygulama verileri (ayarlar, API anahtarları, önbellek) de silinsin mi?%n%nYeniden kurmayı planlıyorsanız "Hayır" seçeneğini seçin.
english.UninstallRemoveData=Also remove the downloaded citation models (~{#ModelsTotalMB} MB) and app data (settings, API keys, cache)?%n%nChoose "No" if you plan to reinstall.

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
var
  ModelDownloadPage: TDownloadWizardPage;
  NerModelReady: Boolean;
  ExclusionModelReady: Boolean;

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

{ ---------------- NER & exclusion models (downloaded once) ---------------- }

function ModelsRootDir(): String;
begin
  Result := ExpandConstant('{localappdata}\atfi-memnu-app\models');
end;

function ModelDir(): String;
begin
  Result := ModelsRootDir() + '\{#ModelName}\{#ModelVersion}';
end;

function ExclusionModelDir(): String;
begin
  Result := ModelsRootDir() + '\{#ExclusionModelName}\{#ExclusionModelVersion}';
end;

function ModelFileName(I: Integer): String;
begin
  case I of
    0: Result := '{#ModelFile0Name}';
    1: Result := '{#ModelFile1Name}';
    2: Result := '{#ModelFile2Name}';
  end;
end;

function ModelFileSha(I: Integer): String;
begin
  case I of
    0: Result := '{#ModelFile0Sha}';
    1: Result := '{#ModelFile1Sha}';
    2: Result := '{#ModelFile2Sha}';
  end;
end;

function ModelFileUrl(I: Integer; Mirror: Boolean): String;
begin
  if Mirror then
    case I of
      0: Result := '{#ModelFile0Mirror}';
      1: Result := '{#ModelFile1Mirror}';
      2: Result := '{#ModelFile2Mirror}';
    end
  else
    case I of
      0: Result := '{#ModelFile0Url}';
      1: Result := '{#ModelFile1Url}';
      2: Result := '{#ModelFile2Url}';
    end;
end;

function ExclusionModelFileName(I: Integer): String;
begin
  case I of
    0: Result := '{#ExclusionModelFile0Name}';
    1: Result := '{#ExclusionModelFile1Name}';
    2: Result := '{#ExclusionModelFile2Name}';
  end;
end;

function ExclusionModelFileSha(I: Integer): String;
begin
  case I of
    0: Result := '{#ExclusionModelFile0Sha}';
    1: Result := '{#ExclusionModelFile1Sha}';
    2: Result := '{#ExclusionModelFile2Sha}';
  end;
end;

function ExclusionModelFileUrl(I: Integer; Mirror: Boolean): String;
begin
  if Mirror then
    case I of
      0: Result := '{#ExclusionModelFile0Mirror}';
      1: Result := '{#ExclusionModelFile1Mirror}';
      2: Result := '{#ExclusionModelFile2Mirror}';
    end
  else
    case I of
      0: Result := '{#ExclusionModelFile0Url}';
      1: Result := '{#ExclusionModelFile1Url}';
      2: Result := '{#ExclusionModelFile2Url}';
    end;
end;

function NerModelAlreadyInstalled(): Boolean;
var
  Marker: AnsiString;
  I: Integer;
begin
  Result := LoadStringFromFile(ModelDir() + '\.verified', Marker) and (Trim(String(Marker)) = '{#ModelDigest}');
  if Result then
    for I := 0 to {#ModelFileCount} - 1 do
      if not FileExists(ModelDir() + '\' + ModelFileName(I)) then
        Result := False;
end;

function ExclusionModelAlreadyInstalled(): Boolean;
var
  Marker: AnsiString;
  I: Integer;
begin
  Result := LoadStringFromFile(ExclusionModelDir() + '\.verified', Marker) and (Trim(String(Marker)) = '{#ExclusionModelDigest}');
  if Result then
    for I := 0 to {#ExclusionModelFileCount} - 1 do
      if not FileExists(ExclusionModelDir() + '\' + ExclusionModelFileName(I)) then
        Result := False;
end;

function OnModelProgress(const Url, FileName: String; const Progress, ProgressMax: Int64): Boolean;
begin
  Result := True;
end;

function DownloadNerModel(Mirror: Boolean): String;
var
  I: Integer;
begin
  Result := '';
  ModelDownloadPage.Clear;
  for I := 0 to {#ModelFileCount} - 1 do
    ModelDownloadPage.Add(ModelFileUrl(I, Mirror), 'ner_' + ModelFileName(I), ModelFileSha(I));
  try
    ModelDownloadPage.Download;
  except
    Result := GetExceptionMessage;
  end;
end;

function DownloadExclusionModel(Mirror: Boolean): String;
var
  I: Integer;
begin
  Result := '';
  ModelDownloadPage.Clear;
  for I := 0 to {#ExclusionModelFileCount} - 1 do
    ModelDownloadPage.Add(ExclusionModelFileUrl(I, Mirror), 'excl_' + ExclusionModelFileName(I), ExclusionModelFileSha(I));
  try
    ModelDownloadPage.Download;
  except
    Result := GetExceptionMessage;
  end;
end;

procedure InitializeWizard();
begin
  ModelDownloadPage := CreateDownloadPage(CustomMessage('ModelCaption'), CustomMessage('ModelDescription'), @OnModelProgress);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  NerError, ExclError, CombinedError: String;
begin
  Result := True;
  if (CurPageID <> wpReady) or (NerModelReady and ExclusionModelReady) then
    Exit;
  if (not NerModelReady) and NerModelAlreadyInstalled() then
    NerModelReady := True;
  if (not ExclusionModelReady) and ExclusionModelAlreadyInstalled() then
    ExclusionModelReady := True;
  if NerModelReady and ExclusionModelReady then
    Exit;
  NerError := '';
  ExclError := '';
  ModelDownloadPage.Show;
  try
    if not NerModelReady then
    begin
      NerError := DownloadNerModel(False);
      if NerError <> '' then
        NerError := DownloadNerModel(True);  { fall back to the mirror }
      if NerError = '' then
        NerModelReady := True;
    end;
    if not ExclusionModelReady then
    begin
      ExclError := DownloadExclusionModel(False);
      if ExclError <> '' then
        ExclError := DownloadExclusionModel(True);  { fall back to the mirror }
      if ExclError = '' then
        ExclusionModelReady := True;
    end;
    CombinedError := NerError;
    if ExclError <> '' then
    begin
      if CombinedError <> '' then
        CombinedError := CombinedError + #13#10 + ExclError
      else
        CombinedError := ExclError;
    end;
    if (CombinedError <> '') and (not WizardSilent) then
      MsgBox(FmtMessage(CustomMessage('ModelFailed'), [CombinedError]), mbInformation, MB_OK);
  finally
    ModelDownloadPage.Hide;
  end;
end;

procedure InstallNerModelFiles();
var
  I: Integer;
  Digest: String;
begin
  if (not NerModelReady) or NerModelAlreadyInstalled() then
    Exit;
  ForceDirectories(ModelDir());
  for I := 0 to {#ModelFileCount} - 1 do
    if FileExists(ExpandConstant('{tmp}\ner_') + ModelFileName(I)) then
      CopyFile(ExpandConstant('{tmp}\ner_') + ModelFileName(I), ModelDir() + '\' + ModelFileName(I), False);
  for I := 0 to {#ModelFileCount} - 1 do
    if not FileExists(ModelDir() + '\' + ModelFileName(I)) then
      Exit;
  Digest := '{#ModelDigest}';
  SaveStringToFile(ModelDir() + '\.verified', Digest, False);
end;

procedure InstallExclusionModelFiles();
var
  I: Integer;
  Digest: String;
begin
  if (not ExclusionModelReady) or ExclusionModelAlreadyInstalled() then
    Exit;
  ForceDirectories(ExclusionModelDir());
  for I := 0 to {#ExclusionModelFileCount} - 1 do
    if FileExists(ExpandConstant('{tmp}\excl_') + ExclusionModelFileName(I)) then
      CopyFile(ExpandConstant('{tmp}\excl_') + ExclusionModelFileName(I), ExclusionModelDir() + '\' + ExclusionModelFileName(I), False);
  for I := 0 to {#ExclusionModelFileCount} - 1 do
    if not FileExists(ExclusionModelDir() + '\' + ExclusionModelFileName(I)) then
      Exit;
  Digest := '{#ExclusionModelDigest}';
  SaveStringToFile(ExclusionModelDir() + '\.verified', Digest, False);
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

procedure InstallModelFiles();
begin
  InstallNerModelFiles();
  InstallExclusionModelFiles();
  CleanupObsoleteModels();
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
    InstallModelFiles();
    CleanupOldInstallers();
    EnsureShortcuts();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  LocalDataDir, RoamingDataDir: String;
begin
  if (CurUninstallStep = usPostUninstall) and (not UninstallSilent()) then
  begin
    LocalDataDir := ExpandConstant('{localappdata}\atfi-memnu-app');
    RoamingDataDir := ExpandConstant('{userappdata}\atfi-memnu-app');
    if (DirExists(LocalDataDir) or DirExists(RoamingDataDir)) and
       (MsgBox(CustomMessage('UninstallRemoveData'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
    begin
      DelTree(LocalDataDir, True, True, True);
      DelTree(RoamingDataDir, True, True, True);
    end;
  end;
end;
