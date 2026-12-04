; Inno Setup 스크립트 — 설치파일 하나로 "다음 → 다음 → 설치"
;
; 전제: backend\dist\voc-masker\ 가 이미 만들어져 있어야 한다 (build_windows.bat 참고)
; 컴파일 (버전은 반드시 /D 로 넣는다 — build_windows.bat 이 config.py 의 APP_VERSION 을 넘긴다):
;   iscc /DAppVersion=0.8.0 installer\setup.iss               모델 없는 설치파일
;   iscc /DAppVersion=0.8.0 /DWithModel installer\setup.iss   models\office-bert 를 함께 넣는다(U5)
;
; PrivilegesRequired=lowest — 관리자 권한을 요구하지 않는다.
; 사내 PC는 관리자 권한이 없는 경우가 많아서, Program Files 대신
; 사용자 폴더(%LOCALAPPDATA%\Programs)에 설치한다.
; 관리자 설치를 고르게 하는 Overrides 옵션은 두지 않는다 — 관리자로 설치되면 {localappdata} 가 관리자 프로필을 가리켜
; 앱이 쓰는 %LOCALAPPDATA%\voc-masker 와 어긋나고 제거 때 엉뚱한 폴더를 지운다.
;
; 크기: Setup.exe 가 1.8GiB(1,932,735,283바이트, 이진 단위)를 넘으면 build_windows.bat 이 실패시킨다
; (M1 잠정값 — 실측 뒤 확정). 넘으면 아래 [Setup] 의 DiskSpanning=yes 를 켠다 (docs\WINDOWS_RUNBOOK.md 10번).
; DiskSliceSize 는 10진 바이트이므로 같은 값이 아니다(예: 1,800,000,000).

#ifndef AppVersion
  #error "AppVersion 이 없습니다. iscc /DAppVersion=x.y.z installer\setup.iss 로 실행하세요."
#endif

#define AppName "민원 개인정보 마스킹"
#define AppPublisher "한국철도공사 산학협력 과제"
#define AppExe "voc-masker.exe"
; 앱이 데이터(app.db, work, uploads, outputs)와 로그를 두는 폴더. backend\app\config.py 의 data_dir() / log_dir()
#define DataDir "{localappdata}\voc-masker"
#define LogDir "{localappdata}\voc-masker\logs"

