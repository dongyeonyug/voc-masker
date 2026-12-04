# wheels

오프라인 PC 에서 `pip install` 이 되도록 의존성 휠을 미리 받아둔 곳입니다.

```
wheels/
└─ win_amd64/     윈도우 64비트 용
```

> **주의: 지금 이 폴더의 휠은 Python 3.11(cp311)용으로 받은 것이라 3.12에서는 쓸 수 없습니다.**
> 기준 버전은 Python 3.12입니다. `installer/fetch_wheels.ps1`(Windows 권장) 또는 `.sh`로 3.12용을 다시 받아야 합니다.
> 받는 일은 네트워크와 대용량(torch)이 필요하므로 실행 전에 승인을 받습니다. torch 휠은 저장소에 넣지 않습니다(.gitignore).

## 쓰는 법

```bat
cd backend
py -m venv .venv
.venv\Scripts\activate
pip install --no-index --find-links wheels\win_amd64 -r requirements-build.txt
```

`--no-index` 가 핵심입니다. 이걸 빼면 pip 이 인터넷을 보려고 하다가 멈춥니다.

## 다시 받는 법 (인터넷이 되는 PC 에서)

```bash
cd backend
pip download -r requirements-build.txt \
  --platform win_amd64 --python-version 3.12 --only-binary=:all: --implementation cp \
  -d wheels/win_amd64
```

**버전을 바꾸면 반드시 휠도 다시 받아야 합니다.** `requirements.txt` 는 버전을 고정해
두었습니다. 오프라인 설치는 버전이 흔들리면 그대로 깨집니다.

## 다른 환경이 필요하면

| 대상 | 추가할 폴더 |
|---|---|
| 윈도우 32비트 | `--platform win32` → `wheels/win32/` |
| 리눅스 | `--platform manylinux2014_x86_64` → `wheels/linux_x86_64/` |
| macOS (개발용) | 보통 필요 없음 (개발 PC 는 인터넷이 됨) |
