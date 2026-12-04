"""M2 검증 — 중단·재개 · 파기 · 대용량 메모리.

실행:  cd backend && python -m tests.test_m2
      cd backend && python -m tests.test_m2 --big 10000   (대용량만 크게)
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.core import excel_io, masking, verify
from app.engines import regex_only
from app.engines.base import Span, sanitize
from app.jobs import retention
from app.jobs.runner import JobRunner
from app.store import models
from app.store.work_db import WorkDB
from tests.make_sample import build

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []

#: 1만 행(2만 칸)에서 넘지 않아야 하는 최대 메모리
MEMORY_BUDGET_MB = 500


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def mb() -> float:
    """이 프로세스가 쓴 최대 메모리(MB). 윈도우에는 resource 모듈이 없어 PeakWorkingSetSize 를 쓴다."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(handle), ctypes.byref(counters), counters.cb)
        return counters.PeakWorkingSetSize / (1024 * 1024)
    import resource

    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux는 KB, macOS는 bytes를 반환한다.
    return value / (1024 * 1024 if sys.platform == "darwin" else 1024)


class SlowEngine(regex_only.Engine):
    """칸마다 멈추는 엔진. 중단 타이밍을 만들기 위한 것."""

    name = "slow-test"

    def __init__(self, delay: float = 0.02) -> None:
        self.delay = delay
        self.calls = 0

    def detect(self, texts):
        self.calls += len(texts)
        time.sleep(self.delay * len(texts))
        return super().detect(texts)


def make_paths(root: Path) -> config.Paths:
    p = config.Paths()
    p.data = root
    p.uploads = root / "uploads"
    p.work = root / "work"
    p.outputs = root / "outputs"
    p.app_db = root / "app.db"
    p.ensure()
    return p


