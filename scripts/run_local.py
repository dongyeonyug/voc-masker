"""로컬 실행기 — 실제 모델을 붙여 앱 서버를 띄운다 (Mac·리눅스 확인용, 제품 코드 아님).

사용: scripts/local.sh run [--port 8777]
 - 모델·데이터·로그는 모두 local/ 아래를 쓴다 (git 에 올라가지 않는다)
 - Mac 의 torch 는 기본 qengine 이 none 이라 모델이 열리지 않는다. 여기서만 qnnpack 으로 지정한다.
   (Windows x86 은 fbgemm 이 기본이라 해당 없음)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "local"

os.environ.setdefault("VOCMASK_MODELS_DIR", str(LOCAL / "models"))
os.environ.setdefault("VOCMASK_DATA_DIR", str(LOCAL / "data"))
os.environ.setdefault("VOCMASK_LOG_DIR", str(LOCAL / "logs"))
os.environ.setdefault("VOCMASK_FRONTEND_DIR", str(ROOT / "frontend" / "dist"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")

sys.path.insert(0, str(ROOT / "backend"))

import torch  # noqa: E402

engines = set(torch.backends.quantized.supported_engines)
if str(torch.backends.quantized.engine) == "none" and "qnnpack" in engines:
    torch.backends.quantized.engine = "qnnpack"

# 기본으로 브라우저를 열지 않는다. 주소는 시작할 때 안내한다.
args = sys.argv[1:]
if "--open" in args:
    args.remove("--open")
else:
    args = ["--no-browser", *args]
sys.argv = [sys.argv[0], *args]

from app.main import main  # noqa: E402

print("서버를 시작합니다. 기본 주소 http://127.0.0.1:8777/ (사용 중이면 다른 포트로 뜨며 아래 로그에 표시) · 끄려면 Ctrl+C", flush=True)
main()
