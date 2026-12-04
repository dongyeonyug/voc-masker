#!/usr/bin/env bash
# 오프라인 설치용 휠을 받는다 (Python 3.12, Windows x64). 인터넷이 되는 Mac/리눅스에서 실행한다.
#
#   installer/fetch_wheels.sh [받을 폴더]      기본: backend/wheels/win_amd64
#
# 네트워크를 쓰고 용량이 크다(torch +cpu 약 200MB). 실행 전에 사용자 승인을 받는다.
# torch wheel 은 저장소에 올리지 않는다(.gitignore).
#
# 주의: pip download --platform 은 환경 표식(sys_platform == "win32")을 받는 쪽 OS 로 해석한다.
# 그래서 Windows 전용 의존성(colorama, pefile, pywin32-ctypes)은 아래에서 따로 받는다.
# Windows PC 에서 받을 수 있으면 fetch_wheels.ps1 이 더 정확하다.
set -euo pipefail
cd "$(dirname "$0")/../backend"
DEST="${1:-wheels/win_amd64}"
mkdir -p "$DEST"

PIP_FLAGS=(--platform win_amd64 --python-version 3.12 --implementation cp --abi cp312 --only-binary=:all: -d "$DEST")

python3 -m pip download -r requirements-build.txt "${PIP_FLAGS[@]}"
# Windows 전용 의존성. 버전을 고정한다. 해석이 안 되면 오류에 나온 버전으로 바꾸고 build_windows.bat 의 --no-index 설치가 빠진 것을 잡는다
python3 -m pip download colorama==0.4.6 pefile==2024.8.26 pywin32-ctypes==0.2.3 "${PIP_FLAGS[@]}"

echo
echo "완료: backend/$DEST"
echo "Windows 오프라인 PC 에서 설치:  python -m pip install --no-index --find-links wheels\\win_amd64 -r requirements-build.txt"
