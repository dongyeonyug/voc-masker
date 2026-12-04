# 개발자용 안내 — Windows에서 받아서, 고치고, `.exe` 다시 만들기

이 저장소를 clone하면 **코드와 빌드 스크립트는 전부 들어 있습니다.** 들어 있지 않은 것은 **모델**뿐이고,
모델은 이 저장소의 **Release `model-v1`** 에 있습니다. 저장소에 접근할 수 있으면 모델도 받을 수 있으니
별도로 전달받을 것은 없습니다.

체크리스트(`docs/TESTER_CHECKLIST.md`)는 "설치해서 써 보는 사람"용이고, 이 문서는 "고치는 사람"용입니다.
빌드·설치·오프라인 확인의 자세한 절차와 실측표는 `docs/WINDOWS_RUNBOOK.md` 에 있습니다.

## 반드시 지킬 것
- **모델 팀의 코드와 가중치(`vendor/`, `*.pt`)는 고치지 않습니다.** git 에도 올리지 않습니다(`.gitignore` 와 CI 가드가 막습니다).
- **실제 개인정보가 든 엑셀을 저장소에 넣지 않습니다.** 테스트용 가짜 파일만 `backend/tests/fixtures/` 에 둡니다.
- **저장소를 공개로 바꾸지 않습니다.** 설치파일 빌드는 비공개가 아니면 스스로 멈춥니다.
- `main` 에 바로 올리지 말고 **브랜치를 만들어 올립니다.** 확인한 뒤 합칩니다.

## 1. 준비물 (한 번만)
| 도구 | 버전 | 비고 |
|---|---|---|
| Git | 최신 | |
| Python | **3.12 (64비트)** | `py -3.12 --version` 이 되어야 합니다. 3.13 이상은 쓰지 않습니다 |
| Node.js | 20 LTS | |
| Inno Setup | **6.3 이상** | 설치파일(`.exe`)을 만들 때만 필요. 한국어 파일(`Korean.isl`)이 들어 있는 버전 |
| GitHub CLI (`gh`) | 선택 | 모델 조각을 명령 한 줄로 받을 때 |

인터넷이 필요합니다. 처음 빌드할 때 `npm` 패키지와 `torch`(CPU 버전, 수백 MB)를 받습니다.
설치된 프로그램을 쓰는 PC에는 인터넷이 필요 없습니다.

## 2. 저장소와 모델 받기
```powershell
git clone https://github.com/dongyeonyug/voc-masker.git
cd voc-masker
```
비공개 저장소라 처음에는 GitHub 로그인이 필요합니다(`gh auth login` 또는 브라우저 로그인).

모델 조각(2개, 약 320MB)을 저장소 **밖의** 폴더로 받습니다.
```powershell
gh release download model-v1 --repo dongyeonyug/voc-masker --pattern "model.part*" --dir C:\voc-model
```
`gh` 가 없으면 저장소 페이지 → **Releases** → `model-v1` 에서 `model.part001`, `model.part002` 를 브라우저로 받아
같은 폴더에 두세요. 이어 붙인 파일의 해시는 `installer\model.sha256` 과 대조되며 다르면 빌드가 멈춥니다.

## 3. 개발 환경 만들기 (한 번만)
```powershell
py -3.12 -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install --upgrade pip
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements-build.txt
cd frontend; npm ci; cd ..
```
`requirements-build.txt` 는 `torch 2.11.0+cpu` 를 PyTorch CPU 저장소에서 받습니다. 끝나면 확인:
```powershell
backend\.venv\Scripts\python.exe -c "import torch; print(torch.__version__, torch.version.cuda)"
# 2.11.0+cpu None  이어야 합니다
```

