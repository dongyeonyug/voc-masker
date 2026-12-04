# -*- mode: python ; coding: utf-8 -*-
r"""PyInstaller 번들 정의.

onedir 로 만든다. onefile 은 실행할 때마다 임시 폴더에 전부 풀어서
첫 실행이 느리고, 백신이 더 자주 막는다.

빌드 (윈도우):
    cd backend
    pyinstaller ..\installer\voc-masker.spec --noconfirm

산출물: backend\dist\voc-masker\  (이 폴더를 Inno Setup 이 설치파일로 감싼다)

번들에는 torch·transformers 같은 실행 라이브러리까지 넣는다(CPU 전용 빌드, requirements-model.txt).
모델 가중치와 모델 팀 코드(vendor)는 넣지 않는다 — installer\merge_model.ps1 이 models\office-bert 에
합치고, 설치파일에는 setup.iss 의 WithModel 일 때만 들어간다(U5).
크기는 빌드 스크립트(build_windows.bat)가 측정하고 제한한다.
"""
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_submodules,
    copy_metadata,
)

# .spec 은 installer/ 에 있지만 pyinstaller 는 backend/ 에서 실행한다
BACKEND = Path(SPECPATH).resolve().parent / "backend"
ROOT = BACKEND.parent

datas = []
binaries = []

# 프론트 빌드 결과 — 없으면 화면이 안 뜬다
front = ROOT / "frontend" / "dist"
if front.is_dir():
    datas.append((str(front), "frontend/dist"))
else:
    raise SystemExit(
        "frontend/dist 가 없습니다. 먼저 'cd frontend && npm run build' 를 실행하세요."
    )

# models 폴더 안내문만 넣는다. 엔진 자체는 설치 후 따로 넣는다
models_readme = ROOT / "models" / "README.md"
if models_readme.is_file():
    datas.append((str(models_readme), "models"))

# 런타임에 동적으로 불러오는 모듈들. 빠지면 실행 직후 죽는다
hiddenimports = [
    # uvicorn 은 설정에 따라 구현을 골라 import 한다
    "uvicorn.logging",
    "uvicorn.loops", "uvicorn.loops.auto", "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http", "uvicorn.protocols.http.auto", "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan", "uvicorn.lifespan.on", "uvicorn.lifespan.off",
    # SQLAlchemy 는 접속 문자열로 방언을 고른다
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.sqlite.pysqlite",
    # 업로드 처리
    "multipart", "python_multipart",
    # 내장 엔진 (registry 가 문자열로 고른다)
    "app.engines.regex_only",
    # models/office-bert/adapter.py 가 런타임에 불러오는 앱 모듈. 앱 코드는 import 하지 않아 분석에서 빠진다
    "app.engines.base",
    "app.engines.isolation",
    # 모델 팀 vendor(.py)가 쓰는 표준 라이브러리. vendor 는 번들 밖에 있어서 분석되지 않는다
    "contextlib", "dataclasses", "importlib.util", "itertools", "json", "math",
    "re", "threading", "time", "types", "typing",
]

# --- 모델 실행 라이브러리 (F16: 명시 수집) ---------------------------------
# torch·tokenizers·safetensors 는 DLL 과 데이터가 많아 collect_all 로 통째로 모은다.
for _pkg in ("torch", "tokenizers", "safetensors"):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h

# transformers 는 지연 import 라서 분석이 놓친다. 쓰는 모델(auto, bert)만 모은다.
# 크기가 문제면 collect_all('transformers') 로 바꾸는 방법도 있다.
hiddenimports += collect_submodules("transformers.models.auto")
hiddenimports += collect_submodules("transformers.models.bert")
datas += collect_data_files("transformers")

# transformers 가 importlib.metadata 로 의존 패키지 버전을 확인한다. 메타데이터가 없으면 import 가 깨진다
for _dist in (
    "transformers", "tokenizers", "huggingface_hub", "safetensors", "numpy", "torch",
    "regex", "requests", "tqdm", "filelock", "packaging", "pyyaml",
):
    datas += copy_metadata(_dist)

# 쓰지 않는 큰 패키지를 뺀다. torch / transformers / tokenizers 는 위에서 명시 수집하므로 넣지 않는다.
excludes = [
    "onnxruntime",
    "scipy", "sklearn", "matplotlib", "pandas", "numpy.distutils",
    "tkinter", "PIL", "pytest", "IPython", "notebook",
]

# 진입점은 run.py 다. app/main.py 를 직접 가리키면 상대 임포트가 깨진다
# (ImportError: attempted relative import with no known parent package).
a = Analysis(
    [str(BACKEND / "run.py")],
    pathex=[str(BACKEND)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="voc-masker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX 압축은 백신 오탐을 크게 늘린다
    console=False,      # 콘솔 창을 띄우지 않는다. 로그는 파일로 남는다
    disable_windowed_traceback=False,
    icon=None,          # installer/icon.ico 가 생기면 경로를 지정한다
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="voc-masker",
)
