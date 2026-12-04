@echo off
chcp 65001 >nul
REM 윈도우에서 설치파일을 만든다. 어느 폴더에서 실행해도 된다.
REM
REM   installer\build_windows.bat                                 모델 없는 설치파일
REM   installer\build_windows.bat D:\model_parts                  model.part001/002 를 합쳐 모델을 넣은 설치파일
REM   set "WITH_MODEL=1" & installer\build_windows.bat            이미 합쳐 둔 models\office-bert 를 검증(-VerifyOnly)하고 넣는다
REM   set "SKIP_ISCC=1" & installer\build_windows.bat             번들까지만 만든다(Inno Setup 이 없는 PC)
REM
REM   (set 은 반드시 따옴표로 감싼다. 따옴표 없이 & 앞에 쓰면 값 뒤에 공백이 붙어 조용히 무시된다)
REM
REM PyInstaller 는 교차 컴파일을 하지 않는다. 윈도우용 .exe 는 윈도우에서만 만들어진다.
REM 파이썬은 3.12 여야 한다(py -3.12). 절차 전체는 docs\WINDOWS_RUNBOOK.md 를 따른다.
REM
REM 종료 코드 판정: 음수 종료 코드(0xC0000135 DLL 없음, 0xC0000005 등)를 놓치지 않도록
REM errorlevel 숫자 비교(1 이상)를 쓰지 않고 ERRORLEVEL 값을 문자열 0 과 비교한다. 블록 안에서는 || 를 쓴다.

setlocal EnableExtensions
REM 인자는 작업 폴더를 옮기기 전에 전체 경로로 바꾼다
set "MODEL_PARTS="
if not "%~1"=="" set "MODEL_PARTS=%~f1"
if defined MODEL_PARTS if "%MODEL_PARTS:~-1%"=="\" set "MODEL_PARTS=%MODEL_PARTS:~0,-1%"
set "WITHMODEL="
if defined MODEL_PARTS set "WITHMODEL=1"
if defined WITH_MODEL if /i "%WITH_MODEL: =%"=="1" set "WITHMODEL=1"
set "SKIPISCC="
if defined SKIP_ISCC if /i "%SKIP_ISCC: =%"=="1" set "SKIPISCC=1"
pushd "%~dp0.."
set "ROOT=%CD%"
set "RC=1"
REM Setup.exe 상한 1.8GiB = 1.8 x 1024^3 = 1932735283 바이트(이진 단위). setup.iss 의 DiskSliceSize 는 10진 바이트라 값이 다르다.
REM [M1 잠정값] 실측 전 임시 상한이며 M1 측정 뒤 확정한다.
set "MAX_SETUP_BYTES=1932735283"

echo.
echo ============================================================
echo  1/8  프론트엔드 빌드
echo ============================================================
where npm >nul 2>&1
if not "%ERRORLEVEL%"=="0" (echo [중단] npm 이 없습니다. Node.js 를 설치하세요. & goto :fail)
cd /d "%ROOT%\frontend" || goto :fail
REM 인터넷이 없는 빌드 PC 는 frontend\node_modules 를 미리 준비해 둔다(런북 1번)
if not exist node_modules (call npm install --no-audit --no-fund || goto :fail)
call npm run build
if not "%ERRORLEVEL%"=="0" goto :fail
cd /d "%ROOT%"
if not exist "frontend\dist\index.html" (echo [중단] frontend\dist 가 만들어지지 않았습니다. & goto :fail)

echo.
echo ============================================================
echo  2/8  가상환경(Python 3.12)과 의존성
echo ============================================================
cd /d "%ROOT%\backend" || goto :fail
py -3.12 -c "import sys" >nul 2>&1
if not "%ERRORLEVEL%"=="0" (echo [중단] Python 3.12 가 없습니다. 3.12 64비트를 설치하고 py -3.12 가 되는지 확인하세요. & goto :fail)
if not exist ".venv\Scripts\python.exe" (py -3.12 -m venv .venv || goto :fail)
call .venv\Scripts\activate.bat
python -c "import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)"
if not "%ERRORLEVEL%"=="0" (echo [중단] backend\.venv 가 Python 3.12 가 아닙니다. backend\.venv 폴더를 지우고 다시 실행하세요. & goto :fail)
REM 오프라인/온라인은 폴더 존재가 아니라 torch 휠이 있는지로 가른다(커밋된 예전 휠 폴더는 항상 있다)
set "OFFLINE_WHEELS="
dir /b "wheels\win_amd64\torch-2.11.0+cpu-*.whl" >nul 2>&1
if "%ERRORLEVEL%"=="0" set "OFFLINE_WHEELS=1"
if defined OFFLINE_WHEELS goto :pip_offline
echo   torch 휠이 wheels\win_amd64 에 없어 인터넷에서 받습니다
python -m pip install --upgrade pip >nul
python -m pip install -r requirements-build.txt
if not "%ERRORLEVEL%"=="0" goto :fail
goto :pip_done
:pip_offline
echo   오프라인 설치: wheels\win_amd64 (--no-index)
python -m pip install --no-index --find-links wheels\win_amd64 -r requirements-build.txt
if not "%ERRORLEVEL%"=="0" goto :fail
:pip_done
python -c "import torch, sys; sys.exit(0 if torch.__version__ == '2.11.0+cpu' and torch.version.cuda is None else 1)"
if not "%ERRORLEVEL%"=="0" (echo [중단] torch 가 2.11.0+cpu 가 아닙니다. installer\fetch_wheels.ps1 로 휠을 받았는지 확인하세요. & goto :fail)

