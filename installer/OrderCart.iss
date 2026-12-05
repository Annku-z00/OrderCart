; ===========================================================================
;  OrderCart - Inno Setup installer
;
;  Installs the PyInstaller bundle (..\dist\OrderCart) per user, WITHOUT
;  administrator rights, and adds the prerequisites the app cannot run
;  without:
;
;    * Microsoft WebView2 runtime (downloaded only when missing - the
;      PyWebview window is an EdgeChromium control)
;    * Docker Desktop + the WAHA WhatsApp container (optional task, handled
;      by installer\waha-setup.ps1; Docker itself needs one UAC prompt)
;
;  Build it with ..\make_installer.bat  (PyInstaller bundle + ISCC), or:
;      ISCC /DMyAppVersion=1.0.0 OrderCart.iss
;
;  Google Lens OCR needs no install: the app calls it over the internet.
; ===========================================================================

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "OrderCart"
#define MyAppPublisher "OrderCart"
#define MyAppURL "https://github.com/Annku-z00/OrderCart"
#define MyAppExeName "OrderCart.exe"
#define MyAppId "{{8C1F3E52-5B4A-4D1E-9C2F-6E7A1B2D3C40}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} installer

; Per-user install: no UAC, and the app keeps writing config.yaml / logs /
; state next to its own .exe (Program Files would be read-only for a user).
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0

OutputDir=..\dist
OutputBaseFilename=OrderCart-Setup-{#MyAppVersion}
SetupIconFile=..\app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName} {#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
DisableWelcomePage=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "Shortcuts:"
Name: "webview2"; Description: "Download and install Microsoft Edge WebView2 Runtime (UI Component - recommended)"; GroupDescription: "Required Tool Software (Downloaded online during setup):"; Flags: checkedonce
Name: "waha"; Description: "Download and configure WhatsApp Engine (Docker Desktop + WAHA Container)"; GroupDescription: "Required Tool Software (Downloaded online during setup):"; Flags: checkedonce

[Files]
Source: "..\dist\OrderCart\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "waha-setup.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{group}\Set up WhatsApp engine"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-ExecutionPolicy Bypass -NoProfile -NoExit -File ""{app}\installer\waha-setup.ps1"" -AppDir ""{app}"" -InstallDocker -Interactive"; WorkingDir: "{app}"; Comment: "Install/repair Docker Desktop and the WAHA WhatsApp container"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-ExecutionPolicy Bypass -NoProfile -File ""{app}\installer\waha-setup.ps1"" -AppDir ""{app}"" -InstallDocker"; Description: "Set up the WhatsApp engine now (Docker + WAHA, may need a reboot)"; Flags: postinstall waituntilterminated skipifsilent; Tasks: waha
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WebView2Client = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

var
  DownloadPage: TDownloadWizardPage;

function WebView2Installed: Boolean;
begin
  Result :=
    RegKeyExists(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\' + WebView2Client) or
    RegKeyExists(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WebView2Client) or
    RegKeyExists(HKCU, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WebView2Client);
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(SetupMessage(msgWizardPreparing), SetupMessage(msgPreparingDesc), nil);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  NeedWebView2: Boolean;
begin
  Result := True;
  if CurPageID = wpReady then begin
    NeedWebView2 := WizardIsTaskSelected('webview2') and (not WebView2Installed);
    DownloadPage.Clear;
    if NeedWebView2 then begin
      DownloadPage.Add('https://go.microsoft.com/fwlink/p/?LinkId=2124703', 'MicrosoftEdgeWebView2Setup.exe', '');
      DownloadPage.Show;
      try
        try
          DownloadPage.Download;
          Result := True;
        except
          if DownloadPage.AbortedByUser then
            Result := False
          else begin
            SuppressibleMsgBox(
              'Could not download Microsoft WebView2 runtime.' + #13#10 +
              'Setup will continue, but the app window may require WebView2 to be installed manually.',
              mbInformation, MB_OK, IDOK);
            Result := True;
          end;
        end;
      finally
        DownloadPage.Hide;
      end;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Bootstrapper: string;
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then begin
    if WizardIsTaskSelected('webview2') and (not WebView2Installed) then begin
      Bootstrapper := ExpandConstant('{tmp}\MicrosoftEdgeWebView2Setup.exe');
      if FileExists(Bootstrapper) then begin
        ShellExec('runas', Bootstrapper, '/silent /install', '', SW_SHOWNORMAL, ewWaitUntilTerminated, ResultCode);
      end;
    end;
  end;
end;

{ Uninstall keeps the seller's data unless they explicitly ask to remove it. }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: string;
  ResultCode: Integer;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;

  if MsgBox('Also delete your OrderCart data?' + #13#10#13#10 +
            'Yes - orders, logs, resume state, screenshots, WhatsApp sessions and config.yaml' + #13#10 +
            'No  - keep them, so a reinstall picks up where you left off',
            mbConfirmation, MB_YESNO or MB_DEFBUTTON2) <> IDYES then
    Exit;

  DataDir := ExpandConstant('{app}');
  DelTree(DataDir + '\logs', True, True, True);
  DelTree(DataDir + '\state', True, True, True);
  DelTree(DataDir + '\assets', True, True, True);
  DelTree(DataDir + '\review', True, True, True);
  DelTree(DataDir + '\failed', True, True, True);
  DelTree(DataDir + '\exports', True, True, True);
  DelTree(DataDir + '\waha-data', True, True, True);
  DeleteFile(DataDir + '\config.yaml');
  DeleteFile(DataDir + '\orders.csv');

  { Stop and remove the WhatsApp container that went with this install. }
  Exec('docker', 'rm -f ordercart-waha', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;
