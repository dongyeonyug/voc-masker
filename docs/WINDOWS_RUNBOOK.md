# Windows 런북 — 빌드, 설치, 오프라인 확인, 실측

대상: Windows 10/11 x64, i5-9600K, RAM 8GB, 관리자 권한 없음, 인터넷 없음, Python 3.12(빌드 PC만).
이 문서의 명령과 스크립트는 **Mac에서 작성했고 Windows에서는 아직 한 번도 실행하지 않았다.**
처음 돌릴 때 막히는 곳이 있으면 각 단계의 "실패 시 조치"를 보고, 거기에 없으면 기록해 두었다가 알려 달라.

## 먼저 알아 둘 것

| 항목 | 내용 |
|---|---|
| 모델 | 제목·질문 열 중심의 이름, 번호, 이메일, 승차권번호, 주소 등 특화 탐지 모델이다. 일부 예시 이름이나 차량번호 형식은 못 잡을 수 있다. 모델은 수정하지 않으므로 못 잡은 사례는 결함이 아니라 기록 대상이다. |
| 열 이름 (M3) | 실제 민원 엑셀 샘플이 아직 없다. 고정 양식의 열 이름(제목: 제목·민원제목·sbjt, 질문: 질문·민원내용·내용·본문·qstn_cn)이 실제 파일과 맞는지는 **미확인**이다. 6번에서 확인한다. |
| Mac 수치 | Mac에서 300행 합성 엑셀을 처리하는 데 55초(4스레드), 피크 RSS 약 1.8GB가 나왔다. **Windows 수치가 아니다.** 비교용 참고일 뿐 예측에 쓰지 않는다. |
| qengine | 첫 실행의 `torch.backends.quantized.engine`은 Windows x86 기본값인 `x86` 또는 `fbgemm`일 것으로 **추정**한다. **Windows에서 확인 필요**(5번). Mac의 `none`/`qnnpack` 문제는 Mac 전용이다. |
| 보관 정책 | "즉시" 정책은 첫 다운로드 10분 뒤 삭제다(U1). 다운로드하지 않은 완료 작업은 마지막 활동 24시간 뒤. 정리 주기는 기본 60초(`VOCMASK_SWEEP_INTERVAL`)다. |
| 데이터·로그 위치 | 데이터 `%LOCALAPPDATA%\voc-masker` (app.db, work, uploads, outputs), 로그 `%LOCALAPPDATA%\voc-masker\logs` (voc-masker.log, self-test.json). `/api/health`의 `data_dir`로도 확인한다. |
| 모델과 저장소 | 모델 가중치와 모델 팀 코드(vendor)는 저장소에 올리지 않는다(U5). CI도 만들기만 했다(U6). |

실측 기록은 7번 표에 적는다. 수치를 적을 때 개인정보가 든 파일명, 경로, 원문은 적지 않는다.

---

## 1. 준비물

| 어디서 | 준비물 | 비고 |
|---|---|---|
| 빌드 PC | Windows 10/11 x64, Python **3.12** 64비트(`py -3.12`), Node.js 20 이상, Inno Setup **6.3 이상**(공식 Korean.isl 포함. 6.6.0 이상이면 `CreateCustomForm` 인자 형태가 바뀐 버전이다. setup.iss가 둘 다 처리한다) | Inno Setup은 사용자 폴더에 설치해도 된다(`%LOCALAPPDATA%\Programs\Inno Setup 6`). 빌드 스크립트가 그 위치도 찾는다. |
| 빌드 PC(인터넷 없음) | **`frontend\node_modules`를 미리 준비한다.** 인터넷 PC에서 `cd frontend && npm ci`를 한 뒤 `node_modules` 폴더를 통째로 옮긴다. 빌드 스크립트는 이 폴더가 있으면 `npm install`을 건너뛰고 `npm run build`만 한다 | 없으면 1단계에서 npm이 네트워크를 찾다가 실패한다. |
| 빌드 PC | 이 저장소(private), `model.part001`, `model.part002` | 두 파일을 같은 폴더에 둔다. 해시는 `installer\model.sha256`에 있다. |
| 빌드 PC | 디스크 여유 약 8GB | 휠 약 0.5GB, 번들 1GB 이상, 모델 합치기 임시 폴더 약 1GB, 설치파일 최대 1.8GiB(1,932,735,283바이트, 이진 단위) |
| 인터넷 PC(1회) | `installer\fetch_wheels.ps1` 실행(사용자 승인 필요) | 휠을 `backend\wheels\win_amd64`에 받는다. 받은 폴더를 빌드 PC로 옮긴다(오프라인 빌드일 때). torch 휠은 저장소에 올리지 않는다. |
| 대상 PC | Windows 10/11 x64, 관리자 권한 없는 계정, 한글 사용자명 계정 1개 이상 | 인터넷은 없어도 된다. 설치파일 하나만 옮긴다. |

**기대 결과**: `py -3.12 --version`이 3.12.x, `node --version`이 20 이상, `iscc /?` 또는 위 폴더의 `ISCC.exe`가 실행된다.

**실패 시 조치**
- `py -3.12`가 없으면 Python 3.12 64비트를 설치한다(3.13 이상은 쓰지 않는다. 휠이 cp312용이다).
- 기존 `backend\wheels\win_amd64`에는 Python 3.11용(cp311) 휠이 들어 있다. 3.12에서는 쓸 수 없으므로 `fetch_wheels.ps1`로 다시 받는다. 예전 휠과 섞여 있어도 pip가 맞는 것만 고른다.
- 휠 폴더에 `pefile`, `pywin32_ctypes`, `colorama`가 없으면 PyInstaller 설치가 실패한다. Mac에서 받은 목록에는 빠질 수 있다. Windows에서 `fetch_wheels.ps1`로 받거나 `.sh`의 추가 다운로드 줄이 실행됐는지 확인한다.

