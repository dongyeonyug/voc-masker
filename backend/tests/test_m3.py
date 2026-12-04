"""M3 검증 — 검수로 고친 내용이 최종 엑셀까지 반영되는지.

핵심 질문: 모델이 놓친 것을 사람이 추가하고 잘못 가린 것을 해제했을 때,
받는 엑셀이 정말 그렇게 바뀌는가. 안 바뀌면 검수 화면은 의미가 없다.

실행:  cd backend && python -m tests.test_m3
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook

from app import config
from app.engines import regex_only
from app.jobs.review import ReviewService
from app.jobs.runner import JobRunner
from app.store import models
from tests.make_sample import build

PASS, FAIL = "  ✓", "  ✗"
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print((PASS if cond else FAIL), label, ("— " + detail if detail else ""))
    if not cond:
        failures.append(label)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="m3_"))
    paths = config.Paths()
    paths.data = tmp / "data"
    paths.uploads, paths.work = paths.data / "uploads", paths.data / "work"
    paths.outputs, paths.app_db = paths.data / "outputs", paths.data / "app.db"
    paths.ensure()
    session = models.make_session_factory(f"sqlite:///{paths.app_db}")

    src = build(tmp / "민원.xlsx")
    engine = regex_only.Engine()
    runner = JobRunner(paths, session, lambda n: engine)
    review = ReviewService(paths, runner)

    job = runner.create([(src, src.name)])
    deadline = time.time() + 60
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.2)
    check("작업이 완료됐다", job.status == "done", job.status)

    # 1) 요약과 목록 -----------------------------------------------------
    print("\n[1] 검수 목록")
    summary = review.summary(job.id)
    check("요약을 읽었다", summary is not None)
    check("전체 검수 건수가 있다", summary["total"] > 0, f"{summary['total']}건")
    check("파일별 구조가 있다", len(summary["layout"]) == 1, str(summary["layout"]))
    check("기존 검토 요망 기준이 복원됐다",
          summary["layout"][0]["sheets"][0]["columns"][1]["must_review"] > 0)

    rows = review.list_rows(job.id, limit=200)
    listed = [cell for row in rows for cell in row["cells"]]
    check("행 목록을 읽었다", rows and listed, f"{len(rows or [])}행 · {len(listed)}칸")
    check("목록에 원문이 들어 있지 않다", all("text" not in c for c in listed))
    priority_rows = review.list_rows(
        job.id, file_idx=0, sheet="접수현황", columns=["G"], must_review=True, limit=200,
    )
    check("검토 요망만 따로 조회된다", len(priority_rows) > 0)
    check("검토 요망 조회가 기준을 지킨다",
          all(cell["must_review"] for row in priority_rows for cell in row["cells"]))

    # 2) 상세 — 조각과 좌표 ----------------------------------------------
    print("\n[2] 칸 상세와 하이라이트 조각")
    # 뒤 단계에서 승차권번호를 해제해보므로, 그게 들어 있는 칸을 고른다.
    # 목록 순서에 의존하면 검수 구분이 바뀔 때마다 테스트가 깨진다.
    target = next(
        c["id"]
        for c in listed
        if c["spans"] >= 3
        and any(
            s["type"] == "ticket_no" and s["state"] == "active"
            for s in review.detail(job.id, c["id"])["spans"]
        )
    )
    d = review.detail(job.id, target)
    check("상세를 읽었다", d is not None)
    check("원문과 마스킹본이 함께 온다", bool(d["original"]) and bool(d["masked"]))

    joined = "".join(p["text"] for p in d["pieces"])
    check("조각을 이으면 원문과 같다", joined == d["original"],
          f"조각 {len(d['pieces'])}개 · {len(joined)} vs {len(d['original'])}자")
    ok_offsets = all(
        d["original"][p["start"]:p["start"] + len(p["text"])] == p["text"] for p in d["pieces"]
    )
    check("조각마다 시작 좌표가 맞다", ok_offsets)
    check("이전·다음 칸을 알려준다", "prev" in d and "next" in d, f"{d['prev']} / {d['next']}")

    # 3) 모델이 놓친 것 추가 ---------------------------------------------
    print("\n[3] 놓친 개인정보를 사람이 추가")
    # 더미 엔진은 정규식이라 이름을 원리적으로 못 잡는다.
    # 가려지지 않은 구간 하나를 골라 사람이 직접 지정하는 상황을 만든다.
    gap = next(
        p for p in d["pieces"]
        if p["kind"] == "text" and len(p["text"].strip()) >= 3
    )
    inner = p_start = gap["start"] + gap["text"].index(gap["text"].strip()[:3])
    name_pos, name_end = p_start, p_start + 3
    expected = d["original"][name_pos:name_end]
    check("이름은 더미 엔진이 못 잡는다 (정규식 한계)", "[이름]" not in d["masked"])

    added = review.add_span(job.id, target, name_pos, name_end, "name")
    check("추가됐다", added["value"] == expected, f"{added} (기대 {expected!r})")

    after = review.detail(job.id, target)
    check("마스킹본에 반영됐다", "[이름]" in after["masked"])
    user_spans = [s for s in after["spans"] if s["origin"] == "user"]
    check("사람이 추가한 것으로 구분된다", len(user_spans) == 1, str(len(user_spans)))

    try:
        review.add_span(job.id, target, name_pos, name_pos + 3, "name")
        check("겹치는 추가를 막는다", False, "예외가 안 났다")
    except ValueError as exc:
        check("겹치는 추가를 막는다", "겹칩니다" in str(exc), str(exc))
    try:
        review.add_span(job.id, target, 5, 9, "nonexistent_type")
        check("모르는 유형을 막는다", False, "예외가 안 났다")
    except ValueError:
        check("모르는 유형을 막는다", True)

    for bad_start, bad_end in ((-1, 3), (0, 10 ** 6), (7, 7)):
        try:
            review.add_span(job.id, target, bad_start, bad_end, "name")
            check(f"잘못된 좌표를 막는다 ({bad_start},{bad_end})", False, "예외가 안 났다")
        except ValueError:
            check(f"잘못된 좌표를 막는다 ({bad_start},{bad_end})", True)

    # 4) 오탐 해제와 복원 -------------------------------------------------
    print("\n[4] 잘못 가린 것 해제")
    ticket = next(s for s in after["spans"] if s["type"] == "ticket_no" and s["state"] == "active")
    review.release_span(job.id, ticket["id"])
    rel = review.detail(job.id, target)
    check("마스킹본에서 빠졌다", "[승차권번호]" not in rel["masked"])
    check("원문 값이 그대로 보인다", ticket["value"] in rel["masked"], ticket["value"])
    released = [s for s in rel["spans"] if s["state"] == "released"]
    check("지우지 않고 기록으로 남는다", len(released) == 1, f"{len(released)}건")

    review.restore_span(job.id, ticket["id"])
    check("복원된다", "[승차권번호]" in review.detail(job.id, target)["masked"])
    review.release_span(job.id, ticket["id"])   # 다시 해제한 상태로 둔다

    # 5) 유형 변경 --------------------------------------------------------
    print("\n[5] 유형 변경")
    seat = next(s for s in rel["spans"] if s["type"] == "seat_no" and s["state"] == "active")
    review.retype_span(job.id, seat["id"], "member_no")
    typed = review.detail(job.id, target)
    check("유형이 바뀌었다", "[회원번호]" in typed["masked"])
    check("좌석번호 토큰은 사라졌다", "[좌석번호]" not in typed["masked"])

    # 6) 수정 집계 --------------------------------------------------------
    print("\n[6] 수정 집계")
    check("수정 건수가 요약에 반영된다", review.summary(job.id)["edited"] > 0)

    # 7) 최종 엑셀에 반영 -------------------------------------------------
    print("\n[7] 수정이 최종 엑셀까지 가는지")
    before_file = next(f for f in job.files if f.out_path)
    wb = load_workbook(before_file.out_path, data_only=True)
    cell_ref = f"{typed['col_key']}{typed['row']}"
    old_text = str(wb[typed["sheet"]][cell_ref].value)
    wb.close()
    check("다시 만들기 전에는 반영 안 됨", "[이름]" not in old_text)

    result = review.rebuild(job.id)
    check("다시 만들었다", len(result["files"]) >= 1, str(result["files"]))
    check("수정 건수가 집계된다", result["edits"] >= 5, f"{result['edits']}건")

    out = next(f.out_path for f in job.files if f.out_path)
    wb = load_workbook(out, data_only=True)
    ws = wb[typed["sheet"]]
    new_text = str(ws[cell_ref].value)
    check("추가 지정이 엑셀에 반영됐다", "[이름]" in new_text)
    check("해제가 엑셀에 반영됐다", ticket["value"] in new_text)
    check("유형 변경이 엑셀에 반영됐다", "[회원번호]" in new_text)
    check("손대지 않은 열은 그대로다", str(ws["C4"].value) == "홈페이지")
    check("머리글도 그대로다", str(ws["G3"].value) == "QSTN_CN", str(ws["G3"].value))
    wb.close()

    print("\n" + "─" * 62)
    if failures:
        print(f"실패 {len(failures)}건")
        for f in failures:
            print("  -", f)
        return 1
    print("전체 통과")
    print(f"산출물: {tmp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
