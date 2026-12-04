#!/usr/bin/env bash
# macOS·리눅스에서 번들 구조를 미리 검증한다.
# 윈도우용 .exe 는 만들 수 없지만(PyInstaller 는 교차 컴파일 불가),
# 숨은 import 누락·자원 경로 오류·상대 임포트 문제는 여기서 똑같이 드러난다.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)

echo "1/3 프론트엔드 빌드"
( cd frontend && [ -d node_modules ] || npm install --no-audit --no-fund; npm run build )
[ -f frontend/dist/index.html ] || { echo "[중단] frontend/dist 없음"; exit 1; }

echo "2/3 검증"
( cd backend && python3 -m tests.test_m0 && python3 -m tests.test_m1 )

echo "3/3 번들"
( cd backend && python3 -m PyInstaller ../installer/voc-masker.spec --noconfirm --clean --log-level WARN )

BUNDLE="$ROOT/backend/dist/voc-masker"
echo
echo "번들: $BUNDLE  ($(du -sh "$BUNDLE" | cut -f1))"
echo "실행해보기:  cd $BUNDLE && ./voc-masker --port 8900 --no-browser"