---

## 2. 빌드 (로컬 우선, CI는 승인 후)

### 2-1. 로컬 빌드

```bat
rem 인터넷 PC 에서 한 번 (승인 후)
powershell -NoProfile -ExecutionPolicy Bypass -File installer\fetch_wheels.ps1

rem 빌드 PC 에서: 모델 없는 설치파일
installer\build_windows.bat

rem 모델을 합쳐서 넣은 설치파일 (model.part001/002 가 있는 폴더를 인자로)
installer\build_windows.bat D:\model_parts
```

`build_windows.bat`이 하는 일: 프론트 빌드 → Python 3.12 venv와 의존성(`--no-index`) → torch가 `2.11.0+cpu`이고 CUDA가 없는지 확인 → 백엔드 테스트 전체(`test_m8`은 `VOCMASK_FIXED_FORM`을 0과 1로 두 번) → 오프라인 감사 → PyInstaller → **`--self-test=imports` 필수 통과** → (인자가 있으면) 모델 합치기와 `--self-test=engine`, (`WITH_MODEL`이면) `-VerifyOnly` 검증 → 모델이 들어가면 **오프라인 감사를 한 번 더** → iscc → **Setup.exe 1.8GiB 상한 검사**.
번들까지만 만들려면 `set "SKIP_ISCC=1" & installer\build_windows.bat`, 이미 합친 모델을 넣으려면 `set "WITH_MODEL=1" & installer\build_windows.bat`로 실행한다. **`set`은 반드시 따옴표로 감싼다.** `set WITH_MODEL=1 & ...`는 값 뒤에 공백이 붙어 무시될 수 있다. 모든 관문은 종료 코드가 0이 아니면(음수 포함: DLL 누락 `0xC0000135` 등) 중단한다. `--self-test=imports`는 10분 안에 안 끝나면 강제 종료하고 실패(99)로 본다.

**기대 결과**
- `release\민원마스킹_설치_<버전>.exe`(모델 있음) 또는 `..._모델없음.exe`가 만들어진다.
- `release\self-test-imports.json`의 `exit_code`가 0이다. `release\build-size.log`에 `onedir`와 `Setup.exe` 크기가 MB로 남는다.
- 모델을 합친 경우 `release\self-test-engine.json`의 `exit_code`도 0이다.
- 크기는 7번 표에 옮겨 적는다.

**실패 시 조치**

| 증상 | 조치 |
|---|---|
| `Python 3.12 가 없습니다` / `.venv 가 3.12 가 아닙니다` | 3.12 설치. 예전 `backend\.venv`(3.11 등)가 있으면 폴더를 지우고 다시 실행한다. |
| `--no-index` 설치 실패 | 휠이 모자라는 것이다. 오류에 나온 패키지를 `fetch_wheels.ps1`로 다시 받는다. 버전을 바꿨으면 `requirements-model.txt`와 휠을 함께 맞춘다. |
| `torch 가 2.11.0+cpu 가 아닙니다` | torch 휠이 CUDA 빌드이거나 없다. `fetch_wheels`가 PyTorch CPU 저장소에서 받았는지 확인한다. |
| 테스트 실패 | 실패한 모듈 출력을 확인한다. `test_spreadsheet`는 `frontend\dist`가 있어야 통과한다. 1단계(프론트 빌드)가 실패했는데 넘어가지 않았는지 확인한다. |
| PyInstaller 오류 | spec의 `copy_metadata`는 설치된 패키지에만 동작한다. `PackageNotFoundError`면 그 패키지가 venv에 없는 것이니 requirements를 확인한다. |
| `--self-test=imports` 실패 | `release\self-test-imports.json`의 `failures`를 읽는다. `import:<이름>` = 그 모듈이 번들에 없다 → spec의 `hiddenimports`/`collect_all`에 추가. `import:transformers` = 지연 import 누락(`transformers.models.*`)이다. `torch:jit_script_roundtrip` = torch가 소스를 못 읽는 것이니 torch를 `collect_all`로 모았는지 확인하고, 안 되면 collect 방식을 바꾼다. `torch:cuda_build` = CUDA 빌드가 섞였다. 결과 파일이 없으면 exe가 시작도 못 한 것이다(DLL 누락, 백신 차단). 4번의 방법으로 `Start-Process`의 종료 코드를 확인한다. |
| 모델 합치기 실패 | `교체에 실패해 이전 상태로 되돌렸습니다` = 복사와 검사는 통과했지만 기존 폴더를 바꾸지 못했다(백신, 탐색기가 `models\office-bert`를 열고 있음). 기존 모델은 그대로 남는다. `-VerifyOnly`의 `vendor 에 app.py 가 있습니다` = 예전 방식으로 복사한 폴더가 남은 것이니 `merge_model.ps1`로 다시 합친다. `해시가 다릅니다` = 전송 파일이 손상됐다(다시 받는다). `variants.py 를 하나만 찾아야 하는데` = 압축 내용이 예상과 다르다. `requires 에 있는 파일이 없습니다` = engine.json과 실제 파일 목록이 어긋난 것이니 보고한다(수정하지 않는다). 종료 코드 3/4는 5번을 본다. |
| iscc 실패 | `Korean.isl` 오류는 Inno Setup 버전이 낮은 것이다(공식 한국어는 6.3.0부터). `AppVersion 이 없습니다`는 iscc를 직접 돌릴 때 `/DAppVersion=x.y.z`를 빠뜨린 것이다. `CreateCustomForm` 관련 컴파일 오류가 나면 Inno Setup 버전과 오류 줄을 보고한다(6.6.0 전후로 인자가 다르며 setup.iss가 `#if Ver >= 0x06060000`으로 나눈다). |
| `Setup.exe 가 1.8GiB 를 넘었습니다` | 10번을 따른다. 상한 1.8GiB(1,932,735,283바이트)는 M1 측정 전의 **잠정값**이다. |

