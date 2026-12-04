"""오프라인 감사 — 외부 네트워크를 쓰는 곳이 남아 있는지 찾는다.

사내망 PC는 인터넷이 없다. 코드나 화면에 외부 호출이 하나라도 남아 있으면
첫 실행이 수십 초 멈추거나 그대로 실패한다. 그런데 그런 호출은 보통
라이브러리 안에 숨어 있어서 눈으로 찾기 어렵다.

이 스크립트는 두 가지를 한다.
 1) 정적 점검 — 소스와 빌드 결과에서 외부 주소·네트워크 모듈을 찾는다
 2) 실행 점검 — 네트워크를 끊은 상태로 전 구간을 돌려본다 (--run)

사용법
    python installer/offline_audit.py            정적 점검만
    python installer/offline_audit.py --run      네트워크 끊고 실행까지
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 핵심 — "주소가 보이는가" 가 아니라 "실제로 가져오는가" 를 본다.
# 번들에는 XML 네임스페이스(http://www.w3.org/2000/svg)나 오류 안내 링크처럼
# 가져오지 않는 문자열이 섞여 있다. 그걸 실패로 세면 점검이 쓸모없어진다.
FETCH_SURFACE = re.compile(
    r"""(?:
        fetch\s*\(\s*["'`]\s*https?://
      | <script[^>]{0,200}?\bsrc\s*=\s*["']\s*(?://|https?://)
      | <link[^>]{0,200}?\bhref\s*=\s*["']\s*(?://|https?://)
      | <img[^>]{0,200}?\bsrc\s*=\s*["']\s*(?://|https?://)
      | @import\s+(?:url\()?\s*["']?\s*(?://|https?://)
      | url\(\s*["']?\s*(?://|https?://)
      | new\s+(?:XMLHttpRequest|EventSource|WebSocket)\s*\(\s*["'`]\s*(?:wss?|https?)://
      | importScripts\s*\(\s*["'`]\s*https?://
      | navigator\.sendBeacon
      | axios\.(?:get|post)\s*\(\s*["'`]\s*https?://
    )""",
    re.IGNORECASE | re.VERBOSE,
)

# 눈으로 한 번 보라고 남기는 것 — 가져오지는 않지만 외부 주소가 적혀 있다
EXTERNAL_URL = re.compile(
    r"""https?://(?!(?:127\.0\.0\.1|localhost|0\.0\.0\.0)[:/\s"'])[A-Za-z0-9.\-]+""",
)

# 가져오지 않는 것이 분명한 주소 (식별자·안내 링크)
NOT_FETCHED = (
    "www.w3.org",        # XML·SVG 네임스페이스 식별자
    "reactjs.org",       # React 오류 메시지에 적힌 안내 링크
    "react.dev",
    "schemas.openxmlformats.org",   # 엑셀 파일 포맷 네임스페이스
    "schemas.microsoft.com",
    "purl.org", "www.iso.org",
    "jrsoftware.org", "pypi.org", "docs.python.org",
    "huggingface.co",    # 주석에 적힌 설명
)
_NET_MODULES = (
    r"requests|urllib3|httpx|aiohttp|socket|urllib\.request|urllib(?![.\w])|"
    r"ftplib|smtplib|telnetlib|http\.client|websockets?"
)
# `import os, socket` 처럼 쉼표로 이은 import 도 잡는다
NETWORK_IMPORT = re.compile(
    r"^\s*(?:from\s+|import\s+(?:[\w.]+(?:\s+as\s+\w+)?\s*,\s*)*)(" + _NET_MODULES + r")\b",
    re.MULTILINE,
)
# __import__("socket"), importlib.import_module("requests") 처럼 이름으로 불러오는 형태
DYNAMIC_NET_IMPORT = re.compile(
    r"""(?:__import__|import_module)\s*\(\s*["'](""" + _NET_MODULES + r""")["']""",
)
# 화면에서 외부 자원을 끌어오는 흔한 형태
WEB_FETCH = re.compile(
    r"""(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.|cdnjs|unpkg|jsdelivr"""
    r"""|googletagmanager|google-analytics)""",
    re.IGNORECASE,
)

# 모델 폴더 소스(어댑터·vendor). 모델 코드에는 네트워크를 쓸 이유가 없으므로
# 네트워크 모듈 import 는 socket 까지 모두 실패로 본다.
MODEL_GLOB = "models/**/*.py"

# 들여다볼 곳
SOURCE_GLOBS = [
    "backend/app/**/*.py",
    "backend/run.py",
    "backend/mask_cli.py",
    "frontend/src/**/*.*",
    "frontend/index.html",
    "frontend/dist/**/*.html",
    "frontend/dist/**/*.css",
    "frontend/dist/**/*.js",
    MODEL_GLOB,
]



FINDINGS: list[tuple[str, str, str]] = []   # (심각도, 위치, 내용)


def add(level: str, where: str, what: str) -> None:
    FINDINGS.append((level, where, what))


def _targets():
    """(모델 소스 여부, 경로, 표시 이름). VOCMASK_MODELS_DIR 이 있으면 그 폴더도 본다."""
    for pattern in SOURCE_GLOBS:
        for path in sorted(ROOT.glob(pattern)):
            yield pattern == MODEL_GLOB, path, path.relative_to(ROOT).as_posix()
    env = os.environ.get("VOCMASK_MODELS_DIR")
    if env:
        base = Path(env).resolve()
        if base != (ROOT / "models").resolve():
            for path in sorted(base.glob("**/*.py")):
                yield True, path, f"$VOCMASK_MODELS_DIR/{path.relative_to(base).as_posix()}"


def scan_static() -> None:
    print("[1] 정적 점검 — 외부 주소와 네트워크 모듈")
    seen = models_seen = 0
    for is_model, path, rel in _targets():
        if not path.is_file():
            continue
        seen += 1
        models_seen += is_model
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue

        # 실제로 가져오는 자리 → 반드시 고쳐야 함
        for m in FETCH_SURFACE.finditer(text):
            line = text[: m.start()].count("\n") + 1
            snippet = " ".join(text[m.start():m.start() + 80].split())
            add("fail", f"{rel}:{line}", snippet)

        # 그 외 외부 주소 → 눈으로 확인 (식별자·안내 링크는 접는다)
        urls = {
            m.group() for m in EXTERNAL_URL.finditer(text)
            if not any(a in m.group() for a in NOT_FETCHED)
        }
        for url in sorted(urls):
            add("note", rel, f"주소 문자열: {url}")

        for m in NETWORK_IMPORT.finditer(text):
            line = text[: m.start()].count("\n") + 1
            mod = m.group(1)
            if is_model:
                add("fail", f"{rel}:{line}", f"모델 코드의 네트워크 모듈 import {mod}")
                continue
            # socket 은 빈 포트를 찾는 데 쓴다. 외부로 나가지 않는다
            level = "note" if mod == "socket" else "warn"
            add(level, f"{rel}:{line}", f"import {mod}")

        for m in DYNAMIC_NET_IMPORT.finditer(text):
            line = text[: m.start()].count("\n") + 1
            add("fail" if is_model else "warn", f"{rel}:{line}", f"동적 import {m.group(1)}")

        # CDN·분석 스크립트 이름은 주석이 아니면 실패로 본다
        for m in WEB_FETCH.finditer(text):
            line = text[: m.start()].count("\n") + 1
            if _in_comment(text, m.start(), path.suffix):
                continue
            add("fail", f"{rel}:{line}", f"외부 서비스 참조: {m.group()}")

    print(f"    파일 {seen}개 확인 (모델 폴더 {models_seen}개)")


def _in_comment(text: str, pos: int, suffix: str) -> bool:
    """주석이나 문서 문자열 안이면 실제 호출이 아니다 (대략적으로 본다)."""
    line_start = text.rfind("\n", 0, pos) + 1
    line = text[line_start:pos]
    if suffix == ".py":
        return "#" in line or line.strip().startswith(('"""', "'''", "*"))
    if suffix in (".js", ".jsx", ".css", ".html"):
        return "//" in line or "/*" in line or "<!--" in line or line.strip().startswith("*")
    return False


def check_offline_guards() -> None:
    print("\n[2] 오프라인 안전장치")
    run_py = (ROOT / "backend" / "run.py").read_text(encoding="utf-8")
    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        ok = var in run_py
        print(f"    {'✓' if ok else '✗'} {var} 설정")
        if not ok:
            add("fail", "backend/run.py", f"{var} 가 설정되지 않았습니다")

    main_py = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    bound_local = '"127.0.0.1"' in main_py
    print(f"    {'✓' if bound_local else '✗'} 127.0.0.1 에만 바인딩")
    if not bound_local:
        add("fail", "backend/app/main.py", "외부에서 접근 가능한 주소에 바인딩합니다")


def check_fonts() -> None:
    print("\n[3] 폰트")
    css_files = list((ROOT / "frontend" / "dist").glob("**/*.css"))
    css_files += [ROOT / "frontend" / "src" / "styles.css"]
    external = []
    for f in css_files:
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if "@import" in text or "fonts.googleapis" in text or "@font-face" in text:
            external.append(f.relative_to(ROOT).as_posix())
    if external:
        print(f"    @font-face 또는 외부 폰트 참조: {external}")
        add("note", ", ".join(external), "폰트 참조가 있습니다 — 로컬 파일인지 확인하세요")
    else:
        print("    ✓ 외부 폰트를 불러오지 않습니다 (OS 기본 한글 폰트를 씁니다)")
        print("      윈도우 Malgun Gothic · macOS Apple SD Gothic Neo")


def run_without_network() -> int:
    """네트워크를 끊은 상태로 전 구간을 돌린다."""
    print("\n[4] 네트워크 차단 실행")
    script = ROOT / "installer" / "_offline_run.py"
    cmd = [sys.executable, "-I", str(script)]

    # unshare 로 네트워크 네임스페이스를 분리한다 (리눅스)
    if sys.platform.startswith("linux"):
        probe = subprocess.run(
            ["unshare", "-rn", "true"], capture_output=True, timeout=20
        )
        if probe.returncode == 0:
            cmd = ["unshare", "-rn", *cmd]
            print("    네트워크 네임스페이스를 분리해 실행합니다 (unshare -rn)")
        else:
            print("    unshare 를 쓸 수 없어 프록시 차단으로 대체합니다")
    env = {
        **os.environ,
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "",
        "VOCMASK_DATA_DIR": tempfile.mkdtemp(prefix="offline_"),
    }
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    print(proc.stdout.rstrip())
    if proc.returncode != 0:
        print(proc.stderr[-2500:])
        add("fail", "네트워크 차단 실행", f"종료 코드 {proc.returncode}")
    return proc.returncode


def report() -> int:
    print("\n" + "─" * 62)
    fails = [f for f in FINDINGS if f[0] == "fail"]
    warns = [f for f in FINDINGS if f[0] == "warn"]
    notes = [f for f in FINDINGS if f[0] == "note"]

    for level, title in (("fail", "반드시 고쳐야 함"), ("warn", "확인 필요"), ("note", "참고")):
        items = [f for f in FINDINGS if f[0] == level]
        if not items:
            continue
        print(f"\n{title} ({len(items)}건)")
        for _, where, what in items[:30]:
            print(f"  {where:<46} {what}")
        if len(items) > 30:
            print(f"  … 외 {len(items) - 30}건")

    print("\n" + "─" * 62)
    if fails:
        print(f"오프라인 구동 불가 — 반드시 고쳐야 할 항목 {len(fails)}건")
        return 1
    print(f"오프라인 구동 가능 (확인 필요 {len(warns)}건 · 참고 {len(notes)}건)")
    return 0


def _utf8_stdout() -> None:
    """윈도우 콘솔(cp949/cp1252)에서 한글·기호 출력이 깨져 중단되지 않게 한다."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _utf8_stdout()
    ap = argparse.ArgumentParser(description="오프라인 감사")
    ap.add_argument("--run", action="store_true", help="네트워크를 끊고 실행까지 해본다")
    args = ap.parse_args()

    print(f"대상: {ROOT}\n")
    scan_static()
    check_offline_guards()
    check_fonts()
    if args.run:
        run_without_network()
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