## 4. 고치는 루프
### 4-1. 소스로 바로 실행 (가장 빠름)
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Start-Web.ps1
```
화면을 빌드하고 `http://127.0.0.1:8777/` 로 서버를 띄웁니다. 모델이 없으면 **더미 엔진**(정규식만)으로 돌며
화면에 경고가 보입니다. 실제 모델로 보려면 모델을 `models\office-bert` 에 합칩니다(git 에는 올라가지 않습니다).
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\installer\merge_model.ps1 -PartsDir C:\voc-model
```
서버를 다시 켤 때는 `.\Start-Web.ps1 -Restart` 를 씁니다. 화면(`frontend\src`)만 고칠 때는 `cd frontend; npm run build` 후 새로고침해도 됩니다.

### 4-2. 자동 테스트
```powershell
$env:PYTHONUTF8 = "1"          # 한글·기호 출력이 cp949/cp1252 콘솔에서 깨지지 않게
$env:VOCMASK_FIXED_FORM = "1"
cd backend
.venv\Scripts\python.exe -m unittest discover -s tests -t .
cd ..\frontend; npm test
```
`test_m8` 은 `VOCMASK_FIXED_FORM=0` 으로도 한 번 더 돌려야 합니다(CI 가 그렇게 합니다).

### 4-3. 설치파일까지 만들기
```powershell
installer\build_windows.bat C:\voc-model
```
프런트 빌드 → 의존성 → 테스트 → 오프라인 감사 → PyInstaller 번들 → import 점검 → **모델 합치기와 실제 모델 점검** → Inno Setup 순서로 하고,
하나라도 실패하면 멈춥니다. 결과: `release\민원마스킹_설치_0.8.0.exe`. 모델 없이 번들까지만 보려면
`set "SKIP_ISCC=1"` 후 인자 없이 실행합니다.

### 4-4. 설치한 프로그램을 끝까지 점검
설치파일을 설치한 뒤(또는 번들 폴더에서) 가짜 엑셀을 처리해 봅니다. 서버 시작, 화면 파일, 열 판정, 작업 실행, 검증,
다운로드, 결과에 전화번호가 남지 않았는지를 자동으로 확인합니다.
```powershell
backend\.venv\Scripts\python.exe installer\e2e_smoke.py --exe "%LOCALAPPDATA%\Programs\VOC Masker\voc-masker.exe" --require-model
```
모델 없는 번들이면 `--allow-dummy` 를 씁니다. 화면 조작(열·행 크기, 다운로드)과 **종료 버튼·중복 실행 방지**는 `installer\e2e_ui.py`(Playwright, Edge)가 확인합니다. 사람이 직접 눌러 보는 항목은 `docs/TESTER_CHECKLIST.md` 입니다.

## 5. 올리기와 CI
```powershell
git switch -c fix/설명을-짧게
git add -A
git commit -m "무엇을 왜 고쳤는지"
git push -u origin HEAD
```
GitHub → **Actions** 에서 워크플로를 고른 뒤 **Run workflow** 에서 **내 브랜치** 를 선택하면 Windows 서버에서 돌려 볼 수 있습니다.

| 워크플로 | 하는 일 | 걸리는 시간 |
|---|---|---|
| `windows-build` | 모델 없이 테스트, 번들, 번들 실행 점검 | 약 7분 |
| `windows-installer` | 모델을 받아 합치고 설치파일을 만들고, 설치·실행 점검·제거까지 | 약 12분 |

두 워크플로는 사람이 눌러야만 돕니다. 비공개 저장소의 Windows 빌드는 **저장소 주인 계정의 월 사용 한도**에서 차감되며(Windows 는 2배),
결과 파일은 1일 뒤 지워집니다. 불필요하게 자주 돌리지 마세요.

## 6. Windows에서 이미 겪은 문제 (같은 패턴을 조심)
| 증상 | 원인 | 처리 |
|---|---|---|
| 테스트 끝에서 `PermissionError [WinError 32]` | Windows 는 열려 있는 DB·로그 파일을 지우지 못한다 | 테스트의 임시 폴더는 `ignore_cleanup_errors=True` |
| `UnicodeEncodeError 'charmap'` | 콘솔이 cp949/cp1252 라서 `✓`·한글 출력이 실패한다 | `PYTHONUTF8=1`, 출력 스트림을 UTF-8 로 재설정 |
| `No module named 'resource'`, `time.tzset` 없음 | Mac·Linux 전용 기능 | 윈도우 분기 또는 건너뜀 |
| 경로 비교 실패 | Windows 경로는 `\` | 비교·표시는 `as_posix()` 로 통일 |
| 폴더 이름에 `?` | Windows 파일 이름에 쓸 수 없는 문자 | 테스트에서 윈도우는 제외 |
| `setuptools` 충돌 | torch 2.11.0+cpu 가 `setuptools<82` 요구 | `requirements-model.txt` 에서 80.9.0 으로 고정 |

## 7. 문제가 생기면 볼 곳
- 프로그램 로그: `%LOCALAPPDATA%\voc-masker\logs` (이벤트와 오류 코드만 기록하고 파일명·민원 내용은 적지 않습니다)
- 데이터(작업 파일, 산출물, DB): `%LOCALAPPDATA%\voc-masker`
- 서버 상태: `http://127.0.0.1:8777/api/health` (엔진 이름, 시작 문제 목록)
- 서버 끄기: 화면의 전원 아이콘, 소스 실행이면 `Ctrl+C`. 설치본은 콘솔 창이 없어서 브라우저를 닫아도 계속 떠 있다
- 번들 점검: `voc-masker.exe --self-test=imports --out 결과.json`, `--self-test=engine --out 결과.json`
- CI 실패: 실행 기록의 실패한 단계를 열어 마지막 오류를 봅니다.