### 2-1-1. 휠 무결성 (`--require-hashes`, 선택)

휠을 받을 때(`fetch_wheels`)와 오프라인 설치 사이에 파일이 바뀌지 않았는지 해시로 잠글 수 있다. **해시 잠금 파일을 만들려면 네트워크가 필요해서 아직 만들지 않았고 실행도 하지 않았다.** 절차:

1. 인터넷 PC에서 휠을 받은 뒤(`fetch_wheels.ps1`), 받은 폴더의 휠마다 해시를 구한다: `python -m pip hash <휠 파일>` 또는 `Get-FileHash -Algorithm SHA256`.
2. `backend\requirements-build.txt`의 각 줄 아래에 `--hash=sha256:<값>`을 붙인 잠금 파일(예: `requirements-build.lock.txt`)을 만든다. **전이 의존성까지 모두** 적어야 하고 pip가 하나라도 해시가 없으면 거부한다.
3. 빌드 PC에서 `python -m pip install --no-index --find-links wheels\win_amd64 --require-hashes -r requirements-build.lock.txt`로 설치한다. 잠금 파일은 사람이 검토한 뒤 저장소에 커밋한다.
4. 휠을 다시 받으면(버전 변경 포함) 잠금 파일도 다시 만든다.

기대 결과: 해시가 다른 휠이 있으면 설치가 거부된다. 실패 시 조치: 거부된 패키지를 다시 받아 해시를 갱신하기 전에, 받은 경로와 파일 변조 여부부터 확인한다.

### 2-2. CI (승인 후에만)

`.github/workflows/windows-build.yml`은 만들어 두기만 했다. **private 저장소**를 만들고, 승인을 받은 뒤 `workflow_dispatch`로 실행한다. 순서는 3.12 → 프론트 → pip → 스텁 테스트 전체 → offline_audit → PyInstaller → `--self-test=imports` 필수 통과 → 모델이 없는지 가드 → dist zip(artifact, 보관 1일)이다. 모델, 모델 팀 코드, 샘플 데이터, 큰 파일, 열 수 없는 경로(한글 파일명 포함)가 저장소에 있으면 첫 스텝에서 실패한다. 트리거는 `workflow_dispatch`뿐이다(push로 자동 실행되지 않는다). actions는 태그로 적혀 있어 **커밋 SHA 고정이 필요하다(승인 후 확인)**. CI 산출물에는 모델이 없으므로 설치파일은 로컬에서 만든다.

**기대 결과**: 모든 스텝이 초록이고 artifact `voc-masker-dist-no-model`이 하루 동안 남는다. **실패 시 조치**: 가드 스텝이 지목한 파일을 추적에서 뺀다. 나머지는 로컬 빌드의 같은 단계 조치와 같다.

---

## 3. 설치 (비관리자 계정, 한글 사용자명 경로)

1. 대상 PC에 **관리자 권한이 없는** 계정으로 로그인한다. 한글 사용자명 계정(예: `C:\Users\홍길동`)에서 한 번, 영문 계정에서 한 번 한다.
2. 설치파일을 실행한다. 설치 위치 기본값은 `%LOCALAPPDATA%\Programs\VOC Masker`다.
3. 설치는 항상 현재 사용자 권한으로 진행된다. 관리자로 설치할지 묻는 창은 없다(`{localappdata}`가 관리자 프로필을 가리키는 것을 막으려고 뺐다). 그런 창이 뜨면 `setup.iss`에 Overrides 옵션이 다시 들어간 것이니 보고한다.
4. 한 번은 설치 폴더를 한글과 공백이 든 경로(예: `D:\민원 마스킹`)로 바꿔 설치해 본다.
5. 설치 후 확인:
   ```powershell
   $app = "$env:LOCALAPPDATA\Programs\VOC Masker"
   Test-Path "$app\voc-masker.exe"
   Test-Path "$app\models\office-bert\vendor\variants.py"          # 모델 포함 설치파일일 때
   Test-Path "$app\models\office-bert\ner_trained_20261109\model_int8_script.pt"
   (Get-ChildItem $app -Recurse -File | Measure-Object Length -Sum).Sum / 1MB   # 설치 크기(MB) -> 7번
   ```
6. 한글 경로 점검: 앱을 실행해 처리까지 마친 뒤 아래를 확인한다.
   ```powershell
   $d = "$env:LOCALAPPDATA\voc-masker"
   Get-ChildItem $d, "$d\logs" | Select-Object Name
   # 로그와 self-test.json 에 사용자명·파일명이 없어야 한다 (0건)
   # 한글 사용자명이 UTF-8 로 기록됐을 수 있으니 인코딩을 지정하고, 계정 이름과 프로필 폴더 이름을 둘 다 찾는다
   foreach ($name in @($env:USERNAME, (Split-Path $HOME -Leaf)) | Select-Object -Unique) {
       Select-String -Path "$d\logs\*" -Pattern $name -SimpleMatch -Encoding UTF8
   }
   ```