def main(big_rows: int = 2000) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m2_"))
    paths = make_paths(tmp / "data")
    session = models.make_session_factory(f"sqlite:///{paths.app_db}")

    # 1) 중단 → 재개 -----------------------------------------------------
    print("\n[1] 중단하고 이어서 하기")
    src = build(tmp / "민원.xlsx")
    engine = SlowEngine(delay=0.03)
    runner = JobRunner(paths, session, lambda name: engine)

    job = runner.create([(src, src.name)])
    deadline = time.time() + 20
    while job.total_cells == 0 and time.time() < deadline:
        time.sleep(0.1)
    check("처리할 칸을 찾았다", job.total_cells > 0, f"{job.total_cells}칸")

    while job.done_cells < 10 and job.status == "running" and time.time() < deadline:
        time.sleep(0.05)
    mid = job.done_cells
    check("일부를 처리한 상태가 됐다", 0 < mid < job.total_cells, f"{mid}/{job.total_cells}")

    runner.cancel(job.id)
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.05)
    check("중단됐다", job.status == "cancelled", job.status)
    check("이어서 할 수 있다고 표시된다", job.resumable, f"resumable={job.resumable}")
    stopped_at, calls_before = job.done_cells, engine.calls

    ok = runner.resume(job.id)
    check("재개를 받아들였다", ok)
    while job.status == "running" and time.time() < time.time() + 1 or job.status == "running":
        time.sleep(0.05)
        if time.time() > deadline + 30:
            break
    check("끝까지 완료됐다", job.status == "done", job.status)
    check("모든 칸을 처리했다", job.done_cells == job.total_cells, f"{job.done_cells}/{job.total_cells}")

    extra = engine.calls - calls_before
    remaining = job.total_cells - stopped_at
    check(
        "이미 처리한 칸을 다시 탐지하지 않았다",
        extra <= remaining + 16,
        f"재개 후 탐지 호출 {extra}칸 (남았던 {remaining}칸)",
    )
    check("산출물이 만들어졌다", any(f.out_path and f.out_path.is_file() for f in job.files))
    check("재개 횟수가 기록된다", job.resumed == 1, f"resumed={job.resumed}")

    # 2) span 중복이 없는지 ---------------------------------------------
    print("\n[2] 재개 후 결과가 중복되지 않는지")
    db = WorkDB(paths.work / f"{job.id}.db")
    dup = db.conn.execute(
        "SELECT cell_id, start, end, COUNT(*) AS n FROM span "
        "GROUP BY cell_id, start, end HAVING n > 1 LIMIT 5"
    ).fetchall()
    check("같은 구간이 두 번 저장되지 않았다", not dup, f"{len(dup)}건")
    reviews = db.conn.execute("SELECT COUNT(*) AS n FROM review").fetchone()["n"]
    check("검수 기록이 칸 수를 넘지 않는다", reviews <= job.total_cells, f"{reviews}/{job.total_cells}")
    db.close()

    # 3) 파기 -------------------------------------------------------------
    print("\n[3] 작업 데이터 파기")
    retained = retention.list_retained(paths)
    check("보관 목록에 작업이 보인다", any(r.job_id == job.id for r in retained), f"{len(retained)}건")
    item = next(r for r in retained if r.job_id == job.id)
    check("작업 DB와 산출물이 둘 다 있다", item.has_work_db and item.has_outputs)
    check("용량이 집계된다", item.bytes > 0, f"{item.bytes:,} bytes")

    removed = retention.purge(paths, session, job.id)
    check("파일이 지워졌다", len(removed) >= 2, str(removed))
    check("작업 DB가 사라졌다", not (paths.work / f"{job.id}.db").exists())
    check("산출물 폴더가 사라졌다", not (paths.outputs / job.id).is_dir())
    check("보관 목록에서 빠졌다", not any(r.job_id == job.id for r in retention.list_retained(paths)))

    with session() as s:
        rec = s.get(models.Job, job.id)
        check("처리 기록은 남아 있다", rec is not None)
        check("파기 시각이 기록된다", rec is not None and rec.purged_at is not None)
        audits = s.query(models.Audit).filter_by(job_id=job.id, action="purged").all()
        check("파기가 감사 기록에 남는다", len(audits) == 1, f"{len(audits)}건")

    # 4) 보관 기간 경과 자동 삭제 -----------------------------------------
    print("\n[4] 보관 기간이 지난 작업 자동 삭제")
    old_id = (datetime.now() - timedelta(days=30)).strftime("%Y%m%d_%H%M%S_0ad1")
    new_id = datetime.now().strftime("%Y%m%d_%H%M%S_e0f1")
    for jid in (old_id, new_id):
        (paths.work / f"{jid}.db").write_bytes(b"x" * 64)
        (paths.outputs / jid).mkdir(parents=True, exist_ok=True)
        (paths.outputs / jid / "a.xlsx").write_bytes(b"y" * 32)

    result = retention.sweep(paths, session, days=7)
    check("오래된 작업만 지워졌다", result["purged"] == [old_id], str(result["purged"]))
    check("최근 작업은 남아 있다", (paths.work / f"{new_id}.db").exists())

    wiped = retention.purge_all(paths, session)
    check("전체 삭제가 동작한다", new_id in wiped["jobs"], str(wiped))
    check("남은 보관 데이터가 없다", not retention.list_retained(paths))

    # 5) 대용량 메모리 ----------------------------------------------------
    print(f"\n[5] 대용량 — {big_rows:,}행")
    big = _make_big(tmp / f"big_{big_rows}.xlsx", big_rows)
    print(f"      파일 {big.stat().st_size / 1024 / 1024:.1f}MB")

    eng = regex_only.Engine()
    base = mb()
    t0 = time.time()
    plan = excel_io.plan_workbook(big)
    cells = excel_io.read_cells(big, plan)
    repl: dict = {}
    spans_total = 0
    for i in range(0, len(cells), 16):
        chunk = cells[i:i + 16]
        texts = [c.text for c in chunk]
        spans = sanitize(texts, eng.detect(texts), eng.types, engine_name=eng.name)
        for cell, sp in zip(chunk, spans):
            r = masking.apply_spans(cell.text, sp)
            verify.verify_cell(cell.text, r.text, span_count=len(sp), damage_ratio=r.damage_ratio)
            repl[(cell.sheet, cell.row, cell.col_index)] = r.text
            spans_total += len(sp)
    out = tmp / "big_out.xlsx"
    excel_io.write_masked(big, out, repl)
    elapsed = time.time() - t0
    peak = mb()

    print(f"      칸 {len(cells):,} · 탐지 {spans_total:,} · {elapsed:.1f}초 "
          f"· 최대 메모리 {peak:.0f}MB (시작 {base:.0f}MB)")
    check("산출물이 만들어졌다", out.is_file(), f"{out.stat().st_size / 1024 / 1024:.1f}MB")
    check(
        f"메모리가 {MEMORY_BUDGET_MB}MB 이내다",
        peak < MEMORY_BUDGET_MB,
        f"{peak:.0f}MB",
    )

    # 6) Span 방어선 ------------------------------------------------------
    print("\n[6] 규격을 어긴 엔진 출력 방어")
    texts = ["연락처 010-0447-2918 입니다"]
    bad = [[Span(0, 999, "phone"), Span(4, 17, "unknown_type"), Span(4, 17, "phone")]]
    cleaned = sanitize(texts, bad, ("phone",), engine_name="bad")
    check("범위를 넘는 Span 을 버린다", all(s.end <= len(texts[0]) for s in cleaned[0]))
    check("선언하지 않은 유형을 버린다", all(s.type == "phone" for s in cleaned[0]))
    check("정상 Span 은 살린다", len(cleaned[0]) == 1, str(cleaned[0]))

    try:
        sanitize(["a", "b"], [[]], ("phone",), engine_name="bad")
        check("길이 불일치를 예외로 막는다", False, "예외가 안 났다")
    except ValueError:
        check("길이 불일치를 예외로 막는다", True)

    print("\n" + "─" * 62)
    if failures:
        print(f"실패 {len(failures)}건")
        for f in failures:
            print("  -", f)
        return 1
    print("전체 통과")
    print(f"산출물: {tmp}")
    return 0