[Setup]
AppId={{B7C4E1A2-9D3F-4A6B-8E5C-1F2A3B4C5D6E}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\VOC Masker
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\release
#ifdef WithModel
OutputBaseFilename=민원마스킹_설치_{#AppVersion}
#else
OutputBaseFilename=민원마스킹_설치_{#AppVersion}_모델없음
#endif
Compression=lzma2/max
SolidCompression=yes
;DiskSpanning=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 서명하지 않은 실행 파일은 백신·SmartScreen 이 막을 수 있다.
; 사내 배포 전에 담당 부서에 예외 등록을 요청하거나 코드서명 인증서를 적용한다.
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExe}

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
Name: "desktopicon"; Description: "바탕화면에 바로 가기 만들기"; GroupDescription: "추가 작업:"

[Files]
; PyInstaller onedir 산출물 전체
Source: "..\backend\dist\voc-masker\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef WithModel
; 마스킹 모델. installer\merge_model.ps1 이 models\office-bert 에 합쳐 둔 것(engine.json, adapter.py, vendor, 가중치)
Source: "..\models\office-bert\*"; DestDir: "{app}\models\office-bert"; Excludes: "__pycache__,*.pyc,app.py,office_excel.py,__MACOSX,._*"; Flags: ignoreversion recursesubdirs createallsubdirs
#endif
; 사용 설명서
Source: "..\docs\사용설명서.md"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Dirs]
; 엔진(마스킹 모델)을 넣는 폴더. 모델 없는 설치파일은 설치 후 사용자가 파일을 복사한다
Name: "{app}\models"

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\{#AppName} 제거"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "지금 실행하기"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 개인정보가 든 데이터({#DataDir} 아래의 work, uploads, outputs, logs, app.db)는 여기에 두지 않는다.
; [UninstallDelete] 의 Check 는 설치할 때 평가되어 제거 로그에 기록할지 정해지므로, 제거 마법사의
; 체크박스 선택을 반영할 수 없다. 그래서 코드 영역의 CurUninstallStepChanged(usPostUninstall)에서 지운다.
; 여기에는 설치 폴더 안의 __pycache__ 만 둔다.
Type: filesandordirs; Name: "{app}\models\office-bert\__pycache__"
Type: filesandordirs; Name: "{app}\models\__pycache__"

[Code]
// 제거 마법사의 선택. 조용한 제거(/VERYSILENT)는 기본값(작업 데이터 삭제 = 예, app.db = 아니오)을 쓴다.
var
  DeleteWorkData: Boolean;
  DeleteHistory: Boolean;
  FailedItems: String;

// 삭제는 반드시 %LOCALAPPDATA%\voc-masker 아래로 한정한다(접두 검사, .. 거부).
function DataRoot: String;
begin
  Result := ExpandConstant('{localappdata}\voc-masker');
end;

function IsUnderDataRoot(const Path: String): Boolean;
var
  Root, Full: String;
begin
  Root := Lowercase(AddBackslash(DataRoot));
  Full := Lowercase(Path);
  Result := (Length(Full) > Length(Root)) and (Copy(Full, 1, Length(Root)) = Root) and (Pos('..', Full) = 0);
end;

procedure RemoveTree(const Path: String);
begin
  if not IsUnderDataRoot(Path) then
    Exit;
  if DirExists(Path) then
    if not DelTree(Path, True, True, True) then
      FailedItems := FailedItems + #13#10 + Path;
end;

procedure RemoveOneFile(const Path: String);
begin
  if not IsUnderDataRoot(Path) then
    Exit;
  if FileExists(Path) then
    if not DeleteFile(Path) then
      FailedItems := FailedItems + #13#10 + Path;
end;

procedure RemoveHistoryFiles;
var
  Root: String;
  Rec: TFindRec;
begin
  Root := AddBackslash(DataRoot);
  RemoveOneFile(Root + 'app.db');
  RemoveOneFile(Root + 'app.db-wal');
  RemoveOneFile(Root + 'app.db-shm');
  if FindFirst(Root + 'app.db.bak-*', Rec) then
  begin
    try
      repeat
        if (Rec.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0 then
          RemoveOneFile(Root + Rec.Name);
      until not FindNext(Rec);
    finally
      FindClose(Rec);
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Root: String;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;
  Root := AddBackslash(DataRoot);
  FailedItems := '';
  if DeleteWorkData then
  begin
    RemoveTree(Root + 'work');
    RemoveTree(Root + 'uploads');
    RemoveTree(Root + 'outputs');
    RemoveTree(Root + 'logs');
  end;
  if DeleteHistory then
    RemoveHistoryFiles;
  // 아무것도 안 남았을 때만 데이터 폴더를 지운다(비어 있지 않으면 실패하고 그대로 둔다)
  RemoveDir(DataRoot);
  if (FailedItems <> '') and (not UninstallSilent) then
    MsgBox('다음 항목을 지우지 못했습니다. 다른 프로그램이 파일을 쓰고 있을 수 있습니다.' + #13#10 +
           '프로그램과 탐색기를 닫은 뒤 직접 지워 주세요.' + FailedItems, mbInformation, MB_OK);
end;

// 앱이 켜져 있으면 app.db 와 작업 DB 가 잠겨 지워지지 않는다. 실행 중이면 제거를 시작하지 않는다.
function AppIsRunning: Boolean;
var
  ResultCode: Integer;
begin
  Result := False;
  if Exec(ExpandConstant('{cmd}'),
          '/C tasklist /FI "IMAGENAME eq voc-masker.exe" /NH | find /I "voc-masker.exe" >nul',
          '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := (ResultCode = 0);
end;

// 제거 시작 전에 무엇을 지울지 묻는다. 취소하면 제거하지 않는다.
function InitializeUninstall(): Boolean;
var
  Form: TSetupForm;
  Intro: TNewStaticText;
  WorkCheck, HistoryCheck: TNewCheckBox;
  OkButton, CancelButton: TNewButton;
begin
  DeleteWorkData := True;
  DeleteHistory := False;
  Result := True;

  if AppIsRunning then
  begin
    if not UninstallSilent then
      MsgBox('민원 개인정보 마스킹이 실행 중입니다. 프로그램을 종료한 뒤 제거를 다시 실행해 주세요.', mbError, MB_OK);
    Result := False;
    Exit;
  end;

  if UninstallSilent then
    Exit;

// CreateCustomForm 의 인자는 Inno Setup 6.6.0 에서 바뀌었다(6.6.0 변경 이력). 6.6.0 이상은 크기를 인자로 받는다.
#if Ver >= 0x06060000
  Form := CreateCustomForm(ScaleX(440), ScaleY(190), False, False);
#else
  Form := CreateCustomForm();
  Form.ClientWidth := ScaleX(440);
  Form.ClientHeight := ScaleY(190);
#endif
  try
    Form.Caption := '제거할 데이터 선택';

    Intro := TNewStaticText.Create(Form);
    Intro.Parent := Form;
    Intro.Left := ScaleX(16);
    Intro.Top := ScaleY(14);
    Intro.Width := Form.ClientWidth - ScaleX(32);
    Intro.AutoSize := False;
    Intro.WordWrap := True;
    Intro.Height := ScaleY(36);
    Intro.Caption := '프로그램과 함께 지울 데이터를 고르세요. 이 데이터에는 개인정보가 들어 있을 수 있습니다.';

    WorkCheck := TNewCheckBox.Create(Form);
    WorkCheck.Parent := Form;
    WorkCheck.Left := ScaleX(16);
    WorkCheck.Top := ScaleY(62);
    WorkCheck.Width := Form.ClientWidth - ScaleX(32);
    WorkCheck.Caption := '작업 데이터 삭제 (work, uploads, outputs, logs)';
    WorkCheck.Checked := True;

    HistoryCheck := TNewCheckBox.Create(Form);
    HistoryCheck.Parent := Form;
    HistoryCheck.Left := ScaleX(16);
    HistoryCheck.Top := ScaleY(92);
    HistoryCheck.Width := Form.ClientWidth - ScaleX(32);
    HistoryCheck.Caption := '처리 이력(app.db) 삭제';
    HistoryCheck.Checked := False;

    OkButton := TNewButton.Create(Form);
    OkButton.Parent := Form;
    OkButton.Caption := '제거';
    OkButton.ModalResult := mrOk;
    OkButton.Default := True;
    OkButton.Width := ScaleX(80);
    OkButton.Height := ScaleY(26);
    OkButton.Left := Form.ClientWidth - ScaleX(184);
    OkButton.Top := Form.ClientHeight - ScaleY(40);

    CancelButton := TNewButton.Create(Form);
    CancelButton.Parent := Form;
    CancelButton.Caption := '취소';
    CancelButton.ModalResult := mrCancel;
    CancelButton.Cancel := True;
    CancelButton.Width := ScaleX(80);
    CancelButton.Height := ScaleY(26);
    CancelButton.Left := Form.ClientWidth - ScaleX(96);
    CancelButton.Top := Form.ClientHeight - ScaleY(40);

    Result := Form.ShowModal() = mrOk;
    if Result then
    begin
      DeleteWorkData := WorkCheck.Checked;
      DeleteHistory := HistoryCheck.Checked;
    end;
  finally
    Form.Free();
  end;
end;