**기대 결과**
- UAC(관리자 승인) 창이 뜨지 않고 설치가 끝난다. 시작 메뉴에 바로 가기가 생긴다.
- 한글 사용자명, 공백과 한글이 든 설치 폴더에서도 앱이 켜지고 `/api/health`가 응답한다.
- 데이터 폴더가 `%LOCALAPPDATA%\voc-masker`에 생긴다. 로그에는 파일명, 경로, 원문이 없다.
- 제어판(설정 > 앱)에서 제거 항목이 보인다.
- 콘솔 창이 없다. 브라우저를 닫아도 `voc-masker.exe` 는 작업 관리자에 남아 있고, 화면의 전원 아이콘(**프로그램 종료**)을 누르면
  사라진다. 켜진 상태에서 다시 실행하면 두 번째 `voc-masker.exe` 가 생기지 않고 같은 화면이 열린다.
  (CI 의 `installer/e2e_ui.py` 7번 단계가 이 세 가지를 자동으로 확인한다)

**실패 시 조치**
- 설치가 관리자 승인을 요구하면 `setup.iss`의 `PrivilegesRequired=lowest`가 빠졌는지 확인한다.
- 한글 경로에서 모델 로드가 실패하면(`--self-test=engine` 결과의 `engine.reason`) 어댑터/모델 팀 코드의 경로 처리 문제일 수 있다. 어디서 실패했는지와 경로 형태(한글/공백/드라이브)만 기록해 보고한다. 모델 코드는 직접 고치지 않는다.
- 데이터 폴더가 네트워크 경로로 잡히면(`/api/health`의 `problems`) 로컬 디스크를 쓰도록 `VOCMASK_DATA_DIR`을 지정하거나 프로필 위치를 확인한다.

### 3-2. 제거 검증 (체크박스 4조합과 `/VERYSILENT`)

제거는 시작 전에 실행 중인 `voc-masker.exe`가 있는지 보고, 있으면 "프로그램을 종료한 뒤 다시 실행해 달라"는 안내를 띄우고 제거하지 않는다. 데이터 삭제는 `[UninstallDelete]`가 아니라 제거 마지막 단계(`usPostUninstall`)의 코드가 하며, `%LOCALAPPDATA%\voc-masker` 아래로 한정한다. 케이스마다 **처리와 다운로드를 한 번 한 상태**에서 새로 설치하고 제거한다.

| 케이스 | 제거 방법 | `%LOCALAPPDATA%\voc-masker` 아래에 남아야 하는 것 | 없어져야 하는 것 |
|---|---|---|---|
| A. 기본(작업 체크, 이력 해제) | 제거 > 기본 선택 그대로 제거 | `app.db`(와 있으면 `app.db-wal`, `app.db-shm`, `app.db.bak-*`) | `work`, `uploads`, `outputs`, `logs` |
| B. 둘 다 체크 | 둘 다 체크 | 아무것도 없다. 데이터 폴더 자체가 사라진다 | 전부 |
| C. 작업 해제, 이력 체크 | 작업 해제, 이력 체크 | `work`, `uploads`, `outputs`, `logs` | `app.db*` |
| D. 둘 다 해제 | 둘 다 해제 | 전부 남는다 | 없음 |
| E. `/VERYSILENT` | `"%LOCALAPPDATA%\Programs\VOC Masker\unins000.exe" /VERYSILENT` | A와 같다(작업 데이터 삭제, `app.db` 보존) | A와 같다 |

확인 명령: `Get-ChildItem "$env:LOCALAPPDATA\voc-masker" -Recurse | Select-Object FullName`. 모든 케이스에서 설치 폴더(`{app}`)가 사라지고, `%LOCALAPPDATA%\voc-masker` **밖의** 파일은 건드려지지 않아야 한다. 제거를 취소하면 아무것도 지워지지 않는다.

**앱이 켜져 있을 때 제거**: 위 안내가 뜨고 제거되지 않는 것이 정상이다. 앱을 끈 뒤 다시 한다. 앱이 꺼진 줄 알았는데 안내가 계속 뜨면 작업 관리자에서 `voc-masker.exe`(다른 사용자 세션 포함)를 확인한다. 안내를 건너뛰고 제거가 진행된 경우 잠긴 `app.db`·`work\*.db`는 지워지지 않고, 제거 끝에 "다음 항목을 지우지 못했습니다" 창이 남은 경로를 알려 준다. 그때는 앱과 탐색기를 닫고 그 경로를 직접 지운다(`/VERYSILENT`에서는 창이 없으므로 케이스 E 뒤에 위 확인 명령으로 직접 본다). 앱 쪽 실행 중 표식(뮤텍스)은 앱 코드 범위라 아직 없다.

---

## 4. 백신 첫 실행 검사 시간과 SmartScreen

서명하지 않은 exe는 백신이 처음 실행할 때 오래 검사하거나 SmartScreen이 경고할 수 있다. **설치 직후 첫 실행부터 `/api/health`가 응답할 때까지**를 잰다.

