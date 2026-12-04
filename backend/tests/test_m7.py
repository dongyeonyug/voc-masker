"""M7 검증 — 파일별 전체 항목 검수와 임의 열 묶음."""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook

from app import config
from app.engines import regex_only
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner
from app.store import models

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m7_"))
    paths = config.Paths()
    paths.data = tmp / "data"
    paths.uploads, paths.work = paths.data / "uploads", paths.data / "work"
    paths.outputs, paths.app_db = paths.data / "outputs", paths.data / "app.db"
    paths.ensure()
    session = models.make_session_factory(f"sqlite:///{paths.app_db}")

    first = _make_file(tmp / "첫번째.xlsx", ["번호", "임의 열 A", "완전히 다른 열"], 12, 100)
    second = _make_file(tmp / "두번째.xlsx", ["번호", "임의 열 A", "완전히 다른 열"], 8, 200)
    other = _make_file(tmp / "다른양식.xlsx", ["키", "상담 내용", "메모"], 6, 300)

    engine = regex_only.Engine()
    runner = JobRunner(paths, session, lambda n: engine)
    review = ReviewService(paths, runner)
    job = runner.create([(first, first.name), (second, second.name), (other, other.name)])

    deadline = time.time() + 90
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.2)
    check("작업이 완료됐다", job.status == "done", job.error or job.status)

    summary = review.summary(job.id)
    check("파일별 구조가 있다", len(summary["layout"]) == 3, str(summary.get("layout")))
    check("표본 상태를 만들지 않는다", "assurance" not in summary and "sample" not in summary)

    same_rows = review.list_rows(
        job.id, file_idx=0, sheet="접수", columns=["B", "C"], limit=100,
    )
    check("같은 행의 여러 열을 묶는다", len(same_rows) == 12)
    check("묶음에 두 열이 모두 있다",
          all({c["col_key"] for c in row["cells"]} == {"B", "C"} for row in same_rows))
    check("열 헤더를 전달한다",
          {c["header_guess"] for c in same_rows[0]["cells"]} == {"임의 열 A", "완전히 다른 열"})
    check("목록에는 원문을 넣지 않는다",
          all("text" not in cell for row in same_rows for cell in row["cells"]))

    one_column = review.list_rows(
        job.id, file_idx=0, sheet="접수", columns=["B"], limit=100,
    )
    check("한 열만 따로 볼 수 있다",
          all([c["col_key"] for c in row["cells"]] == ["B"] for row in one_column))

    other_rows = review.list_rows(job.id, file_idx=2, sheet="접수", limit=100)
    check("다른 파일을 따로 볼 수 있다", len(other_rows) == 6)
    check("파일 선택 결과가 섞이지 않는다",
          all(row["file_idx"] == 2 for row in other_rows))

    db = review.open(job.id)
    try:
        check("랜덤 표본 메타데이터가 없다", db.get_meta("sample") is None)
    finally:
        db.close()

    check("검수 기록 기능이 없다", not hasattr(review, "record") and not hasattr(review, "record_path"))
    check("검토 완료 상태 기능이 없다", not hasattr(review, "mark_reviewed"))

    print("\n" + "─" * 62)
    if failures:
        print(f"실패 {len(failures)}건")
        for failure in failures:
            print("  -", failure)
        return 1
    print("전체 통과")
    print(f"산출물: {tmp}")
    return 0


def _make_file(path: Path, headers: list[str], rows: int, seed: int) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "접수"
    for col, header in enumerate(headers, start=1):
        ws.cell(row=1, column=col, value=header)
    for n in range(rows):
        number = seed + n
        ws.cell(row=n + 2, column=1, value=f"{number}")
        ws.cell(row=n + 2, column=2, value=f"열차 문의 {number} (010-{number:04d}-1234)")
        ws.cell(row=n + 2, column=3, value=f"상담 내용 {number}. user{number}@example.com 으로 답변 바랍니다.")
    wb.save(path)
    return path


if __name__ == "__main__":
    raise SystemExit(main())