echo.
echo ============================================================
echo  3/8  검증 (실패하면 중단한다)
echo ============================================================
cd /d "%ROOT%\backend" || goto :fail
set "VOCMASK_FIXED_FORM=1"
REM 테스트 출력의 한글·기호가 cp1252/cp949 콘솔에서 깨져 실패하지 않게 한다
set "PYTHONUTF8=1"
for %%F in (tests\test_*.py) do (python -m tests.%%~nF || goto :test_fail)
REM test_m8 은 고정 양식을 끈 상태에서도 한 번 더 돌린다
set "VOCMASK_FIXED_FORM=0"
python -m tests.test_m8 || goto :test_fail
set "VOCMASK_FIXED_FORM=1"
cd /d "%ROOT%" || goto :fail
python installer\offline_audit.py
if not "%ERRORLEVEL%"=="0" (echo [중단] 오프라인 감사 실패 - 외부 호출이 남아 있습니다 & goto :fail)

echo.
echo ============================================================
echo  4/8  PyInstaller 번들
echo ============================================================
cd /d "%ROOT%\backend" || goto :fail
python -m PyInstaller ..\installer\voc-masker.spec --noconfirm --clean
if not "%ERRORLEVEL%"=="0" goto :fail
cd /d "%ROOT%" || goto :fail
if not exist "backend\dist\voc-masker\voc-masker.exe" (echo [중단] 번들이 만들어지지 않았습니다. & goto :fail)
if not exist release mkdir release

echo.
echo ============================================================
echo  5/8  번들 자가 점검 (--self-test=imports 필수 통과)
echo ============================================================
REM windowed exe 는 콘솔에 아무것도 쓰지 않는다. 종료 코드와 JSON 으로 판단한다.
REM PowerShell 로 기다리면 10분 제한을 걸 수 있고(오류 창으로 멈추는 경우), 음수 종료 코드도 그대로 받는다.
if exist "release\self-test-imports.json" del "release\self-test-imports.json"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Start-Process -FilePath 'backend\dist\voc-masker\voc-masker.exe' -ArgumentList '--self-test=imports','--out','release\self-test-imports.json' -PassThru; $null = $p.Handle; if (-not $p.WaitForExit(600000)) { try { $p.Kill() } catch { }; exit 99 }; exit $p.ExitCode"
set "ST_RC=%ERRORLEVEL%"
if not "%ST_RC%"=="0" goto :selftest_fail
if not exist "release\self-test-imports.json" (echo [경고] 종료 코드는 0 인데 결과 파일 release\self-test-imports.json 이 없습니다. 로그 폴더와 쓰기 권한을 확인하세요.) else (echo   통과: release\self-test-imports.json)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(Get-ChildItem -LiteralPath 'backend\dist\voc-masker' -Recurse -File | Measure-Object Length -Sum).Sum; $line='onedir ' + [math]::Round($s/1MB) + ' MB'; Write-Host ('  ' + $line); Add-Content -LiteralPath 'release\build-size.log' -Value ((Get-Date -Format s) + ' ' + $line)"

echo.
echo ============================================================
echo  6/8  모델 합치기·검증
echo ============================================================
if defined MODEL_PARTS goto :do_merge
if defined WITHMODEL goto :do_verify
echo   모델 없는 설치파일입니다(인자도 WITH_MODEL 도 없음)
goto :after_merge
:do_merge
powershell -NoProfile -ExecutionPolicy Bypass -File "installer\merge_model.ps1" -PartsDir "%MODEL_PARTS%"
set "MERGE_RC=%ERRORLEVEL%"
if not "%MERGE_RC%"=="0" (echo [중단] 모델 합치기 또는 --self-test=engine 이 실패했습니다. & goto :fail)
goto :after_merge
:do_verify
REM 이미 합쳐 둔 모델도 설치파일에 넣기 전에 requires, 링크, 데모 앱 파일 부재, self-test 를 검사한다
powershell -NoProfile -ExecutionPolicy Bypass -File "installer\merge_model.ps1" -VerifyOnly
set "MERGE_RC=%ERRORLEVEL%"
if not "%MERGE_RC%"=="0" (echo [중단] 모델 검증(-VerifyOnly)이 실패했습니다. & goto :fail)
:after_merge
if not defined WITHMODEL goto :iscc_step
if not exist "models\office-bert\vendor\variants.py" (echo [중단] models\office-bert\vendor 가 없습니다. 모델을 먼저 합치세요. & goto :fail)
REM 모델을 합친 뒤에 들어온 vendor 코드도 오프라인 감사를 받는다
set "VOCMASK_MODELS_DIR=%ROOT%\models"
python installer\offline_audit.py
set "AUDIT_RC=%ERRORLEVEL%"
set "VOCMASK_MODELS_DIR="
if not "%AUDIT_RC%"=="0" (echo [중단] 모델 코드가 들어간 뒤의 오프라인 감사가 실패했습니다. & goto :fail)