```powershell
$exe = "$env:LOCALAPPDATA\Programs\VOC Masker\voc-masker.exe"
$sw = [Diagnostics.Stopwatch]::StartNew()
$p = Start-Process -FilePath $exe -ArgumentList '--no-browser','--port','8777' -PassThru
$ready = $null
while ($sw.Elapsed.TotalMinutes -lt 15) {
    try {
        $h = Invoke-RestMethod -Uri 'http://127.0.0.1:8777/api/health' -TimeoutSec 2
        if (-not $ready) { $ready = $sw.Elapsed.TotalSeconds; "health 응답: {0:N1}초" -f $ready }
        if ($h.engine.loaded -or $h.engine.error) { "엔진 loaded={0} load_ms={1} error={2} ({3:N1}초)" -f $h.engine.loaded,$h.engine.load_ms,$h.engine.error,$sw.Elapsed.TotalSeconds; break }
    } catch { }
    Start-Sleep -Milliseconds 500
}
```

1. 설치 직후 **첫 실행**을 잰다(백신 검사가 가장 오래 걸리는 시점).
2. 앱을 종료하고(작업 관리자 또는 `Stop-Process -Name voc-masker`) **두 번째 실행**을 잰다.
3. 실행 때 SmartScreen/백신 경고가 떴는지, 어떤 문구였는지, 사용자가 취할 수 있는 조치("추가 정보 > 실행")가 무엇이었는지 적는다.

**기대 결과**: 두 번 모두 `/api/health`가 응답한다. 첫 실행이 두 번째보다 눈에 띄게 느리면 백신 검사 시간이다. 두 값을 7번 표에 적는다.

**실패 시 조치**
- 경고로 실행이 막히면 사내 보안 담당에 **예외 등록**을 요청한다(서명 인증서가 없다). 요청 시 설치 폴더와 `voc-masker.exe`를 알린다.
- 응답이 안 오면 exe를 직접 실행해 종료 코드를 본다. 백신이 격리했다면 설치 폴더에서 exe/DLL이 사라져 있다. 이 경우 예외 등록 없이는 진행할 수 없다.
- 첫 실행 시간이 매우 길면(판단 기준은 11번) 설치 폴더의 실시간 검사 제외를 요청하고, 그래도 안 되면 결과를 기록해 사용자 결정으로 올린다.

---

## 5. 오프라인 `--self-test=engine`과 `/api/health` 엔진 이름

**먼저 네트워크를 끊는다**(랜선을 뽑거나 네트워크 어댑터를 끈다). 그다음:

```powershell
$exe = "$env:LOCALAPPDATA\Programs\VOC Masker\voc-masker.exe"
$out = "$env:TEMP\voc-self-test.json"
$p = Start-Process -FilePath $exe -ArgumentList '--self-test=engine','--out',"`"$out`"" -Wait -PassThru
"종료 코드: $($p.ExitCode)"
Get-Content $out -Raw -Encoding UTF8
```

windowed exe는 콘솔에 아무것도 쓰지 않으므로 종료 코드와 JSON으로만 판단한다. `--out`을 생략하면 `%LOCALAPPDATA%\voc-masker\logs\self-test.json`에 쓴다.

종료 코드: 0 통과, 1 사용법 오류, 2 import·CPU 빌드 점검 실패, 3 쓸 수 있는 엔진 없음, 4 엔진 적재·탐지 실패.

**기대 결과 (JSON)**
- `exit_code` 0, `engine.selected`가 `office-bert`, `engine.span_types`에 `phone`이 있다(고정 문장 하나의 탐지. 이름은 못 잡을 수 있다).
- `torch.version`이 `2.11.0+cpu`, `torch.cuda`가 `null`.
- `torch.qengine`: `fbgemm`일 것으로 **추정**한다. **Windows에서 확인 필요.** 값을 7번 표에 적는다. `none`이 나오거나 `Unknown qengine` 오류가 나면 Windows에서도 INT8 모델이 안 읽히는 것이므로 즉시 보고한다(Mac 우회 코드는 자가 점검 안에서만 쓰이며 Windows에서는 동작하지 않는다. 결과의 `engine.qengine_workaround`가 있으면 우회가 쓰인 것이다).
- `torch.cpu_capability`(i5-9600K는 AVX2 지원), `torch.num_threads`(기대 4), `torch.num_interop_threads`(기대 1). 이 값은 detect를 실행한 작업 스레드에서 잰 것이다. 값이 기대와 다르면 7번 표에 적고 보고한다.
- `engine.load_ms`, `warmup_ms`, `detect_ms`를 7번 표에 적는다.
- 앱을 켠 뒤 `Invoke-RestMethod http://127.0.0.1:8777/api/health`의 `engine.name`이 `office-bert`이고, 워밍업이 끝나면 `engine.loaded`가 `true`다. 더미 엔진(`regex-dummy`)이면 모델이 등록되지 않은 것이다.
- 이 단계 내내 네트워크가 끊겨 있어도 성공한다(오프라인 환경변수 `HF_HUB_OFFLINE` 등은 `run.py`가 켠다).

**실패 시 조치**

| 증상 | 조치 |
|---|---|
| 종료 코드 3 | `engine.candidates[].error`를 본다. `필수 파일 없음`이면 모델 폴더가 합쳐지지 않은 것이다(모델 없는 설치파일이면 `models\office-bert`에 모델을 복사). `engine.json`의 `requires` 목록과 실제 파일이 어긋나면 보고한다. |
| 종료 코드 4 | `engine.error`와 `engine.reason`을 본다. `FileNotFoundError`는 가중치 파일 누락, `RuntimeError`의 CPU 설정 문구는 프로그램을 닫고 다시 실행, 한글 경로면 3번의 조치. 4가 나오면서 `imports_after_engine`에 실패 항목이 있으면 번들 문제다. |
| 종료 코드 2 | 2번의 `--self-test=imports` 실패 조치와 같다. |
| `no_spans` | 고정 문장에서 아무것도 못 찾았다. 모델은 수정하지 않으므로 JSON을 보존하고 보고한다. |
| 결과 파일이 없다 | exe가 시작하지 못했다(백신, DLL). 4번 참고. |

