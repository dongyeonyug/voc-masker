#!/usr/bin/env bash
# 실제 모델을 붙여 로컬(Mac·리눅스)에서 돌려 보는 도구.
#
#   scripts/local.sh setup                       가상환경 만들고 라이브러리 설치 (인터넷 필요, 한 번)
#   scripts/local.sh model <part001> <part002>   모델 조각을 합쳐 local/models 에 넣는다 (오프라인)
#   scripts/local.sh run [--port 8777]           서버를 띄운다
#   scripts/local.sh status                      준비 상태를 보여준다
#
# 모든 결과물은 프로젝트의 local/ 폴더에 생긴다 (git 에 올라가지 않는다). 지우려면 local/ 을 지우면 된다.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL="$ROOT/local"
VENV="$LOCAL/venv"
PY="$VENV/bin/python"
# 모델 zip 의 SHA256 (installer/model.sha256 과 같다)
EXPECT_SHA="$(grep -E '^[0-9a-f]{64}' "$ROOT/installer/model.sha256" | head -1 | cut -c1-64)"

die() { echo "오류: $*" >&2; exit 1; }

cmd_setup() {
  local base="${PYTHON:-}"
  if [ -z "$base" ]; then
    for c in python3.12 python3; do command -v "$c" >/dev/null 2>&1 && { base="$c"; break; }; done
  fi
  [ -n "$base" ] || die "python3.12 를 찾지 못했습니다. brew install python@3.12 후 다시 실행하세요."
  "$base" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)' \
    || die "파이썬 3.12 가 필요합니다 (지금: $("$base" -V)). PYTHON=/경로/python3.12 로 지정할 수 있습니다."
  mkdir -p "$LOCAL"
  [ -x "$PY" ] || "$base" -m venv "$VENV"
  "$PY" -m pip install --upgrade pip >/dev/null
  "$PY" -m pip install -r "$ROOT/scripts/requirements-local-mac.txt"
  if [ ! -f "$ROOT/frontend/dist/index.html" ]; then
    if command -v npm >/dev/null 2>&1; then
      (cd "$ROOT/frontend" && npm ci && npm run build)
    else
      echo "주의: frontend/dist 가 없고 npm 도 없습니다. 화면을 쓰려면 Node.js 설치 후 'cd frontend && npm ci && npm run build'" >&2
    fi
  fi
  echo "준비 완료. 다음: scripts/local.sh model <model.part001> <model.part002>"
}

cmd_model() {
  [ $# -eq 2 ] || die "사용법: scripts/local.sh model <model.part001 경로> <model.part002 경로>"
  local p1="$1" p2="$2"
  [ -f "$p1" ] || die "파일이 없습니다: $p1"
  [ -f "$p2" ] || die "파일이 없습니다: $p2"
  local dest="$LOCAL/models/office-bert"
  [ ! -e "$dest/ner_trained_20261109" ] || die "이미 있습니다: $dest  (다시 만들려면 이 폴더를 지우고 실행하세요)"
  local tmp; tmp="$(mktemp -d "${TMPDIR:-/tmp}/voc-model.XXXXXX")"
  trap "rm -rf '$tmp'" EXIT
  echo "조각을 합칩니다…"
  cat "$p1" "$p2" > "$tmp/model.zip"
  local got; got="$(shasum -a 256 "$tmp/model.zip" | cut -c1-64)"
  [ "$got" = "$EXPECT_SHA" ] || die "모델 파일 검사 실패(SHA256 불일치). 두 조각이 맞는지, 전송 중 깨지지 않았는지 확인하세요."
  echo "압축을 풉니다…"
  unzip -q "$tmp/model.zip" -d "$tmp/x"
  local src; src="$(find "$tmp/x" -maxdepth 4 -type d -name ner_trained_20261109 | head -1)"
  [ -n "$src" ] || die "압축 안에서 ner_trained_20261109 를 찾지 못했습니다."
  local pkg; pkg="$(dirname "$(dirname "$src")")"   # .../1안 사무용
  [ -f "$pkg/engine.py" ] || pkg="$(find "$tmp/x" -maxdepth 2 -name engine.py -exec dirname {} \; | head -1)"
  [ -n "$pkg" ] && [ -f "$pkg/engine.py" ] || die "압축 안에서 engine.py 를 찾지 못했습니다."
  mkdir -p "$dest/vendor"
  # 심볼릭 링크가 아니라 복사한다 (엔진 등록기는 폴더 밖을 가리키는 링크를 거부한다)
  cp "$ROOT/models/office-bert/engine.json" "$ROOT/models/office-bert/adapter.py" "$dest/"
  for f in engine.py variants.py office_detection.py office_name_rules.py office_ticket_rules.py; do
    cp "$pkg/$f" "$dest/vendor/$f"
  done
  cp -R "$src" "$dest/ner_trained_20261109"
  echo "완료: $dest"
}

cmd_run() {
  [ -x "$PY" ] || die "먼저 scripts/local.sh setup 을 실행하세요."
  [ -f "$LOCAL/models/office-bert/ner_trained_20261109/model_int8_script.pt" ] \
    || echo "주의: 모델이 없습니다. 이대로 켜면 내장 더미 엔진(이름·주소를 못 잡음)으로 동작합니다. scripts/local.sh model 을 먼저 하세요." >&2
  exec "$PY" "$ROOT/scripts/run_local.py" "$@"
}

cmd_status() {
  [ -x "$PY" ] && echo "가상환경  있음 ($("$PY" -V))" || echo "가상환경  없음 → scripts/local.sh setup"
  [ -f "$LOCAL/models/office-bert/ner_trained_20261109/model_int8_script.pt" ] \
    && echo "모델      있음" || echo "모델      없음 → scripts/local.sh model <part001> <part002>"
  [ -f "$ROOT/frontend/dist/index.html" ] && echo "화면      빌드됨" || echo "화면      빌드 안 됨 → cd frontend && npm ci && npm run build"
}

case "${1:-}" in
  setup)  shift; cmd_setup "$@" ;;
  model)  shift; cmd_model "$@" ;;
  run)    shift; cmd_run "$@" ;;
  status) cmd_status ;;
  *) sed -n '2,10p' "${BASH_SOURCE[0]}"; exit 1 ;;
esac
