"""네트워크가 끊긴 상태에서 전 구간이 도는지 확인한다.

offline_audit.py --run 이 네트워크 네임스페이스를 분리해 이 파일을 실행한다.
직접 실행해도 된다 (그때는 네트워크가 살아 있어 의미가 약하다).

여기서 확인하는 것
 - 모듈을 불러오는 데 네트워크가 필요하지 않다
 - 엔진 등록 · 엑셀 처리 · 양식 묶음 판정 · 전체 검수 목록 · 통합까지 전부 된다
 - 서버가 뜨고 화면을 내려준다
 - 첫 동작이 느려지지 않는다 (네트워크 조회가 숨어 있으면 여기서 몇 초씩 걸린다)
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

STEP = "  {:<34} {:>7.2f}초  {}"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # 윈도우 콘솔에서 한글·기호 출력이 깨져 중단되지 않게 한다
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    t_all = time.time()

    # 0) 루프백을 올린다.
    # unshare -rn 으로 네트워크를 분리하면 외부가 막히는 동시에 루프백까지 내려간다.
    # 실제 사내망 PC 는 외부만 막히고 루프백은 살아 있으므로, 그 조건을 맞춰야 한다.
    _bring_loopback_up()

    # 정말 외부가 끊겼는지 확인한다. 안 끊겼으면 이 검사는 의미가 없다
    blocked = _network_blocked()
    print(f"  네트워크 차단 상태: {'차단됨 ✓' if blocked else '열려 있음 ⚠ (검사 의미가 약합니다)'}")

    # 1) 모듈 적재
    t = time.time()
    from app import config
    from app.core import (  # noqa: F401
        combine, excel_io, grouping, masking, verify,
    )
    from app.engines.registry import Registry
    from app.jobs.review import ReviewService
    from app.jobs.runner import JobRunner
    from app.store import models
    print(STEP.format("모듈 적재", time.time() - t, ""))

    tmp = Path(tempfile.mkdtemp(prefix="offline_run_"))
    paths = config.Paths()
    paths.data = tmp
    paths.uploads, paths.work = tmp / "uploads", tmp / "work"
    paths.outputs, paths.app_db = tmp / "outputs", tmp / "app.db"
    # VOCMASK_MODELS_DIR 로 지정한 모델 폴더의 엔진을 쓴다(지정이 없으면 저장소의 models/)
    models_env = os.environ.get("VOCMASK_MODELS_DIR")
    paths.models = Path(models_env) if models_env else ROOT / "models"
    paths.ensure()

    # 2) 엔진 등록 (여기서 모델 저장소를 조회하면 몇 초씩 멈춘다)
    t = time.time()
    reg = Registry(paths.models)
    entries = reg.scan()
    engine = reg.get(None).load()
    engine.warmup()
    print(STEP.format("엔진 등록·준비", time.time() - t, f"{engine.name} (등록 {len(entries)}개)"))
    if models_env and engine.name == "regex-dummy":
        # 지정한 모델 폴더의 엔진이 아니라 더미로 돌면 모델 코드를 검사하지 못한 것이다
        for e in entries:
            if e.error or e.load_error:
                print(f"  엔진 {e.name}: {e.error or e.load_error}")
        print("  실패: VOCMASK_MODELS_DIR 의 엔진을 불러오지 못해 더미 엔진으로 돌았습니다")
        return 1

    # 3) 샘플 엑셀 — 같은 양식 2개. 묶음 판정과 통합까지 한 번에 확인한다
    t = time.time()
    sys.path.insert(0, str(ROOT / "backend" / "tests"))
    from make_sample import build
    src = build(tmp / "민원_01월.xlsx")
    src2 = tmp / "민원_02월.xlsx"
    src2.write_bytes(src.read_bytes())
    print(STEP.format("샘플 엑셀 생성", time.time() - t, f"{src.stat().st_size // 1024}KB × 2"))

    # 4) 전 구간 처리
    t = time.time()
    session = models.make_session_factory(f"sqlite:///{paths.app_db}")
    runner = JobRunner(paths, session, lambda n: engine)
    job = runner.create([(src, src.name), (src2, src2.name)])
    deadline = time.time() + 180
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.2)
    print(STEP.format("엑셀 처리", time.time() - t,
                      f"{job.status} · {job.total_cells}칸 · 탐지 {job.span_count}"))
    if job.status != "done":
        print(f"  실패: {job.error}")
        return 1

    # 4-1) 같은 양식이 하나로 묶였는지
    multi = [g for g in job.groups if len({m.file_idx for m in g.members}) > 1]
    print(STEP.format("양식 묶음 판정", 0.0,
                      f"양식 {len(job.groups)}종 · 묶인 양식 {len(multi)}개"))
    if not multi:
        print("  실패: 머리글이 같은 파일 2개가 묶이지 않았습니다")
        return 1

    # 4-2) 파일별 전체 검수 목록
    t = time.time()
    review = ReviewService(paths, runner)
    sm = review.summary(job.id)
    rows = review.list_rows(job.id, limit=1000) or []
    cells = [cell for row in rows for cell in row["cells"]]
    print(STEP.format(
        "검수 목록", time.time() - t,
        f"전체 {len(cells)}칸 · 행 {len(rows)}개",
    ))
    if not cells:
        print("  실패: 검수 목록이 비어 있습니다")
        return 1

    # 5) 검수 조작
    t = time.time()
    target = next(c["id"] for c in cells if c["spans"] >= 2)
    d = review.detail(job.id, target)
    gap = next(p for p in d["pieces"] if p["kind"] == "text" and len(p["text"].strip()) >= 3)
    pos = gap["start"] + gap["text"].index(gap["text"].strip()[:3])
    review.add_span(job.id, target, pos, pos + 3, "name")
    out = review.rebuild(job.id)
    print(STEP.format("검수·수정 반영", time.time() - t,
                      f"수정 {out['edits']}건 · 파일 {len(out['files'])}개"))

    # 6) 산출물 확인
    outs = [(f"마스킹 엑셀 {f.idx}", f.out_path) for f in job.files]
    outs.append(("통합 엑셀", job.combined_path))
    missing = [name for name, p in outs if p is None or not Path(p).is_file()]
    print(STEP.format("산출물 확인", 0.0, "모두 있음" if not missing else f"없음: {missing}"))
    if missing:
        return 1

    # 7) 서버 기동과 화면
    t = time.time()
    import threading
    import uvicorn
    from app.main import create_app

    app = create_app()
    port = _free_port()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    html = api = None
    # 루프백은 프록시를 거치지 않는다(감사가 외부 차단용으로 넣은 HTTP(S)_PROXY 가 127.0.0.1 까지 막지 않게)
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(80):
        time.sleep(0.15)
        try:
            with local.open(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                api = r.status
            with local.open(f"http://127.0.0.1:{port}/", timeout=2) as r:
                html = r.status
            break
        except Exception:
            continue
    server.should_exit = True
    print(STEP.format("서버 기동·화면", time.time() - t, f"api {api} · ui {html}"))
    if api != 200 or html != 200:
        return 1

    total = time.time() - t_all
    print(f"\n  전 구간 통과 · 총 {total:.1f}초")
    if total > 60:
        print("  ⚠ 60초를 넘었습니다. 어딘가 네트워크를 조회하고 있을 수 있습니다.")
        return 1
    return 0


def _bring_loopback_up() -> None:
    """네트워크 네임스페이스 안에서 lo 를 올린다. 리눅스에서만, 실패해도 그냥 넘어간다."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import fcntl
        import struct

        SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            ifr = struct.pack("16sh", b"lo", 0)
            flags = struct.unpack("16sh", fcntl.ioctl(s, SIOCGIFFLAGS, ifr))[1]
            if not flags & IFF_UP:
                fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sh", b"lo", flags | IFF_UP))
    except Exception:
        pass        # 이미 올라와 있거나 권한이 없는 경우 — 그대로 진행한다


def _network_blocked() -> bool:
    """밖으로 나갈 수 있는지 본다. DNS 와 직접 연결을 모두 시도한다."""
    try:
        socket.setdefaulttimeout(3)
        socket.getaddrinfo("example.com", 80)
        return False
    except Exception:
        pass
    try:
        with socket.create_connection(("1.1.1.1", 53), timeout=3):
            return False
    except Exception:
        return True


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


if __name__ == "__main__":
    raise SystemExit(main())