---

## 6. E2E 시나리오: 300행 엑셀

준비: 300행 엑셀 1개. **실제 민원 데이터는 사내 승인 없이 쓰지 않는다.** 샘플이 없으면 개인정보가 없는 합성 파일(열: 접수번호, 성명, 제목, 질문, 답변, 처리상태. 제목·질문에 이름, 전화번호, 이메일, 승차권번호, 주소 형태의 가짜 값)을 만든다. 열 이름이 실제 양식과 다를 수 있으므로(M3) 실제 파일을 받게 되면 같은 절차를 한 번 더 한다. 보관 정책은 먼저 **"즉시"**로 바꾼다(화면의 보관 설정, 또는 `PUT /api/settings/retention`에 `{"policy":"immediate"}`).

| 단계 | 할 일 | 기대 결과 |
|---|---|---|
| 1 | 앱을 켜고 엑셀을 올린다 | 확인 화면에 열 목록과 판정이 나온다. 제목·질문 열이 모두 있으면 고정 양식으로 인식한다. 둘 중 하나라도 못 찾으면 `form_mismatch` 경고가 뜬다(M3 확인 근거로 기록). |
| 2 | 열 판정을 확인하고 시작한다 | 진행률(칸 수)이 오르고 **남은 시간(ETA)**이 표시된다. 처음에는 "계산 중"일 수 있다. |
| 3 | 처리 도중(예: 40~60%) 앱을 강제 종료한다(작업 관리자에서 `voc-masker` 종료) | 앱이 사라진다. 데이터 폴더의 작업 DB는 남는다. |
| 4 | 앱을 다시 켠다 | 작업 목록에 이전 작업이 보이고, 처리 중(running)으로 남지 않고 이어하기가 가능한 상태로 표시된다. |
| 5 | **이어하기**를 누른다 | 이미 끝난 칸은 다시 처리하지 않고 이어서 진행한다. 완료 칸 수가 줄지 않는다. |
| 6 | 완료 후 검수 화면(전체 항목)을 연다 | 탐지 결과를 확인, 수정, 추가, 해제할 수 있다. 검수 활동은 보관 기한을 연장한다. |
| 7 | 다운로드(개별, 통합본, ZIP 중 하나 이상) | 검수 확인이 필요한 항목이 남아 있으면 다운로드가 막히고 이유가 표시된다. 해소하면 내려받아진다. 파일명 규칙은 이전과 같다. |
| 8 | **재출력**(같은 작업을 다시 열어 다시 다운로드) | 같은 내용이 내려받아진다. |
| 9 | 보관 정책 확인: 첫 다운로드로부터 **10분 + 정리 주기(최대 60초)** 뒤 작업을 다시 연다 | 410 응답/"삭제된 작업" 문구가 나온다. 9분대까지는 열린다. `%LOCALAPPDATA%\voc-masker\work`, `uploads`, `outputs`에 그 작업 파일이 없다. 처리 이력(app.db)은 남는다. |

결과의 모델 특성도 같이 기록한다: 제목·질문 외 열이 원문 그대로인지, 못 잡은 유형(예시 이름, 차량번호 형식 등)이 무엇인지(**유형만** 적고 원문은 적지 않는다).

**실패 시 조치**
- 열 인식이 안 되면(`form_mismatch`) 실제 열 이름을 기록해 보고한다(M3). 확인 화면에서 열 판정을 직접 바꿔 진행할 수 있다.
- 이어하기가 안 되거나 작업이 보이지 않으면 `/api/health`의 `problems`와 `%LOCALAPPDATA%\voc-masker\logs\voc-masker.log`의 `event=` 줄을 본다(원문은 없다).
- 9번에서 10분이 지났는데 파일이 남아 있으면 `GET /api/data`의 `purge_failed`와 `items[].purge_state`를 본다. 파일 잠금이면 8번이다. 정리 주기 때문에 최대 약 1분 늦을 수 있다.
- 처리가 지나치게 느리면 11번을 따른다.

---

## 7. 실측표

Mac 참고값은 **Windows 수치가 아니다.** Windows 칸을 채운다.

| 항목 | 측정 방법 | Mac 참고 | Windows 실측 |
|---|---|---|---|
| 설치 크기 (MB) | 3번의 `Get-ChildItem ... Measure-Object` | 해당 없음 | |
| Setup.exe 크기 (MB) | `release\build-size.log` | 해당 없음 | |
| 번들(onedir) 크기 (MB) | `release\build-size.log` | 해당 없음 | |
| 첫 실행 → health 응답 (초) | 4번 스크립트, 설치 직후 | 해당 없음 | |
| 두 번째 실행 → health 응답 (초) | 4번 스크립트 | 해당 없음 | |
| 첫 로드(엔진 `load_ms`, `warmup_ms`) | 5번 JSON 또는 `/api/health` | 워밍업 약 3.6초 | |
| torch qengine / cpu_capability / 스레드(intra, interop) | 5번 JSON | qnnpack(우회) / DEFAULT / 4, 1 | |
| 300행 처리 시간 (초) | 화면의 시작~완료, 또는 로그 `event=job_finished elapsed_ms=` | 55초(합성, 4스레드) | |
| 칸당 p95 (ms) | 아래 스크립트(배치 평균의 p95 근사) | | |
| 피크 Working Set (MB) | 아래 스크립트 | 피크 RSS 약 1,800MB | |
| 유형별 score 분포(집계만) | 검수 화면에서 유형별 개수와 낮은 score 구간을 집계해 적는다(원문 금지). 검수 기준표 조정(A4)의 근거로 쓴다 | | |