:iscc_step
echo.
echo ============================================================
echo  7/8  Inno Setup 설치파일
echo ============================================================
if defined SKIPISCC goto :bundle_only
set "ISCC="
for %%I in (iscc.exe) do set "ISCC=%%~$PATH:I"
if not defined ISCC if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not defined ISCC (echo [중단] Inno Setup 의 iscc 가 없습니다. 설치하거나 set "SKIP_ISCC=1" 로 번들까지만 만드세요. & goto :fail)
set "APPVER="
cd /d "%ROOT%\backend" || goto :fail
for /f "delims=" %%V in ('python -c "from app import config; print(config.APP_VERSION)"') do set "APPVER=%%V"
cd /d "%ROOT%" || goto :fail
if not defined APPVER (echo [중단] backend\app\config.py 에서 APP_VERSION 을 읽지 못했습니다. & goto :fail)
set "ISCC_ARGS=/DAppVersion=%APPVER%"
if defined WITHMODEL set "ISCC_ARGS=%ISCC_ARGS% /DWithModel"
echo   버전 %APPVER%  인자: %ISCC_ARGS%
"%ISCC%" %ISCC_ARGS% "installer\setup.iss"
set "ISCC_RC=%ERRORLEVEL%"
if not "%ISCC_RC%"=="0" (echo [중단] iscc 가 실패했습니다. Korean.isl 이 없다는 오류면 Inno Setup 을 6.3 이상으로 올리세요. & goto :fail)

echo.
echo ============================================================
echo  8/8  Setup.exe 크기 검사 (상한 1.8GiB, M1 잠정값)
echo ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -Command "$f = Get-ChildItem -LiteralPath 'release' -Filter '*.exe' | Sort-Object LastWriteTime -Descending | Select-Object -First 1; if (-not $f) { exit 2 }; $line = 'Setup.exe ' + [math]::Round($f.Length/1MB) + ' MB'; Write-Host ('  ' + $line); Add-Content -LiteralPath 'release\build-size.log' -Value ((Get-Date -Format s) + ' ' + $line); if ($f.Length -gt %MAX_SETUP_BYTES%) { exit 1 }"
set "SIZE_RC=%ERRORLEVEL%"
if "%SIZE_RC%"=="0" goto :size_ok
if "%SIZE_RC%"=="2" (echo [중단] release 폴더에 Setup.exe 가 없습니다. & goto :fail)
if "%SIZE_RC%"=="1" (echo [중단] Setup.exe 가 1.8GiB 를 넘었습니다. setup.iss 의 DiskSpanning=yes 를 켜세요: docs\WINDOWS_RUNBOOK.md 10번 & goto :fail)
echo [중단] 크기 검사가 오류로 끝났습니다 (코드 %SIZE_RC%).
goto :fail
:size_ok

echo.
echo ============================================================
echo  완료: release 폴더의 설치파일
echo ============================================================
echo  다음: docs\WINDOWS_RUNBOOK.md 3번(설치)부터 진행하세요.
set "RC=0"
goto :done

:bundle_only
echo   SKIP_ISCC=1 - 번들까지만 만들었습니다: backend\dist\voc-masker
set "RC=0"
goto :done

:selftest_fail
echo [중단] --self-test=imports 가 실패했습니다 (종료 코드 %ST_RC%, 2 = import 실패, 99 = 10분 안에 끝나지 않음, 음수 = 프로세스 오류).
if exist "release\self-test-imports.json" (type "release\self-test-imports.json") else (echo   결과 파일이 없습니다. 번들이 시작되지 못했을 수 있습니다: docs\WINDOWS_RUNBOOK.md 2번)
goto :fail

:test_fail
echo [중단] 검증 실패. 위 테스트 출력을 확인하세요.
goto :fail

:fail
echo.
echo [실패] 빌드를 중단했습니다.
set "RC=1"

:done
popd
endlocal & exit /b %RC%