def _make_big(path: Path, rows: int) -> Path:
    from openpyxl import Workbook

    ST = "서울 부산 대전 동대구 광주송정 목포 익산 강릉 천안아산 수원".split()
    SUR = "김이박최정강조윤장임한오서신권황안송류홍"
    GIV = ["도윤", "서윤", "하은", "지훈", "소영", "민준", "지우", "현우", "예린", "성민"]

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("접수현황")
    ws.append(["2026년 고객의소리 접수현황"])
    ws.append([None])
    ws.append(["CVPL_NO", "REG_DT", "RCPT_PATH", "APLCNT_NM", "TELNO", "SBJT", "QSTN_CN"])
    for i in range(rows):
        body = (
            f"{ST[i % len(ST)]}에서 출발하는 열차를 이용했습니다. "
            f"승차권번호는 {85000 + i % 5000}-{1000 + i % 300}-{20000 + i % 70000}-{10 + i % 90} 이고 "
            f"좌석은 {1 + i % 18}호차 {1 + i % 15}{'ABCD'[i % 4]}석 이었습니다. "
            f"결제는 신한카드 {5412 + i % 3000} {7700 + i % 2000} {1234 + i % 8000} {5671 + i % 4000} 로 했습니다. "
            f"환불은 국민은행 999-{1000 + i % 9000}-{1000 + i % 9000}-{10 + i % 90} 로 받고 싶습니다. "
            f"연락처 010-0{100 + i % 900}-{1000 + i % 9000} / 이메일 user{i}@naver.com 으로 답변 주세요. "
            f"고객센터 1544-7788 은 계속 통화중이네요."
        )
        ws.append([
            f"2026-{i:06d}", datetime(2026, (i % 12) + 1, (i % 28) + 1),
            ["홈페이지", "앱", "전화", "방문"][i % 4],
            SUR[i % len(SUR)] + GIV[i % len(GIV)],
            f"010-0{100 + i % 900}-{1000 + i % 9000}",
            f"{ST[i % len(ST)]}역 관련 민원 {i} — 확인 요청드립니다",
            body,
        ])
    wb.save(path)
    return path


if __name__ == "__main__":
    n = 2000
    if "--big" in sys.argv:
        n = int(sys.argv[sys.argv.index("--big") + 1])
    raise SystemExit(main(n))