칸당 p95 (로그의 `batch_done cells=N ms=M`에서 배치당 평균 ms를 구해 p95):

```powershell
$log = "$env:LOCALAPPDATA\voc-masker\logs\voc-masker.log"
$per = Select-String -Path $log -Pattern 'event=batch_done' | ForEach-Object {
    if ($_.Line -match 'cells=(\d+) ms=(\d+)') { [double]$Matches[2] / [double]$Matches[1] }
} | Sort-Object
"배치 수 {0}, p50 {1:N0}ms, p95 {2:N0}ms" -f $per.Count, $per[[int]($per.Count*0.5)], $per[[math]::Min($per.Count-1,[math]::Ceiling($per.Count*0.95)-1)]
```

피크 Working Set (처리하는 동안 다른 창에서 실행하고 끝나면 Ctrl+C):

```powershell
$peak = 0
while ($true) {
    $p = Get-Process voc-masker -ErrorAction SilentlyContinue
    if ($p) { $m = ($p | Measure-Object PeakWorkingSet64 -Maximum).Maximum / 1MB; if ($m -gt $peak) { $peak = $m; "피크 {0:N0} MB" -f $peak } }
    Start-Sleep -Seconds 1
}
```

**기대 결과**: 모든 칸이 채워진다. 8GB PC에서 피크가 얼마까지면 허용인지는 아직 정해지지 않았다(M2). 이 표가 그 근거가 된다.
**실패 시 조치**: 로그에 `batch_done`이 없으면 로그 폴더가 다른 곳이다. `/api/health`의 `data_dir`와 `VOCMASK_LOG_DIR` 설정을 확인한다.

---

## 8. Windows 파일 잠금: `purge_pending`이 생기고 이후 해소되는지

Windows는 열려 있는 파일을 지우지 못한다. 삭제가 실패하면 그 작업은 `purge_state = pending`이 되고 다음 정리 때 다시 시도해야 한다.

1. 6번처럼 작업 하나를 완료하고 다운로드까지 해서 산출물이 `%LOCALAPPDATA%\voc-masker\outputs\<작업>`에 있게 한다.
2. 산출물 하나를 **잠근다**(엑셀로 열어 두거나, 다음처럼 PowerShell에서 독점으로 연다).
   ```powershell
   $f = Get-ChildItem "$env:LOCALAPPDATA\voc-masker\outputs" -Recurse -File | Select-Object -First 1
   $lock = [IO.File]::Open($f.FullName, 'Open', 'Read', 'None')   # 닫지 않고 둔다
   ```
3. 작업을 수동 삭제한다(작업 목록의 삭제, 또는 `DELETE /api/jobs/<id>/data`).
4. `GET /api/data`를 본다.
5. 잠금을 푼다(`$lock.Dispose()` 또는 엑셀 닫기). 정리 주기(기본 60초)를 기다린다.

**기대 결과**
- 3번에서 "일부 파일을 지우지 못했습니다. 다음 정리 때 다시 시도합니다"(409, 코드 `E_PURGE_PARTIAL`)가 나온다. 처리 도중 오류로 앱이 죽지 않는다.
- 4번에서 `purge_failed`가 1 이상이고 해당 항목의 `purge_state`가 `pending`이다. 화면에 "삭제 실패 n건" 문구가 있으면 같이 확인한다(화면 구현 상태에 따라 없을 수 있다).
- 5번 뒤 한두 주기 안에 해당 작업이 사라지고 `purge_failed`가 0이 된다. 로그에 `event=purge_failed`가 남았다가 이후 `event=retention_sweep`에서 해소된다.

**실패 시 조치**: 잠금을 풀어도 `pending`이 남으면 로그의 `event=purge_failed code=`를 확인하고, 앱을 종료한 뒤 해당 작업 폴더가 다른 프로그램(백신, 탐색기 미리보기, 클라우드 동기화)에 잡혀 있는지 본다. 앱을 다시 켜면 시작 때 한 번 더 정리한다. 계속 안 지워지면 `GET /api/data`의 항목과 `DELETE /api/data`(전체 삭제)로 확인하고, 직접 파일을 지우는 것은 마지막 수단이다.

---

## 9. 마이그레이션 롤백 절차

앱 DB(`app.db`)와 작업 DB는 시작할 때 자동으로 새 버전으로 올라간다. 올리기 전에 `app.db`를 `app.db.bak-v{버전}`으로 백업하고, 성공하면 백업을 지운다. 실패하면 롤백하고 **백업을 남기며**, 화면의 시작 문제(`/api/health`의 `problems`)와 로그의 `event=migration_failed`에 코드가 남는다.

**이전 버전(0.8.0)으로 되돌릴 때**
1. 앱을 완전히 종료한다(작업 관리자에서 `voc-masker`가 없는지 확인).
2. 데이터 폴더 `%LOCALAPPDATA%\voc-masker`를 통째로 복사해 둔다.
3. `app.db.bak-v{n}`이 있으면 `app.db`로 덮어쓴다(`Copy-Item app.db.bak-v1 app.db -Force`). `app.db-wal`, `app.db-shm`이 있으면 지운다.
4. 0.8.0 설치파일로 다시 설치하고 실행한다.
5. 백업이 없으면(성공한 경우) 0.8.0은 새로 추가된 열을 무시하므로 그대로 동작한다. 단 v3 이후 업로드 파일명은 `file#n`으로 보인다.

