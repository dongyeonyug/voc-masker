<#
.SYNOPSIS
  오프라인 설치용 휠을 받는다 (Python 3.12, Windows x64). 인터넷이 되는 PC 에서 실행한다.

.DESCRIPTION
  backend\requirements-build.txt 를 pip download 로 backend\wheels\win_amd64 에 받는다.
  torch(+cpu) 는 용량이 커서(약 200MB) 저장소에 올리지 않는다(.gitignore). 대신 이 스크립트로 받는다.
  네트워크를 쓰고 용량이 크다. 실행 전에 사용자 승인을 받는다.
  Windows 에서 실행하면 환경 표식(sys_platform == "win32")이 맞게 해석돼 colorama, pefile 같은
  Windows 전용 의존성까지 받아진다.

.PARAMETER Dest
  받을 폴더. 기본값은 backend\wheels\win_amd64.
#>
param(
    [string]$Dest = ""
)

$ErrorActionPreference = 'Stop'
$Backend = Join-Path (Split-Path -Parent $PSScriptRoot) 'backend'
if (-not $Dest) { $Dest = Join-Path $Backend 'wheels\win_amd64' }

& py -3.12 -c "import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host '[중단] Python 3.12 가 필요합니다 (py -3.12).'
    exit 1
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
Push-Location $Backend
try {
    & py -3.12 -m pip download -r requirements-build.txt `
        --platform win_amd64 --python-version 3.12 --implementation cp --abi cp312 `
        --only-binary=:all: -d $Dest
    if ($LASTEXITCODE -ne 0) {
        Write-Host '[중단] pip download 가 실패했습니다. 위 오류에서 해석되지 않은 패키지를 확인하고 requirements-model.txt 의 버전을 맞추세요.'
        exit 1
    }
} finally {
    Pop-Location
}

Write-Host ''
Write-Host "완료: $Dest"
Write-Host '오프라인 PC 에서 설치:  python -m pip install --no-index --find-links wheels\win_amd64 -r requirements-build.txt'
Write-Host '설치 뒤 확인:          python -c "import torch; print(torch.__version__, torch.version.cuda)"   ->  2.11.0+cpu None'
exit 0