**기대 결과**: 이전 버전에서 처리 이력이 보이고 새 오류가 없다. **실패 시 조치**: 그래도 열리지 않으면 2번에서 복사해 둔 폴더로 되돌리고 `problems` 문구와 `migration_failed` 줄을 보고한다. 새 버전에서 만든 작업 DB를 이전 버전이 거부할 수 있다(미래 버전 거부 동작). 그 작업은 새 버전에서만 열린다.

**작업 DB v3(검수 플래그 정규화)는 되돌릴 수 없다.** 새 버전이 한 번 연 작업 DB(`user_version=3`)를 v2까지 아는 이전 앱이 열면 `FutureSchemaError`로 거부한다. 다운그레이드가 꼭 필요하면 (1) 새 버전에서 필요한 결과를 먼저 다운로드해 두고, (2) 해당 작업의 `work\{작업번호}.db`는 이전 버전에서 열 수 없으므로 보관 정책에 따라 삭제되도록 두거나 사용자가 삭제하고, (3) 그 뒤에 이전 버전을 설치한다. 작업 DB를 직접 고쳐서 되돌리는 방법은 지원하지 않는다.

---

## 10. DiskSpanning 대안 (Setup.exe가 1.8GiB를 넘을 때)

`build_windows.bat`이 Setup.exe가 1.8GiB(1,932,735,283바이트, 이진 단위)를 넘으면 실패한다. **이 상한은 M1 측정 전의 잠정값**이다. 실측 뒤 정한다. 넘었을 때의 선택지:

| 선택지 | 방법 | 대가 |
|---|---|---|
| DiskSpanning | `installer\setup.iss`의 `;DiskSpanning=yes`에서 `;`를 지우고 `DiskSliceSize=1800000000`(10진 바이트. 위의 1.8GiB 상한과 단위가 다르다)을 더한 뒤 다시 빌드한다. `release`에 `.exe` 하나와 `-1.bin`, `-2.bin`…이 생긴다 | **"설치파일 하나"가 아니게 된다.** 파일을 모두 같은 폴더에 두고 옮겨야 한다. 사용자 결정이 필요하다 |
| 모델 분리 | `WithModel` 없이 설치파일을 만들고 모델 폴더를 따로 전달해 `{설치폴더}\models\office-bert`에 복사한다 | 설치 후 수작업이 하나 늘어난다 |
| 번들 줄이기 | spec에서 쓰지 않는 torch 하위 패키지를 제외하고 `--self-test=imports`와 `--self-test=engine`으로 회귀를 확인한다 | 누락 위험이 있다. 반드시 두 점검을 다시 통과시킨다 |

크기 상한 기준은 측정(7번)과 함께 사용자가 정한다. Inno Setup 설치파일은 2GB 부근에서 단일 파일의 한계가 있다고 알려져 있으니 그 아래에서 상한을 정한다(Windows에서 확인 필요).

**기대 결과**: 선택한 방법으로 `build_windows.bat` 8단계가 통과한다(DiskSpanning이면 상한 검사 방식도 함께 바꿔야 한다). **실패 시 조치**: 선택지를 바꾸거나 사용자 결정을 요청한다.

---

## 11. 300행이 10분을 넘을 때의 판단 기준

목표는 "300행 10분 이내"이고 **실측 전이다.** 초과하면 기준을 완화하고 진행률, 남은 시간, 이어하기로 보완한다(사용자 결정). 아래 순서로 판단한다. (아래 구간 숫자는 잠정 제안이며 사용자가 확정한다.)

| 측정값 | 판단 | 조치 |
|---|---|---|
| 10분 이내 | 목표 달성 | 7번 표만 기록한다 |
| 10~20분 | 목표 초과, 기능은 정상 | ETA 표시와 이어하기가 6번대로 동작하는지 확인한다. 기준 완화 여부는 사용자 결정으로 올린다 |
| 20분 초과, 또는 칸당 p95가 평균의 몇 배 | 원인 조사 필요 | 아래 점검 후에도 줄지 않으면 사용자 결정 |

원인 점검(각 항목을 바꿔 가며 7번 표에 기록):
1. **엔진 입력이 제목·질문뿐인지**: 고정 양식 정책이 켜져 있고 열이 인식됐는지 확인한다(`form_mismatch`가 있으면 전체 열이 엔진에 들어가 느려진다).
2. **스레드**: `--self-test=engine`의 `num_threads`가 4(engine.json 값)인지. i5-9600K는 6코어이므로 값을 올리는 것은 모델 설정 변경이라 직접 바꾸지 않고 보고한다.
3. **백신 실시간 검사**: 처리 중 CPU를 백신이 쓰는지(작업 관리자), 설치 폴더와 데이터 폴더의 검사 제외를 요청한다.
4. **메모리 부족**: 피크 Working Set이 PC 메모리에 근접해 스왑이 생기는지. 다른 프로그램을 닫고 다시 잰다.
5. **첫 로드 vs 처리**: 처리 시간이 아니라 첫 로드가 대부분이면 4번의 백신 검사 시간 문제다.

**기대 결과**: 측정값, 병목으로 짐작되는 항목, 시도한 조치와 효과가 표에 남는다. **실패 시 조치**: 위를 해도 20분을 넘으면 결과를 가지고 기준 완화 또는 엔진 입력 축소 범위를 사용자와 정한다.
